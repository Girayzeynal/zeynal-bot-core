"""Isolated NBA source orchestration; the edc1a8a model and gates are unchanged."""
from copy import deepcopy
from datetime import datetime
import fcntl
import hashlib
import json
import os
import threading
import time
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from hybrid_engine.data_agent_live import allowed as native_allowed

from core.team_identity import digest
from hybrid_engine.current_roster import CurrentRosterReview, TTL, MAX_BYTES, allowed_url, pdf_extract
from hybrid_engine.data import local_path
from hybrid_engine.boxes import publish_json
from hybrid_engine.p0_source_guard import COOLDOWN, SourceDeferred, SingleFlight, is_failure
from hybrid_engine.data_agent_live import LiveDataAgent, INTERVAL, PER_CYCLE, HISTORY_REFRESH, MAX_FILES
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused

IST = ZoneInfo('Europe/Istanbul')
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, AttributeError, OverflowError)


def read_pinned(path, prefix, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('P0_AUTO_ARCHIVE_PATH')
    value = json.loads(path.read_text())
    if path.stem != prefix + digest(value):
        raise ValueError('P0_AUTO_ARCHIVE_PIN')
    return value


class SharedRosterCache:
    """Reuse exact native HTTP receipts, never manufacture a fresh receipt clock.

    The 300s native receipt TTL is intentionally shorter than PDF publication
    freshness (1800s). After TTL, the unchanged reviewer requires a new HTTP
    200 receipt. A repeated SHA does not extend the old receipt's clock.
    """
    def __init__(self, directory, *, clock=time.time):
        self.directory = local_path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.lock = threading.RLock()
        self.receipts = {}
        self.extractions = {}
        self.archive_view=None

    def publish(self,path,value):
        if self.archive_view is not None:return self.archive_view.publish_json(path,value)
        return publish_json(path,value)

    def _legacy_scope(self,row):
        # Recover only an unambiguous hash-verified native failure with
        # the exact original event clock. Never rewrite old evidence.
        candidates=[]
        for root,prefix in ((self.directory,'nba-source-failure-'),(self.directory.parent/'receipts','nba-p0-native-failure-')):
            paths=list(root.glob(prefix+'*.json'))
            if len(paths)>MAX_FILES:raise ValueError('P0_AUTO_FAILURE_SCAN_BUDGET')
            for path in paths:
                v=read_pinned(path,prefix,8192)
                if (v.get('observed_at_utc')!=row['observed_at_utc'] or v.get('http_status')!=row.get('http_status')
                    or type(v.get('next_attempt_utc')) is not int or max(row['observed_at_utc']+COOLDOWN,v['next_attempt_utc'])!=row['next_attempt_utc']):continue
                url=v.get('url','')
                if not (allowed_url(url) or native_allowed('ESPN',url)):continue
                scope='HOST' if row.get('http_status') in (401,403,429) else 'URL'
                if prefix=='nba-source-failure-' and (v.get('format')!='NBA_SOURCE_FAILURE_V1' or v.get('scope')!=scope or v.get('status')!=row.get('status')):continue
                if prefix=='nba-p0-native-failure-' and v.get('format')!='NBA_P0_NATIVE_FAILURE_V1':continue
                candidates.append((scope,url))
        keys={(scope,urlsplit(url).hostname if scope=='HOST' else url) for scope,url in candidates}
        if len(keys)==1:
            scope,url=sorted(candidates)[0]
            return dict(row,scope=scope,url=url,legacy_scope_recovered=True)
        return dict(row,scope='LEGACY_UNKNOWN',url=None)

    def active_failures(self):
        now=int(self.clock()); rows=[]
        paths=list(self.directory.glob('p0-auto-failure-*.json'))
        if len(paths)>MAX_FILES:raise ValueError('P0_AUTO_FAILURE_SCAN_BUDGET')
        for path in paths:
            row=read_pinned(path,'p0-auto-failure-',8192)
            observed=row['observed_at_utc'];until=row['next_attempt_utc']
            if type(observed) is not int or type(until) is not int or not 0<observed<=now or until<observed+COOLDOWN:
                raise ValueError('P0_AUTO_FAILURE_CLOCK')
            if now>=until:continue
            if 'url' not in row:
                # V1 receipts omitted source identity. Preserve their remaining
                # cooldown conservatively; never delete/rewrite old evidence.
                row=self._legacy_scope(row)
            elif (not (allowed_url(row['url']) or native_allowed('ESPN',row['url']))
                    or row.get('scope') not in ('HOST','URL')
                    or row['scope']!=('HOST' if row.get('http_status') in (401,403,429) else 'URL')):
                raise ValueError('P0_AUTO_FAILURE_SCOPE')
            rows.append(row)
        return rows

    def blocked(self,url):
        host=urlsplit(url).hostname
        matches=[r for r in self.active_failures() if r['scope']=='LEGACY_UNKNOWN'
            or r['url']==url or (r['scope']=='HOST' and urlsplit(r['url']).hostname==host)]
        return max(matches,key=lambda r:r['next_attempt_utc'],default=None)

    def cooldown_until(self,url=None):
        # No unscoped aggregate is used to control network access.
        if url is None:
            return max((r['next_attempt_utc'] for r in self.active_failures()),default=0)
        return (self.blocked(url) or {}).get('next_attempt_utc',0)

    def note_failure(self,receipt,*,url):
        if not is_failure(receipt):return False
        if not (allowed_url(url) or native_allowed('ESPN',url)):raise ValueError('P0_AUTO_FAILURE_URL')
        now=int(self.clock());prior=receipt.get('next_attempt_utc')
        if receipt.get('actual_http_attempted') is False or receipt.get('status')=='ROSTER_SOURCE_COOLDOWN':
            return True
        http=receipt.get('http_status')
        floor=21600 if http in (401,403) else 1800 if http==429 else COOLDOWN
        until=max(now+floor,prior if type(prior) is int else 0)
        row=dict(url=url,scope='HOST' if http in (401,403,429) else 'URL',
            observed_at_utc=now,next_attempt_utc=until,http_status=http,status=receipt.get('status'))
        self.publish(self.directory/('p0-auto-failure-'+digest(row)+'.json'),row)
        return True

    def last_validation(self,url,prior):
        now=int(self.clock());latest=0
        paths=list(self.directory.glob('p0-pdf-validation-*.json'))
        if len(paths)>MAX_FILES:raise ValueError('P0_AUTO_VALIDATION_SCAN_BUDGET')
        for path in paths:
            if path.stat().st_mtime<now-1800:continue
            row=read_pinned(path,'p0-pdf-validation-',8192)
            stamp=row.get('checked_at_utc')
            if (row.get('url')==url and row.get('pdf_sha256')==prior['body_sha256']
                    and row.get('original_observed_at_utc')==prior['observed_at_utc'] and row.get('http_status')==304
                    and type(stamp) is int and 0<=now-stamp<=1800):latest=max(latest,stamp)
        return latest

    def recently_validated(self,url,prior):
        stamp=self.last_validation(url,prior)
        return bool(stamp and int(self.clock())-stamp<TTL)

    def last_pdf(self,url):
        now=int(self.clock()); best=None
        paths=list(self.directory.glob('source-*.json'))
        if len(paths)>MAX_FILES:raise ValueError('P0_AUTO_SOURCE_SCAN_BUDGET')
        for path in paths:
            if path.is_symlink() or not path.is_file() or path.stat().st_size>17*1024*1024 or path.stat().st_mtime<now-1800:continue
            value=json.loads(path.read_text())
            if value.get('url')!=url:continue
            meta={k:v for k,v in value.items() if k!='body_hex'}
            if path.stem!='source-'+digest(meta):raise ValueError('P0_AUTO_NATIVE_RECEIPT_PIN')
            r=dict(meta,body=bytes.fromhex(value['body_hex']))
            stamp=r.get('observed_at_utc')
            if type(stamp) is int and 0<=now-stamp<=1800 and self._valid(r,url,stamp) and (best is None or stamp>best['observed_at_utc']):
                best=r
        return best

    def _valid(self, r, url, now):
        return (isinstance(r, dict) and r.get('url') == url and allowed_url(url)
                and r.get('status') == 'RECEIVED' and r.get('http_status') == 200
                and type(r.get('started_at_utc')) is int and type(r.get('observed_at_utc')) is int
                and 0 < r['started_at_utc'] <= r['observed_at_utc'] <= now
                and now-r['observed_at_utc'] < TTL and isinstance(r.get('body'), bytes)
                and len(r['body']) <= MAX_BYTES and hashlib.sha256(r['body']).hexdigest() == r.get('body_sha256'))

    def remember(self, r):
        now = int(self.clock())
        if not self._valid(r, r.get('url', ''), now):
            return
        # Retain the exact durable receipt, not a new observation.
        for url, old in list(self.receipts.items()):
            if now-old['observed_at_utc'] >= TTL:
                self.receipts.pop(url, None)
        if r['url'] in self.receipts and self.receipts[r['url']]['observed_at_utc'] > r['observed_at_utc']:
            return
        self.receipts.pop(r['url'], None)
        while self.receipts and (len(self.receipts) >= 16 or
                sum(len(v['body']) for v in self.receipts.values())+len(r['body']) > MAX_BYTES):
            self.receipts.pop(next(iter(self.receipts)))
        self.receipts[r['url']] = deepcopy(r)

    def find(self, url):
        now = int(self.clock())
        r = self.receipts.get(url)
        if self._valid(r, url, now):
            return deepcopy(r)
        # Read only bounded, recently written native envelopes. mtime is an I/O
        # hint; source admission uses the original signed-by-hash UTC fields.
        paths = list(self.directory.glob('source-*.json'))
        if len(paths) > MAX_FILES:
            raise ValueError('P0_AUTO_SOURCE_SCAN_BUDGET')
        best = None
        for path in paths:
            if path.is_symlink() or not path.is_file():
                continue
            st = path.stat()
            if st.st_size > 17*1024*1024 or st.st_mtime < now-TTL:
                continue
            value = json.loads(path.read_text())
            if value.get('url') != url:
                continue
            meta = {k:v for k,v in value.items() if k != 'body_hex'}
            if path.stem != 'source-'+digest(meta):
                raise ValueError('P0_AUTO_NATIVE_RECEIPT_PIN')
            candidate = dict(meta, body=bytes.fromhex(value['body_hex']))
            if self._valid(candidate, url, now) and (best is None or candidate['observed_at_utc'] > best['observed_at_utc']):
                best = candidate
        if best is not None:
            self.remember(best)
        return deepcopy(best)

    def extract(self, path, *, deadline):
        if path.is_symlink() or not path.is_file() or not 8 <= path.stat().st_size <= MAX_BYTES:
            raise ValueError('P0_AUTO_PDF_PATH')
        pin = hashlib.sha256(path.read_bytes()).hexdigest()
        if path.stem != 'pdf-'+pin:
            raise ValueError('P0_AUTO_PDF_PIN')
        def valid(v):
            return (v.get('source_pdf_sha256') == pin and v.get('worker_row_schema_verified') is True
                    and v.get('status') == 'PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION'
                    and isinstance(v.get('rows'), list) and 0 < len(v['rows']) <= 500
                    and digest(v['rows']) == v.get('rows_sha256'))
        with self.lock:
            old = self.extractions.get(pin)
            if old is not None and valid(old):
                return deepcopy(old)
            paths = list(self.directory.glob('pdf-extraction-*.json'))
            if len(paths) > MAX_FILES:
                raise ValueError('P0_AUTO_EXTRACTION_SCAN_BUDGET')
            for archived in paths:
                value = read_pinned(archived, 'pdf-extraction-', 512*1024)
                if valid(value):
                    self.extractions[pin] = value
                    break
            else:
                value = pdf_extract(path, deadline=deadline)
                if valid(value):
                    self.extractions[pin] = deepcopy(value)
            while len(self.extractions) > 16:
                self.extractions.pop(next(iter(self.extractions)))
            return deepcopy(value)


class SharedRosterReview(CurrentRosterReview):
    """Keep each fixture review separate while sharing actual native bytes."""
    def __init__(self, shared, *, abort_cycle=False, **kwargs):
        self.shared = shared
        self.abort_cycle=abort_cycle
        if shared.archive_view is not None:
            if not abort_cycle or 'getter' not in kwargs:raise ValueError('P0_SEGMENT_ROSTER_REQUIRES_BUDGETED_CYCLE')
            kwargs=dict(kwargs,publisher=shared.publish,byte_publisher=shared.archive_view.publish_native)
        super().__init__(shared.directory, report_archive=shared.directory,
                         extractor=shared.extract, bounded_public_pdf_fallback=True, **kwargs)

    def _get(self, url, deadline):
        if self.shared.archive_view is not None:self.shared.archive_view._assert_owner()
        if not self.shared.lock.acquire(timeout=max(0., deadline-time.monotonic())):
            raise TimeoutError('P0_AUTO_SHARED_CACHE_BUSY')
        try:
            cached = self.shared.find(url)
            if cached is None:
                blocked=self.shared.blocked(url)
                if blocked:
                    self.last_source_failure=dict(blocked,prior_failure_url=blocked.get('url'),url=url,actual_http_attempted=False)
                    raise SourceDeferred('P0_AUTO_SOURCE_COOLDOWN',self.last_source_failure) if self.abort_cycle else ValueError('P0_AUTO_SOURCE_COOLDOWN')
            old = self.sources.get(url)
            if cached is not None and (old is None or cached['observed_at_utc'] >= old['observed_at_utc']):
                self.sources.pop(url,None)
                while self.sources and (len(self.sources)>=16 or sum(len(v['body']) for v in self.sources.values())+len(cached['body'])>MAX_BYTES):
                    self.sources.pop(next(iter(self.sources)))
                self.sources[url] = cached
            prior=self.shared.last_pdf(url) if url.endswith('.pdf') and cached is None else None
            headers={}
            validation=self.shared.last_validation(url,prior) if prior else 0
            if validation and int(self.clock())-validation<TTL:
                self.last_source_failure=dict(url=url,status='SOURCE_NOT_MODIFIED',http_status=304,actual_http_attempted=False,next_attempt_utc=validation+TTL)
                raise SourceDeferred('P0_PDF_NOT_MODIFIED_STALE_RECEIPT',self.last_source_failure) if self.abort_cycle else ValueError('P0_PDF_NOT_MODIFIED_STALE_RECEIPT')
            # The unchanged gate requires a real recent 200. After one 304
            # and its quiet window, permit the normal bounded GET instead
            # of starving acceptance with repeated 304 responses.
            if prior and not validation:
                for field,header in (('etag','If-None-Match'),('last_modified','If-Modified-Since')):
                    value=prior.get(field)
                    if isinstance(value,str) and 0<len(value)<=512 and '\r' not in value and '\n' not in value:headers[header]=value
            getter=self.getter
            if headers:
                self.getter=lambda source,*,deadline: getter(source,deadline=deadline,headers=headers)
            try:
                receipt=super()._get(url,deadline)
            except (ValueError,TimeoutError) as exc:
                failure=self.last_source_failure or dict(status='SOURCE_TIMEOUT' if isinstance(exc,TimeoutError) else '')
                if failure.get('http_status')==304 and prior:
                    row=dict(url=url,pdf_sha256=prior['body_sha256'],original_observed_at_utc=prior['observed_at_utc'],checked_at_utc=int(self.clock()),http_status=304)
                    self.shared.publish(self.shared.directory/('p0-pdf-validation-'+digest(row)+'.json'),row)
                    # Original 200 and 5-minute acceptance clock are unchanged.
                    self.last_source_failure=dict(url=url,status='SOURCE_NOT_MODIFIED',http_status=304,actual_http_attempted=True,next_attempt_utc=row['checked_at_utc']+TTL)
                    raise SourceDeferred('P0_PDF_NOT_MODIFIED_STALE_RECEIPT',self.last_source_failure) if self.abort_cycle else ValueError('P0_PDF_NOT_MODIFIED_STALE_RECEIPT')
                if self.shared.note_failure(failure,url=url) or failure.get('status') in ('NBA_P0_ESPN_HOST_COOLDOWN_NO_REQUEST','P0_AUTO_COOLDOWN_NO_REQUEST','ROSTER_SOURCE_COOLDOWN'):
                    blocked=self.shared.blocked(url)
                    self.last_source_failure=dict(failure,url=url)
                    if blocked:
                        self.last_source_failure.update(scope=blocked['scope'],next_attempt_utc=blocked['next_attempt_utc'],observed_at_utc=blocked['observed_at_utc'])
                    raise SourceDeferred('P0_AUTO_SOURCE_FALLBACK',self.last_source_failure) if self.abort_cycle else ValueError('P0_AUTO_SOURCE_FALLBACK')
                raise
            finally:
                self.getter=getter
            self.shared.remember(receipt)
            return receipt
        finally:
            self.shared.lock.release()


def matches_original(review, original):
    return all(review.get(k) == original.get(k) for k in
               ('fixture_id', 'fixture_start_utc', 'season', 'provider_fixture_ids'))


def fresh_review(root, original, now):
    paths = list((root/'roster').glob('review-*.json'))
    if len(paths) > MAX_FILES:
        raise ValueError('P0_AUTO_REVIEW_SCAN_BUDGET')
    eligible = []
    newest = 0
    for path in paths:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024*1024:
            continue
        wrapped = json.loads(path.read_text())
        p = wrapped['payload']
        if not matches_original(p, original):
            # Other fixtures can reveal a newer official report in the common archive.
            ref = p.get('official_report') or {}
            stamp = ref.get('report_timestamp_utc')
            if (type(stamp) is int and 0 <= now-stamp <= 1800 and p.get('season') == original['season']
                    and p.get('official_pdf_clock_verified') is True and p.get('official_pdf_http_status') == 200):
                if wrapped['sha256'] != digest(p) or path.stem != 'review-'+wrapped['sha256']:
                    raise ValueError('P0_AUTO_REVIEW_PIN')
                newest = max(newest, stamp)
            continue
        if wrapped['sha256'] != digest(p) or path.stem != 'review-'+wrapped['sha256']:
            raise ValueError('P0_AUTO_REVIEW_PIN')
        ref = p.get('official_report') or {}
        stamp = ref.get('report_timestamp_utc')
        if type(stamp) is not int or not 0 <= now-stamp <= 1800:
            continue
        if p.get('official_pdf_clock_verified') is True and p.get('official_pdf_http_status') == 200:
            newest = max(newest, stamp)
        teams={original[s]['provider_id'] for s in ('home','away')}
        dirs=p.get('directory_witnesses') or {}
        team_rows=p.get('official_target_team_rows') or {}
        if (set(dirs)==teams and all(v.get('complete') is True for v in dirs.values())
                and set(team_rows)==teams and all(v>0 for v in team_rows.values())
                and all(p.get(k)==0 for k in ('official_target_identity_unmatched','official_fixture_rejected_rows','espn_directory_unmatched'))
                and p.get('record_class') == 'SOURCE_ACCESS_PROBE_NOT_FORECAST_LINKED'
                and p.get('status') == 'CURRENT_SOURCE_OBSERVATIONS'
                and p.get('official_code') == 'SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED'
                and p.get('official_pdf_clock_verified') is True and p.get('official_pdf_http_status') == 200
                and p.get('observed_at_utc', 0) <= now < p.get('valid_until_utc', 0)):
            eligible.append((stamp, p['observed_at_utc'], wrapped['sha256']))
    # A manually imported newer official report must also invalidate an older
    # review. Link validation is the existing content/clock policy.
    from hybrid_engine.official_report_link import select_link
    link = select_link(root/'roster', original['season'], now)
    if link is not None:
        newest = max(newest, link[0]['report_timestamp_utc'])
    return max((v for v in eligible if v[0] >= newest), default=(0,0,None))[2]


def fallback_review(root,original,now):
    """Previously admitted source observations, display only; never a model pin."""
    best=(0,None)
    paths=list((root/'roster').glob('review-*.json'))
    if len(paths)>MAX_FILES:raise ValueError('P0_AUTO_REVIEW_SCAN_BUDGET')
    for path in paths:
        if path.is_symlink() or not path.is_file() or path.stat().st_size>1024*1024:continue
        w=json.loads(path.read_text());r=w['payload'];stamp=r.get('observed_at_utc')
        if not matches_original(r,original):continue
        if w['sha256']!=digest(r) or path.stem!='review-'+w['sha256']:raise ValueError('P0_AUTO_REVIEW_PIN')
        if (type(stamp) is int and 0<stamp<=now and stamp<r.get('valid_until_utc',0)
                and r.get('record_class')=='SOURCE_ACCESS_PROBE_NOT_FORECAST_LINKED'
                and r.get('status')=='CURRENT_SOURCE_OBSERVATIONS' and r.get('official_pdf_http_status')==200
                and r.get('official_pdf_clock_verified') is True and r.get('official_code')=='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED'
                and stamp>best[0]):best=(stamp,w['sha256'])
    return best[1]


def history_due(root, original, now, *, verify_documents=False):
    """Collection hint only; final assessment replays every native box receipt."""
    raw = root/'receipts'
    ids = {original[s]['provider_id'] for s in ('home','away')}
    seen = {tid:{} for tid in ids}
    paths = list(raw.glob('box-*.json'))
    if len(paths) > MAX_FILES:
        raise ValueError('P0_AUTO_HISTORY_SCAN_BUDGET')
    for path in paths:
        b = read_pinned(path, 'box-', 8*1024*1024)
        if (b.get('league') != 'NBA' or b.get('season') != original['season']
                or b.get('fixture_id') == original['fixture_id'] or b.get('regulation_eligible') is not True
                or b.get('scope') != 'FINAL_WITH_OT'):
            continue
        stamp = b['fixture_start_utc']
        if not 0 < stamp < now:
            continue
        for tid in ids & {b['home_team_id'], b['away_team_id']}:
            seen[tid][b['fixture_id']] = stamp
    due = {tid for tid in ids if len(seen[tid]) < 6 or now-max(seen[tid].values(),default=0) > 14*86400}
    # Recheck team schedules on the existing hourly history cadence. The
    # existing agent downloads only missing/unusable summary receipts.
    urls = {f'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{tid}/schedule?season={original["season"][-4:]}&seasontype=2':tid for tid in ids}
    fresh = set()
    paths = list(raw.glob('source-*.json'))
    if len(paths) > MAX_FILES:
        raise ValueError('P0_AUTO_HISTORY_SCAN_BUDGET')
    for path in paths:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
            continue
        envelope = json.loads(path.read_text())
        receipt = envelope.get('receipt') or {}
        tid = urls.get(receipt.get('source_url'))
        if tid is None or path.stem != 'source-'+digest(envelope):
            continue
        o = receipt.get('observed_at_utc'); i = receipt.get('ingested_at_utc')
        if (envelope.get('format') == 'AGENT_SOURCE_ENVELOPE_V1' and receipt.get('provider') == 'ESPN'
                and receipt.get('status') == 'DOCUMENT_RECEIVED' and receipt.get('http_status') == 200
                and not receipt.get('transport_fallback') and type(o) is int and type(i) is int
                and 0 < o <= i <= now and now-o < HISTORY_REFRESH):
            if verify_documents:
                try:
                    pin=envelope['document_sha256']
                    if not isinstance(pin,str) or len(pin)!=64 or any(c not in '0123456789abcdef' for c in pin):continue
                    document=read_pinned(raw/('document-'+pin+'.json'),'document-',8*1024*1024)
                    if digest(document)!=pin or receipt.get('document_sha256')!=pin or digest(dict(receipt,document=document))!=envelope['original_sha256']:continue
                except ERRORS:continue
            fresh.add(tid)
    return sorted(due | (ids-fresh))


class P0AutomaticSources:
    def __init__(self, root, shared, *, clock=time.time, agent_factory=LiveDataAgent, archive_view=None):
        self.root = local_path(root)
        self.archive_view=archive_view
        if archive_view is not None and (not isinstance(archive_view,NativeP0Archive) or self.root!=archive_view.root or shared.directory!=self.root/'roster'):
            raise ValueError('P0_STORAGE_NATIVE_VIEW_REQUIRED')
        if archive_view is None and self.root.name=='native' and (self.root.parent/'baseline.json').exists():
            raise ValueError('P0_STORAGE_NATIVE_VIEW_REQUIRED')
        self.shared = shared
        if archive_view is not None:
            if shared.archive_view is not None and shared.archive_view is not archive_view:raise ValueError('P0_STORAGE_NATIVE_VIEW_REQUIRED')
            shared.archive_view=archive_view
        elif shared.archive_view is not None:raise ValueError('P0_STORAGE_NATIVE_VIEW_REQUIRED')
        self.clock = clock
        self.agent_factory = agent_factory
        self.flight=SingleFlight()
        self.root.mkdir(parents=True, exist_ok=True)

    def prepare(self, original, *, force=False):
        def run():
            if self.archive_view is None:return self._guarded_prepare(original,force=force)
            result=None
            try:
                with self.archive_view.cycle():
                    result=self._guarded_prepare(original,force=force)
                return result
            except ERRORS as exc:
                # Never return a usable pin before its new native files are sealed.
                return dict(status='P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED',reason=str(exc)[:100],
                    review_sha256=None,actual_cycle_requests=(result or {}).get('actual_cycle_requests'),
                    request_limit=PER_CYCLE,forecast_created=False,production_changed=False)
        return self.flight.run(digest(original),run)

    def _guarded_prepare(self,original,*,force=False):
        now=int(self.clock())
        if original.get('league')!='NBA' or not 900<original['fixture_start_utc']-now<=36*3600:
            return self._prepare(original,force=force)
        result=self._prepare(original,force=force)
        if result.get('source_failure') or result.get('reason')=='P0_PDF_NOT_MODIFIED_STALE_RECEIPT':
            failure=result.get('source_failure') or {}
            until=failure.get('next_attempt_utc')
            if result.get('review_sha256') is None:
                result=dict(result,status='P0_AUTO_SOURCE_FALLBACK',
                    fallback_review_sha256=fallback_review(self.root,original,int(self.clock())),
                    fallback_display_only=True,
                    next_attempt_utc=max(until if type(until) is int else 0,result.get('next_attempt_utc') or 0))
        if result.get('review_sha256') is None:
            reports=result.get('roster') or []
            if reports and isinstance(reports[0],dict):
                result['display_review_sha256']=reports[0].get('source_review_sha256')
                result['display_directory_sha256']=reports[0].get('directory_receipt_sha256')
        return result

    def _prepare(self, original, *, force=False):
        now = int(self.clock())
        lead = original['fixture_start_utc']-now
        result = dict(status='P0_AUTO_NOT_STARTED', review_sha256=None, actual_cycle_requests=0,
                      request_limit=PER_CYCLE, next_attempt_utc=None, history={}, roster=[],
                      forecast_created=False, production_changed=False)
        if original.get('league') != 'NBA' or not 900 < lead <= 36*3600:
            return dict(result, status='P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY')
        near = lead <= 5400
        try:
            cached = fresh_review(self.root, original, now) if near else None
            due = history_due(self.root, original, now, **({'verify_documents':True} if self.archive_view is not None else {}))
            if cached and not force and not due:
                return dict(result, status='P0_AUTO_FRESH_REVIEW_REUSED', review_sha256=cached)
            if not near and not due:
                return dict(result, status='P0_AUTO_HISTORY_READY_WAITING_WINDOW')
            fd = os.open(self.root/'.nba-p0-cycle.lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'r+') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    return dict(result, status='P0_AUTO_CYCLE_BUSY', review_sha256=cached)
                now = int(self.clock()); lead = original['fixture_start_utc']-now
                if not 900 < lead <= 36*3600:
                    return dict(result,status='P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY')
                near = lead <= 5400
                cached = fresh_review(self.root,original,now) if near else None
                last = lock.read().strip()
                if last and (not last.isdigit() or not 0 < int(last) <= now):
                    raise ValueError('NBA_P0_CYCLE_COOLDOWN_OR_CLOCK_INVALID')
                if last and now-int(last) < INTERVAL:
                    return dict(result,status='P0_AUTO_CYCLE_COOLDOWN',review_sha256=cached,
                                next_attempt_utc=int(last)+INTERVAL)
                agent = self.agent_factory(self.root, clock=self.clock, **({'archive_view':self.archive_view} if self.archive_view is not None else {}))
                agent.nba_p0_strict = True
                agent.p0_auto_guard=self.shared
                agent._disk(); agent._index_archive()
                if agent.storage_limited and self.archive_view is None:
                    raise ValueError('NBA_P0_STORAGE_LIMIT')
                lock.seek(0);lock.truncate();lock.write(str(now));lock.flush();os.fsync(lock.fileno())
                result['next_attempt_utc'] = now+INTERVAL
                try:
                    day = datetime.fromtimestamp(original['fixture_start_utc'],IST).date().isoformat()
                    pair = (original['home']['official_name'],original['away']['official_name'])
                    year,targets = agent.nba_p0_targets(day,[pair])
                    if len(targets)!=1:
                        raise ValueError('P0_AUTO_EXACT_FIXTURE_REQUIRED')
                    g=targets[0]
                    if (g['canonical_id']!=original['fixture_id'] or g['start_ts_utc']!=original['fixture_start_utc']
                            or g['provider_fixture_ids']!=original['provider_fixture_ids'] or f'{year}/{year+1}'!=original['season']
                            or any(g[s+'_team_id']!=original[s]['provider_id'] for s in ('home','away'))):
                        raise ValueError('P0_AUTO_ORIGINAL_FIXTURE_MISMATCH')
                    agent.roster_reviewer = SharedRosterReview(self.shared, getter=agent._roster_get, clock=self.clock,abort_cycle=True)
                    # Prioritize near-tip source evidence. Both phases share the
                    # original CLI's 16-request budget and persistent cooldown.
                    if 900 < original['fixture_start_utc']-int(self.clock()) <= 5400 and (not cached or force):
                        try:
                            result['roster'] = agent.nba_p0_rosters(targets,year)
                        except SourceDeferred as exc:
                            result['source_failure']=exc.failure
                            result['reason']=str(exc)
                    # A PDF/roster failure must not prevent independent ESPN history.
                    # Every actual request still passes the same per-cycle cap.
                    if (due or force) and original['fixture_start_utc']-int(self.clock()) > 900 and agent.calls < PER_CYCLE:
                        teams = due or [original[s]['provider_id'] for s in ('home','away')]
                        result['history'] = agent.nba_p0_history(teams,year,target_ids=[g['canonical_id']])
                finally:
                    result['actual_cycle_requests'] = agent.calls
                    result['source_status_counts'] = dict(agent.counts)
                    if agent.calls > PER_CYCLE:
                        raise RuntimeError('NBA_P0_CYCLE_BUDGET_EXCEEDED')
                now=int(self.clock())
                if original['fixture_start_utc']-now <= 900:
                    return dict(result,status='P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY')
                if original['fixture_start_utc']-now > 5400:
                    ready=bool(result['history']) and all(v.get('history_ready') for v in result['history'].values())
                    return dict(result,status='P0_AUTO_HISTORY_READY_WAITING_WINDOW' if ready else 'P0_AUTO_HISTORY_INCOMPLETE')
                pin=fresh_review(self.root,original,now)
                if pin:
                    return dict(result,status='P0_AUTO_REVIEW_READY',review_sha256=pin)
                reports=result['roster']
                failure=(reports[0].get('official_source_failure') or {} if reports else {}) or result.get('source_failure') or getattr(agent,'p0_last_failure',None) or {}
                http=failure.get('http_status')
                code='P0_AUTO_SOURCE_HTTP_'+str(http) if http in (401,403,429) else 'P0_AUTO_ROSTER_EVIDENCE_INCOMPLETE'
                if reports and not failure:
                    result['reason']=str(reports[0].get('official_code') or reports[0].get('status'))[:100]
                retry=failure.get('next_attempt_utc')
                if type(retry) is int:
                    result['next_attempt_utc']=max(result['next_attempt_utc'],retry)
                return dict(result,status=code,source_failure=failure)
        except ERRORS as exc:
            failure=getattr(exc,'failure',None) or (getattr(agent,'p0_last_failure',None) if 'agent' in locals() else None)
            if failure:result['source_failure']=failure
            reason=str(exc)
            if not (reason.isupper() and len(reason)<=100 and reason.replace('_','').isalnum()):
                reason=type(exc).__name__.upper()
            return dict(result,status='P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED',reason=reason)
