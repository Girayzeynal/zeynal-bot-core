"""Append-only current NBA availability observations, never old forecast inputs.

NBA PDF text is a parsed source observation, not an independently verified
medical/eligibility fact. ESPN IDs and publication/actual retrieval clocks stay
explicit. No player effect, lineup, model adjustment or calibration occurs.
"""
from copy import deepcopy
from hybrid_engine.p0_source_guard import SourceDeferred
from datetime import datetime, timezone
from html.parser import HTMLParser
import hashlib
import html
import importlib.util
import json
import os
import re
import subprocess
import stat
import sys
import threading
import time
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

from core.league_identity import normalize_name
from core.team_identity import digest
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import local_path
from hybrid_engine.provider_access import retry_delay
from hybrid_engine.nba_injury_source import official_nba_injury_report_reference
from telegram_delivery import tsi


TTL = 300
MAX_BYTES = 8*1024*1024
PREFIX = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
STATUS = {'Out': 'Oynamayacak', 'Questionable': 'Oynaması belirsiz', 'Doubtful': 'Oynaması zor',
          'Probable': 'Oynaması muhtemel', 'Available': 'Oynayabilir',
          'Day-To-Day': 'Gün gün izleniyor', 'Suspended': 'Cezalı'}

def status_relationship(entries):
    """Never equate ESPN's broad day-to-day tracker with a game-day decision.

    The label relationship is descriptive, NOT a playing probability or an
    authorization to project unverified availability/minutes.
    """
    if not entries or any(not isinstance(e,dict) or e.get('status') not in STATUS for e in entries):
        raise ValueError('PLAYER_STATUS_EVIDENCE_REQUIRED')
    states={e['status'] for e in entries}
    if len(states)==1:
        return 'EXACT_STATUS_MATCH'
    if ('Day-To-Day' in states and
            states <= {'Day-To-Day','Probable','Questionable','Doubtful'} and
            {e.get('source') for e in entries} == {'ESPN','NBA_OFFICIAL_PDF'} and
            all(e['status']=='Day-To-Day' for e in entries if e['source']=='ESPN') and
            all(e['status'] in {'Probable','Questionable','Doubtful'}
                for e in entries if e['source']=='NBA_OFFICIAL_PDF')):
        return 'BROAD_TRACKER_WITH_UNCERTAIN_OFFICIAL_NOT_CONTRADICTORY'
    return 'CONFLICTING_STATUS_DESIGNATIONS'



def utc(text):
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('EXPLICIT_SOURCE_UTC_REQUIRED')
    return int(value.timestamp())


def team_key(text):
    key = normalize_name(text)
    return 'laclippers' if key == 'losangelesclippers' else key


def player_key(text):
    if ',' in text:
        last, first = text.split(',', 1)
        text = first.strip()+' '+last.strip()
    return normalize_name(text)


def context_for(snapshot):
    result = {key: deepcopy(snapshot[key]) for key in ('league', 'season', 'fixture_id',
        'provider_fixture_ids', 'fixture_start_utc', 'prediction_generated_at_utc', 'model_digest', 'home', 'away')}
    result['original_snapshot_sha256'] = digest(snapshot)
    if (result['league'] != 'NBA' or len(result['provider_fixture_ids']) != 1 or
            re.fullmatch(r'[0-9]{1,15}', result['provider_fixture_ids'][0]) is None or
            type(result['prediction_generated_at_utc']) is not int or type(result['fixture_start_utc']) is not int or
            not 0 < result['prediction_generated_at_utc'] < result['fixture_start_utc']):
        raise ValueError('NBA_ROSTER_FORECAST_CONTEXT_REQUIRED')
    for side in ('home', 'away'):
        team = result[side]
        if not re.fullmatch(r'[0-9]{1,8}', team.get('provider_id', '')):
            raise ValueError('EXPLICIT_ESPN_TEAM_ID_REQUIRED')
        team_key(team['official_name'])
    if result['home']['provider_id'] == result['away']['provider_id']:
        raise ValueError('DISTINCT_ROSTER_TEAMS_REQUIRED')
    return result


NBA_COM_INJURY_INDEX='https://www.nba.com/players/injury-report'


def season_index(season):
    match = re.fullmatch(r'(20[0-9]{2})/(20[0-9]{2})', season)
    if match is None or int(match[2]) != int(match[1])+1:
        raise ValueError('EXPLICIT_ROSTER_SEASON_REQUIRED')
    return f'https://official.nba.com/nba-injury-report-{match[1]}-{match[2][-2:]}-season/'


def allowed_url(url):
    if re.fullmatch(re.escape(PREFIX)+r'(summary\?event=[0-9]{1,15}|teams/[0-9]{1,8}/roster\?season=20[0-9]{2})', url):
        return True
    if re.fullmatch(r'https://official\.nba\.com/nba-injury-report-20[0-9]{2}-[0-9]{2}-season/', url):
        return True
    if url==NBA_COM_INJURY_INDEX:
        return True
    return bool(re.fullmatch(r'https://ak-static\.cms\.nba\.com/referee/injury/Injury-Report_20[0-9]{2}-[0-9]{2}-[0-9]{2}_[0-9]{2}_[0-9]{2}(AM|PM)\.pdf', url))


def native_get(url, *, deadline, headers=None):
    """Free fixed public origins; no keys, redirects, unbounded body or retries."""
    import requests
    if not allowed_url(url):
        raise ValueError('ROSTER_SOURCE_URL_REFUSED')
    began = int(time.time())
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError('ROSTER_REQUEST_BUDGET')
    try:
        with requests.get(url, timeout=(min(2, remaining), min(4, remaining)),
                          stream=True, allow_redirects=False, **({'headers':headers} if headers else {})) as response:
            if response.status_code == 304 and headers:
                return dict(url=url,status='SOURCE_NOT_MODIFIED',http_status=304)
            if response.status_code != 200:
                retry = response.headers.get('Retry-After', '')
                result=dict(url=url, status='SOURCE_HTTP_ERROR', http_status=response.status_code,
                            retry_after=retry_delay(retry,now=int(time.time()),maximum=10**10))
                if (response.status_code in (301,308) and url.startswith('https://official.nba.com/')
                        and response.headers.get('Location')==NBA_COM_INJURY_INDEX):
                    result['canonical_index_redirect_url']=NBA_COM_INJURY_INDEX
                return result
            validators={}
            if url.endswith('.pdf'):
                for field,header in (('etag','ETag'),('last_modified','Last-Modified')):
                    value=response.headers.get(header)
                    if isinstance(value,str) and 0<len(value)<=512 and '\r' not in value and '\n' not in value:
                        validators[field]=value
            chunks = bytearray()
            for block in response.iter_content(65536):
                chunks.extend(block)
                if len(chunks) > MAX_BYTES or time.monotonic() > deadline:
                    raise ValueError('ROSTER_SOURCE_BUDGET')
    except requests.RequestException:
        return dict(url=url, status='SOURCE_UNAVAILABLE')
    completed = int(time.time())
    body = bytes(chunks)
    return dict(url=url, status='RECEIVED', http_status=200, started_at_utc=began, observed_at_utc=completed,
                body_sha256=hashlib.sha256(body).hexdigest(), body=body, **validators)


def roster_source_backoff(directory,now):
    """Immutable failure receipts; clocks survive restart, corruption fails closed."""
    root=local_path(directory)
    active={}
    for i,path in enumerate(root.glob('nba-source-failure-*.json')):
        if i>=4096 or path.is_symlink() or path.stat().st_size>8192:
            raise ValueError('NBA_BACKOFF_ARCHIVE_REFUSED')
        value=json.loads(path.read_text())
        if (path.stem!='nba-source-failure-'+digest(value)
            or value.get('format')!='NBA_SOURCE_FAILURE_V1'
            or not allowed_url(value['url'])
            or value['scope'] not in ('URL','HOST')
            or any(type(value.get(k)) is not int for k in ('observed_at_utc','next_attempt_utc'))
            or not 0<value['observed_at_utc']<=now<10**12
            or value['next_attempt_utc']<value['observed_at_utc']):
            raise ValueError('NBA_BACKOFF_ARCHIVE_REFUSED')
        key=value['url'] if value['scope']=='URL' else urlsplit(value['url']).hostname
        if now<value['next_attempt_utc'] and (key not in active or value['next_attempt_utc']>active[key]['next_attempt_utc']):
            active[key]=value
    return active


def persistent_roster_request(directory,getter,url,*,deadline,clock=time.time,publisher=publish_json,sealed_lock=False):
    """One request under an archive-local lock. No reset, no URL probing."""
    import fcntl
    if not allowed_url(url):raise ValueError('ROSTER_SOURCE_URL_REFUSED')
    root=local_path(directory);root.mkdir(parents=True,exist_ok=True)
    flags=(os.O_RDONLY if sealed_lock else os.O_CREAT|os.O_RDWR)|os.O_NOFOLLOW
    fd=os.open(root/'.nba-source-access.lock',flags,0o600)
    with os.fdopen(fd,'r' if sealed_lock else 'r+') as lock:
        if sealed_lock:
            st=os.fstat(lock.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size!=0:
                raise ValueError('P0_STORAGE_ROSTER_LOCK_INVALID')
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return dict(status='ROSTER_SOURCE_BUSY_NO_REQUEST')
        now=int(clock());active=roster_source_backoff(root,now)
        blocked=[active[k] for k in (url,urlsplit(url).hostname) if k in active]
        # The NBA.com injury index is a separate first-party publication path.
        # A prior 403 is not proof that a later request cannot return a fresh
        # HTTP 200. Permit one bounded live check of this exact allowlisted URL;
        # only a validated RECEIVED/200 response proceeds. Any new denial keeps
        # its normal immutable backoff receipt and remains fail-closed.
        fresh_index_probe=bool(url==NBA_COM_INJURY_INDEX and blocked)
        if blocked and not fresh_index_probe:
            row=max(blocked,key=lambda x:x['next_attempt_utc'])
            return dict(status='ROSTER_SOURCE_COOLDOWN',http_status=row.get('http_status'),
                next_attempt_utc=row['next_attempt_utc'],prior_failure_url=row['url'],
                canonical_index_redirect_url=row.get('canonical_index_redirect_url'),actual_http_attempted=False)
        if time.monotonic()>=deadline:return dict(status='ROSTER_REQUEST_BUDGET_NO_REQUEST')
        try:result=getter(url,deadline=deadline)
        except (TimeoutError,subprocess.TimeoutExpired):
            result=dict(status='SOURCE_TIMEOUT')
        if not isinstance(result,dict):result=dict(status='SOURCE_UNAVAILABLE')
        if fresh_index_probe and result.get('status')!='RECEIVED':
            row=max(blocked,key=lambda x:x['next_attempt_utc'])
            return dict(status='ROSTER_SOURCE_COOLDOWN',http_status=row.get('http_status'),
                next_attempt_utc=row['next_attempt_utc'],prior_failure_url=row['url'],
                actual_http_attempted=True)
        if result.get('status') in ('SOURCE_HTTP_ERROR','SOURCE_UNAVAILABLE','SOURCE_TIMEOUT'):
            observed=int(clock());http=result.get('http_status')
            floor=21600 if http in (401,403) else 1800 if http==429 else 300
            # Keep redirects URL-scoped; distinct first-party publication paths
            # already allowed by the existing review policy remain distinct.
            delay=max(floor,retry_delay(result.get('retry_after'),now=observed,maximum=10**10))
            row=dict(format='NBA_SOURCE_FAILURE_V1',url=url,scope='HOST' if http in (401,403,429) else 'URL',
                status=result['status'],http_status=http,observed_at_utc=observed,
                next_attempt_utc=observed+delay)
            if result.get('canonical_index_redirect_url')==NBA_COM_INJURY_INDEX:
                row['canonical_index_redirect_url']=NBA_COM_INJURY_INDEX
            publisher(root/('nba-source-failure-'+digest(row)+'.json'),row)
            result=dict(result,next_attempt_utc=row['next_attempt_utc'],actual_http_attempted=True)
        return result


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.urls.extend(value for key, value in attrs if key == 'href' and value and
                             value.startswith('https://ak-static.cms.nba.com/referee/injury/'))


def latest_report(body, now, season):
    parser = Links(); parser.feed(body.decode('utf-8'))
    candidates = []
    for url in set(parser.urls):
        try:
            ref = official_nba_injury_report_reference(url, retrieved_at_utc=now, prediction_utc=now)
            year = datetime.fromtimestamp(ref['report_timestamp_utc'], ZoneInfo('America/New_York')).year
            if int(season[:4]) <= year <= int(season[-4:]) and now-ref['report_timestamp_utc'] <= 6*3600:
                candidates.append(ref)
        except ValueError:
            continue
    return max(candidates, key=lambda r: r['report_timestamp_utc']) if candidates else None


def bind_summary(document, context, now):
    header = document['header']; comps = header['competitions']
    fid = context['provider_fixture_ids'][0]
    if header['id'] != fid or len(comps) != 1 or comps[0]['id'] != fid:
        raise ValueError('ROSTER_FIXTURE_ID_MISMATCH')
    comp = comps[0]
    if utc(comp['date']) != context['fixture_start_utc'] or header['season']['year'] != int(context['season'][-4:]):
        raise ValueError('ROSTER_FIXTURE_CLOCK_OR_SEASON_MISMATCH')
    state = comp['status']['type']
    if state.get('name') != 'STATUS_SCHEDULED' or state.get('completed') is not False or now >= context['fixture_start_utc']:
        raise ValueError('ROSTER_FIXTURE_NOT_PREMATCH')
    teams = {}
    if len(comp['competitors']) != 2:
        raise ValueError('ROSTER_FIXTURE_PAIR_REQUIRED')
    for row in comp['competitors']:
        side = row['homeAway']; team = row['team']; expected = context[side]
        if (side not in ('home', 'away') or side in teams or team['id'] != expected['provider_id'] or
                row['id'] != team['id'] or team_key(team['displayName']) != team_key(expected['official_name']) or
                re.fullmatch('[A-Z]{2,4}', team['abbreviation']) is None):
            raise ValueError('ROSTER_FIXTURE_TEAM_MISMATCH')
        teams[side] = dict(id=team['id'], name=team['displayName'], abbreviation=team['abbreviation'])
    return teams


def espn_rows(document, teams, now):
    rows = []; rejected = 0; seen = set()
    groups = document.get('injuries')
    if not isinstance(groups, list) or len(groups) > 2:
        return [], 1
    ids = {v['id']: v for v in teams.values()}
    for group in groups:
        tid = group['team']['id']
        if tid not in ids or tid in seen or team_key(group['team']['displayName']) != team_key(ids[tid]['name']):
            raise ValueError('ROSTER_INJURY_TEAM_MISMATCH')
        seen.add(tid)
        source_rows = group['injuries']
        if not isinstance(source_rows, list) or len(source_rows) > 50:
            raise ValueError('ROSTER_ROW_BUDGET')
        for item in source_rows:
            try:
                athlete = item['athlete']; pid = athlete['id']; name = athlete['displayName']
                at = utc(item['date']); status = item['status']
                if not re.fullmatch('[0-9]{1,15}', pid) or status not in STATUS or not 0 < at <= now:
                    raise ValueError('INVALID_STATUS')
                normalize_name(name)
                detail = item.get('details', {})
                note = ' · '.join(str(detail.get(k) or '') for k in ('type', 'detail', 'side')).strip(' ·')[:300]
                rows.append(dict(team_id=tid, team_name=ids[tid]['name'], player_id=pid, player_name=name,
                                 status=status, source='ESPN', status_updated_at_utc=at, note=note,
                                 identity_status='SOURCE_PLAYER_ID', independent_status_verified=False))
            except (KeyError, ValueError, TypeError):
                rejected += 1
    return rows, rejected


def roster_ids(document, team, season):
    if (document['team']['id'] != team['id'] or
            team_key(document['team']['displayName']) != team_key(team['name']) or
            document['season']['year'] != int(season[-4:])):
        raise ValueError('ROSTER_DIRECTORY_TEAM_OR_SEASON_MISMATCH')
    athletes = document['athletes']
    if not isinstance(athletes, list) or len(athletes) > 100:
        raise ValueError('ROSTER_DIRECTORY_BUDGET')
    result = {}; duplicate_keys = set(); id_keys = {}
    for athlete in athletes:
        pid = athlete['id']; key = player_key(athlete['displayName'])
        if not re.fullmatch('[0-9]{1,15}', pid):
            raise ValueError('ROSTER_DIRECTORY_PLAYER_ID')
        if key in result:
            duplicate_keys.add(key)
        if pid in id_keys:
            duplicate_keys.update((key, id_keys[pid]))
        result[key] = pid; id_keys[pid] = key
    for key in duplicate_keys:
        result.pop(key, None)
    return result


def _official_pdf_abbreviation(team):
    """Use exact ESPN name+code pairs for differing official NBA PDF codes.

    This adapter is only called after the event/team/season identity check in
    bind_summary. A name or an abbreviation alone must never authorize an
    alias, and unfamiliar franchises retain their original source code.
    """
    from core.team_identity import nba_official_code
    return nba_official_code(team['name'],team['abbreviation'])


def nba_rows(extraction, teams, directories, context, report_at):
    start = datetime.fromtimestamp(context['fixture_start_utc'], ZoneInfo('America/New_York'))
    matchup = _official_pdf_abbreviation(teams['away'])+'@'+_official_pdf_abbreviation(teams['home'])
    result = []; rejected = 0
    for row in extraction.get('rows', []):
        if row.get('matchup') != matchup:
            continue
        try:
            # Check the game date and clock too, not just a recurring team pair.
            day = datetime.strptime(row['game_date'], '%m/%d/%Y').date()
            clock = re.fullmatch(r'(\d{1,2}):(\d{2})(?:\s*(AM|PM))?(?:\s*\(ET\))?', row['game_time'], re.I)
            if clock is None:
                raise ValueError('NBA_GAME_CLOCK')
            hour, minute = int(clock[1]), int(clock[2])
            if clock[3]:
                if not 1 <= hour <= 12: raise ValueError('NBA_GAME_CLOCK')
                hour = hour % 12 + (12 if clock[3].upper() == 'PM' else 0)
            precision = 'EXPLICIT_24H_OR_MERIDIEM'
            if not clock[3] and 1 <= hour <= 12:
                # NBA tables use 07:00(ET) without an AM/PM marker. Do not
                # pretend this proves a UTC clock; date+ordered pair binds the
                # observation and the display exposes the clock limitation.
                precision = 'MERIDIEM_NOT_STATED'
                matches_clock = (hour % 12, minute) == (start.hour % 12, start.minute)
            else:
                matches_clock = (hour, minute) == (start.hour, start.minute)
            if day != start.date() or not matches_clock:
                raise ValueError('NBA_GAME_CLOCK_MISMATCH')
            found = [t for t in teams.values() if team_key(t['name']) == team_key(row['team'])]
            if len(found) != 1 or row['status'] not in STATUS:
                raise ValueError('NBA_TEAM_OR_STATUS')
            team = found[0]; key = player_key(row['player_name'])
            pid = directories.get(team['id'], {}).get(key)
            result.append(dict(team_id=team['id'], team_name=team['name'], player_id=pid,
                player_name=row['player_name'], status=row['status'], source='NBA_OFFICIAL_PDF',
                status_updated_at_utc=report_at, note=row['reason'][:300],
                source_clock_precision=precision,
                identity_status='EXACT_ESPN_ROSTER_MATCH' if pid else 'PLAYER_ID_NOT_VERIFIED',
                independent_status_verified=False))
        except (KeyError, ValueError, TypeError):
            rejected += 1
    return result, rejected


def pdf_extract(path, *, deadline):
    if importlib.util.find_spec('pdfplumber') is None:
        return dict(status='PDF_DEPENDENCY_MISSING', rows=[], extraction_verified=False)
    remaining = min(6, deadline-time.monotonic())
    if remaining <= 0: raise TimeoutError('ROSTER_PDF_BUDGET')
    # The parser needs no credentials or network configuration. An explicit
    # allowlist also excludes provider aliases such as API_BASKETBALL_KEY.
    env = {k: os.environ[k] for k in ('PATH','PYTHONPATH','LANG','LC_ALL','TMPDIR') if k in os.environ}
    env.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MALLOC_ARENA_MAX='1', PYTHONDONTWRITEBYTECODE='1')
    run = subprocess.run([sys.executable, '-m', 'hybrid_engine.roster_pdf_worker', str(path)],
                         capture_output=True, timeout=remaining, env=env, check=False)
    if run.returncode or len(run.stdout) > 512*1024:
        return dict(status='PDF_WORKER_RESOURCE_OR_PARSE_FAILURE', rows=[], extraction_verified=False)
    return json.loads(run.stdout)


def review_diagnostics(review):
    """Safe bounded evidence summary; not an eligibility or playing assessment."""
    grouped={}
    for r in review.get('records',[]):
        if r.get('status') not in ('Out','Suspended'): continue
        key=(r.get('team_id'),r.get('player_id') or 'UNMAPPED:'+str(r.get('player_name','')))
        item=grouped.setdefault(key,dict(team=str(r.get('team_name',''))[:160],
            player=str(r.get('player_name',''))[:160],player_id=r.get('player_id'),sources=set()))
        item['sources'].add(r['source'])
    missing=[]
    for item in grouped.values():
        absent={'ESPN','NBA_OFFICIAL_PDF'}-item['sources']
        if absent:
            missing.append(dict(item,sources=sorted(item['sources']),missing_sources=sorted(absent)))
    return dict(official_stage=review.get('official_stage'),official_code=review.get('official_code'),
        official_http_status=review.get('official_http_status'),
        official_source_failure=review.get('official_source_failure'),
        official_pdf_sha256=review.get('official_pdf_sha256'),official_rows_sha256=review.get('official_rows_sha256'),
        official_pdf_http_status=review.get('official_pdf_http_status'),
        directory_witnesses=review.get('directory_witnesses',{}),
        official_extraction_receipt_sha256=review.get('official_extraction_receipt_sha256'),
        official_worker_row_schema_verified=review.get('official_worker_row_schema_verified'),
        official_target_identity_unmatched=review.get('official_target_identity_unmatched'),
        official_target_team_rows=review.get('official_target_team_rows'),
        official_fixture_rejected_rows=review.get('official_fixture_rejected_rows'),
        espn_directory_unmatched=review.get('espn_directory_unmatched'),
        official_target_status_conflicts=review.get('official_target_status_conflicts'),
        official_extraction_status=review.get('official_extraction_status'),
        official_parsed_rows=review.get('official_parsed_rows'),
        official_fixture_rows=review.get('official_fixture_rows'),
        official_expected_matchup=review.get('official_expected_matchup'),
        official_report_matchups_seen=review.get('official_report_matchups_seen'),
        official_note_scope=review.get('official_note_scope'),
        official_discovery_mode=review.get('official_discovery_mode'),
        latest_report_verified=review.get('latest_report_verified'),
        official_pdf_clock_verified=review.get('official_pdf_clock_verified'),
        index_failure=review.get('index_failure'),
        alternate_index_failure=review.get('alternate_index_failure'),
        public_cdn_probe_attempted=review.get('public_cdn_probe_attempted',False),
        public_cdn_failure_http_status=review.get('public_cdn_failure_http_status'),
        public_cdn_candidates_maximum=review.get('public_cdn_candidates_maximum'),
        successful_source_urls=[s.get('url') for s in review.get('sources',[])],
        missing_absence_corroboration=missing[:20],missing_absence_count=len(missing),
        diagnostic_only=True,confidence_index=None)


def inspect_review(directory,fixture_id):
    """Read old source observations without API requests, rewrites or backfill."""
    root=local_path(directory); selected=None; scanned=0
    rejected=0; complete=True; began=time.monotonic()
    for path in root.glob('review-*.json'):
        if scanned>=20000 or time.monotonic()-began>=30:
            complete=False;break
        scanned+=1
        try:
            if path.is_symlink() or path.stat().st_size>1024*1024:
                raise ValueError('ROSTER_INSPECTION_FILE_BUDGET')
            w=json.loads(path.read_text()); p=w['payload']
            if fixture_id not in p['provider_fixture_ids']:continue
            if digest(p)!=w['sha256'] or path.stem!='review-'+w['sha256']:
                raise ValueError('ROSTER_INSPECTION_PIN')
            if type(p['observed_at_utc']) is not int or p['observed_at_utc']<=0:
                raise ValueError('ROSTER_INSPECTION_CLOCK')
            if selected is None or (p['observed_at_utc'],w['sha256'])>(selected['payload']['observed_at_utc'],selected['sha256']):
                selected=w
        except (ValueError,KeyError,TypeError,OSError):
            rejected+=1
    scan=dict(scanned=scanned,rejected=rejected,complete=complete and rejected==0)
    if selected is None:
        return dict(status='ARCHIVE_UNAVAILABLE' if scan['complete'] else 'ROSTER_INSPECTION_PARTIAL',
                    scan=scan,diagnostic_only=True,api_requests_made=0,forecast_changed=False)
    p=selected['payload']
    return dict(status='READ_ONLY_ARCHIVED_ROSTER_DIAGNOSTIC' if scan['complete'] else 'ROSTER_INSPECTION_PARTIAL',
        scan=scan,provider_fixture_ids=p['provider_fixture_ids'],
        observed_at_utc=p['observed_at_utc'],source_review_sha256=selected['sha256'],
        details=review_diagnostics(p),legacy_failure_stage_unknown=bool(p.get('warnings') and not p.get('official_stage')),
        api_requests_made=0,forecast_changed=False,online_training=False,production_changed=False)


def official_error_code(exc):
    if isinstance(exc,SourceDeferred):return str(exc)
    known={'ROSTER_SOURCE_UNAVAILABLE','ROSTER_SOURCE_COOLDOWN','ROSTER_SOURCE_PIN_OR_CLOCK',
        'INVALID_OFFICIAL_PDF','ROSTER_PDF_ARCHIVE_CONFLICT','ROSTER_EXTRACTION_PIN',
        'INCONSISTENT_INJURY_REPORT_PAGE_TITLE','UNVERIFIED_INJURY_CONTINUATION_LAYOUT',
        'EXPLICIT_REPORT_TOO_OLD','EXPLICIT_REPORT_TITLE_NOT_VERIFIED','EXPLICIT_REPORT_TITLE_CLOCK_MISMATCH',
        'EXPLICIT_REPORT_BODY_CHANGED'}
    if str(exc) in known: return str(exc)
    if isinstance(exc,(TimeoutError,subprocess.TimeoutExpired)): return 'OFFICIAL_SOURCE_OR_PARSE_TIMEOUT'
    if isinstance(exc,OSError): return 'OFFICIAL_ARCHIVE_IO_ERROR'
    return 'OFFICIAL_SCHEMA_OR_EXTRACTION_ERROR'


class CurrentRosterReview:
    def __init__(self, directory, *, getter=native_get, extractor=pdf_extract, clock=time.time, report_archive=None,
                 bounded_public_pdf_fallback=False, publisher=None, byte_publisher=None):
        self.directory = local_path(directory); self.directory.mkdir(parents=True, exist_ok=True)
        self.getter = getter; self.extractor = extractor; self.clock = clock
        self.publisher=publisher;self.byte_publisher=byte_publisher
        self.guarded_publication=publisher is not None
        self.lock = threading.Lock(); self.cache = {}; self.sources = {}; self.cooldowns = {}
        self.last_source_failure=None
        self.report_archive=None if report_archive is None else local_path(report_archive)
        self.bounded_public_pdf_fallback=bool(bounded_public_pdf_fallback)
        self.failure_codes={}
        self.backoff_directory=self.report_archive if self.report_archive is not None else self.directory

    def _publish(self,path,payload):
        (self.publisher or publish_json)(path,payload)

    def _public_pdf_after_two_403s(self,deadline):
        """Public CDN fallback, not an index or proof of being the latest report.

        Only the current ET quarter-hour and the immediately preceding one may
        be tested. Every URL is checked against the strict allowlist and the
        30-minute clock gate. No auth emulation, redirects, source enumeration,
        stale/backfilled rows, or hypothetical injury records.
        """
        from hybrid_engine.official_report_link import reference
        now=int(self.clock())
        slot=now-now%900
        for timestamp in (slot,slot-900):
            eastern=datetime.fromtimestamp(timestamp,ZoneInfo('America/New_York'))
            url=('https://ak-static.cms.nba.com/referee/injury/Injury-Report_'
                +eastern.strftime('%Y-%m-%d_%I_%M%p')+'.pdf')
            try:
                ref=reference(url,now)
                pdf=self._get(url,deadline)
                if not pdf['body'].startswith(b'%PDF-'):
                    raise ValueError('INVALID_OFFICIAL_PDF')
                return ref,pdf
            except (ValueError,KeyError,TimeoutError):
                # 404 means that a scheduled time slot might not exist yet.
                # Access denied and rate limits are NEVER bypassed by probing
                # the adjacent slot, even though it is a public host.
                failure=self.last_source_failure
                if (isinstance(failure,dict) and
                        failure.get('http_status') in (401,403,429)):
                    break
                if time.monotonic()>=deadline:
                    break
        return None,None

    def _get(self, url, deadline):
        self.last_source_failure=None
        if not allowed_url(url): raise ValueError('ROSTER_SOURCE_URL_REFUSED')
        now = int(self.clock())
        prior = self.sources.get(url)
        if prior and 0 <= now-prior['observed_at_utc'] < TTL:
            return prior
        if now < self.cooldowns.get(url, 0):
            self.last_source_failure=dict(self.failure_codes.get(url) or {},status='ROSTER_SOURCE_COOLDOWN',
                actual_http_attempted=False,next_attempt_utc=self.cooldowns[url])
            raise ValueError('ROSTER_SOURCE_COOLDOWN')
        if self.guarded_publication:
            self.byte_publisher(self.backoff_directory/'.nba-source-access.lock',b'')
            r = persistent_roster_request(self.backoff_directory,self.getter,url,deadline=deadline,clock=self.clock,publisher=self._publish,sealed_lock=True)
        else:
            r = persistent_roster_request(self.backoff_directory,self.getter,url,deadline=deadline,clock=self.clock,publisher=self._publish)
        if not isinstance(r,dict):r=dict(status='SOURCE_UNAVAILABLE')
        if r.get('status') != 'RECEIVED':
            self.cooldowns[url] = max(now+max(30,retry_delay(r.get('retry_after'),now=now)),r.get('next_attempt_utc',0))
            status=r.get('http_status')
            self.last_source_failure=dict(url=url,http_status=status if type(status) is int and 100<=status<=599 else None,
                status=r.get('status'),next_attempt_utc=r.get('next_attempt_utc'),
                actual_http_attempted=r.get('actual_http_attempted'),prior_failure_url=r.get('prior_failure_url'))
            if (url.startswith('https://official.nba.com/') and status in (301,308)
                    and r.get('canonical_index_redirect_url')==NBA_COM_INJURY_INDEX):
                self.last_source_failure['canonical_index_redirect_url']=NBA_COM_INJURY_INDEX
            self.failure_codes[url]=deepcopy(self.last_source_failure)
            raise ValueError('ROSTER_SOURCE_UNAVAILABLE')
        now = int(self.clock()); body = r['body']
        if (r['url'] != url or r.get('http_status',200)!=200 or type(body) is not bytes or len(body) > MAX_BYTES or
                hashlib.sha256(body).hexdigest() != r['body_sha256'] or
                type(r['started_at_utc']) is not int or type(r['observed_at_utc']) is not int or
                not 0 < r['started_at_utc'] <= r['observed_at_utc'] <= now or now-r['observed_at_utc'] > TTL):
            raise ValueError('ROSTER_SOURCE_PIN_OR_CLOCK')
        # Content-addressed JSON envelope stores exact bytes via hex, never overwrite.
        pin = digest({k: v for k, v in r.items() if k != 'body'})
        self._publish(self.directory/('source-'+pin+'.json'), {**{k: v for k, v in r.items() if k != 'body'}, 'body_hex': body.hex()})
        while self.sources and (len(self.sources) >= 16 or sum(len(x['body']) for x in self.sources.values())+len(body) > MAX_BYTES):
            self.sources.pop(next(iter(self.sources)))
        if len(body) <= MAX_BYTES: self.sources[url] = r
        return r

    def review(self, context):
        now = int(self.clock()); key = digest(context)
        base = dict(format='CURRENT_NBA_ROSTER_REVIEW_V1', fixture_id=context['fixture_id'],
            season=context['season'], provider_fixture_ids=list(context['provider_fixture_ids']),
            model_digest=context.get('model_digest'),
            original_snapshot_sha256=context['original_snapshot_sha256'], prediction_utc=context['prediction_generated_at_utc'],
            fixture_start_utc=context['fixture_start_utc'], observed_at_utc=now,
            record_class='SOURCE_ACCESS_PROBE_NOT_FORECAST_LINKED' if context.get('source_probe') is True else 'CURRENT_OBSERVATION_NOT_FORECAST_INPUT', latest_report_verified=False, forecast_changed=False,
            model_adjustment_applied=False, lineup_verified=False, confidence_index=None,
            actual_telegram_delivery_verified=False, records=[], sources=[], warnings=[])
        if now >= context['fixture_start_utc']:
            return dict(base, status='POST_TIPOFF_NO_CURRENT_BACKFILL')
        cached = self.cache.get(key)
        if cached and 0 <= now-cached['observed_at_utc'] < TTL and now < cached['valid_until_utc']:
            return deepcopy(cached)
        if not self.lock.acquire(blocking=False): return dict(base, status='REVIEW_BUSY')
        deadline = time.monotonic()+18
        try:
            fid = context['provider_fixture_ids'][0]
            r = self._get(PREFIX+'summary?event='+fid, deadline)
            document = json.loads(r['body']); teams = bind_summary(document, context, int(self.clock()))
            rows, rejected = espn_rows(document, teams, int(self.clock()))
            base['records'] = rows; base['rejected_rows'] = rejected
            base['sources'].append({k: v for k, v in r.items() if k != 'body'})
            stage='INDEX_FETCH'
            try:
                explicit=None
                preloaded_pdf=None
                index=None
                discovery='LIVE_OFFICIAL_INDEX'
                try:
                    index=self._get(season_index(context['season']),deadline)
                except (ValueError,SourceDeferred):
                    # Public first-party NBA.com index is an official second
                    # publication path; never enumerate PDF timestamps or
                    # spoof authentication/redirects. A permanent redirect is
                    # accepted ONLY when the native response names the exact
                    # already-allowlisted NBA.com index. No generic redirects.
                    denied=self.last_source_failure
                    canonical=(isinstance(denied,dict) and denied.get('http_status') in (301,308)
                        and denied.get('canonical_index_redirect_url')==NBA_COM_INJURY_INDEX)
                    if not denied or not (denied.get('http_status')==403 or canonical):
                        raise
                    # Record the original 403 separately from any fallback
                    # failure. A later 404 cannot erase the real first denial.
                    primary_failure=deepcopy(denied)
                    base['index_failure']=dict(stage='INDEX_FETCH',http_status=denied['http_status'])
                    if canonical:base['canonical_index_redirect_url']=NBA_COM_INJURY_INDEX
                    try:
                        index=self._get(NBA_COM_INJURY_INDEX,deadline)
                    except (ValueError,KeyError,SourceDeferred) as alternate_exc:
                        alternate_failure=self.last_source_failure
                        if (isinstance(alternate_failure,dict) and
                                alternate_failure.get('url')==NBA_COM_INJURY_INDEX):
                            http=alternate_failure.get('http_status')
                            base['alternate_index_failure']=dict(
                                http_status=http if type(http) is int and 100<=http<=599 else None)
                        # The first-party page may also be unreachable. Keep
                        # the *original* 403 as the operative source failure,
                        # while exposing secondary failure distinctly.
                        self.last_source_failure=primary_failure
                        # Prefer a user-imported, content-pinned, fresh
                        # official report. When none exists, the isolated test
                        # bot may probe at most two public quarter-hour CDN
                        # documents; validate title, clock and exact fixture.
                        from hybrid_engine.official_report_link import select_link,reference,MAX_AGE
                        selected=(select_link(self.report_archive,context['season'],int(self.clock()))
                                  if self.report_archive is not None else None)
                        if selected is not None:
                            explicit,entry_pin=selected
                            ref=reference(explicit['url'],int(self.clock()))
                            base.update(official_discovery_mode='EXPLICIT_OFFICIAL_CDN_LINK',
                                latest_report_verified=False,
                                explicit_report_entry_sha256=entry_pin,
                                explicit_report_expires_at_utc=ref['report_timestamp_utc']+MAX_AGE)
                            base['warnings'].append('INDEX_403_EXPLICIT_LINK_NOT_ASSERTED_LATEST' if not canonical
                                else 'CANONICAL_INDEX_EXPLICIT_LINK_NOT_ASSERTED_LATEST')
                        elif (self.bounded_public_pdf_fallback and
                              not isinstance(alternate_exc,SourceDeferred) and
                              primary_failure.get('http_status')==403 and
                              isinstance(alternate_failure,dict) and
                              alternate_failure.get('http_status')==403):
                            base['public_cdn_probe_attempted']=True
                            base['public_cdn_candidates_maximum']=2
                            ref,preloaded_pdf=self._public_pdf_after_two_403s(deadline)
                            if ref is None:
                                candidate_failure=self.last_source_failure
                                if isinstance(candidate_failure,dict):
                                    status=candidate_failure.get('http_status')
                                    base['public_cdn_failure_http_status']=(
                                        status if type(status) is int and 100<=status<=599 else None)
                                self.last_source_failure=primary_failure
                                raise ValueError('ROSTER_SOURCE_UNAVAILABLE')
                            base.update(official_discovery_mode='BOUNDED_PUBLIC_OFFICIAL_CDN',
                                latest_report_verified=False,
                                explicit_report_expires_at_utc=ref['report_timestamp_utc']+MAX_AGE,
                                public_cdn_candidates_maximum=2)
                            base['warnings'].append('DUAL_INDEX_403_PUBLIC_PDF_NOT_ASSERTED_LATEST')
                        else:
                            # P0 may try the already allowlisted independent official
                            # publication index once; never probe guessed CDN slots
                            # after that index is denied by the scoped source guard.
                            if isinstance(alternate_exc,SourceDeferred):
                                self.last_source_failure=alternate_failure or primary_failure
                                raise
                            raise ValueError('ROSTER_SOURCE_UNAVAILABLE')
                    else:
                        discovery='LIVE_NBA_COM_OFFICIAL_INDEX'
                if index is not None:
                    base['sources'].append({k:v for k,v in index.items() if k!='body'})
                    stage='INDEX_DISCOVERY'
                    ref=latest_report(index['body'],int(self.clock()),context['season'])
                    base.update(official_discovery_mode=discovery,
                                latest_report_verified=ref is not None)
                base['official_report'] = ref
                base.update(official_stage=stage,official_code='NO_RECENT_PUBLISHED_REPORT')
                if ref:
                    stage='PDF_FETCH'
                    pdf = preloaded_pdf or self._get(ref['source_url'], deadline)
                    if explicit and pdf['body_sha256']!=explicit['pdf_sha256']:
                        raise ValueError('EXPLICIT_REPORT_BODY_CHANGED')
                    base['sources'].append({k: v for k, v in pdf.items() if k != 'body'})
                    stage='PDF_ARCHIVE'
                    path = self.directory/('pdf-'+pdf['body_sha256']+'.pdf')
                    if not pdf['body'].startswith(b'%PDF-'): raise ValueError('INVALID_OFFICIAL_PDF')
                    if self.byte_publisher is not None:
                        self.byte_publisher(path,pdf['body'])
                    else:
                        try:
                            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                        except FileExistsError:
                            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != pdf['body_sha256']:
                                raise ValueError('ROSTER_PDF_ARCHIVE_CONFLICT')
                        else:
                            with os.fdopen(fd, 'wb') as stream: stream.write(pdf['body']); stream.flush(); os.fsync(stream.fileno())
                    stage='PDF_EXTRACTION'
                    extraction = self.extractor(path, deadline=deadline)
                    if explicit or preloaded_pdf is not None or extraction.get('report_titles') or (pdf.get('http_status')==200 and extraction.get('rows')):
                        from hybrid_engine.official_report_link import assert_report_title,reference
                        if explicit or preloaded_pdf is not None:
                            reference(ref['source_url'],int(self.clock()))
                        assert_report_title(extraction,ref)
                        base['official_pdf_clock_verified']=True
                    base['official_extraction_status'] = extraction['status']
                    # Team-code diagnostics only: no player/medical details,
                    # and never use these codes to waive exact fixture checks.
                    expected_pdf_pair=(_official_pdf_abbreviation(teams['away'])+'@'+
                                       _official_pdf_abbreviation(teams['home']))
                    pdf_pairs=sorted(set(str(x.get('matchup')) for x in
                        extraction.get('rows',[]) if isinstance(x,dict) and
                        re.fullmatch(r'[A-Z]{2,4}@[A-Z]{2,4}',
                                     str(x.get('matchup')))))[:40]
                    base['official_expected_matchup']=expected_pdf_pair
                    base['official_report_matchups_seen']=pdf_pairs
                    base.update(official_stage=stage,official_code=extraction['status'],
                        official_parsed_rows=len(extraction.get('rows',[])),
                        official_parser_rejected_count=extraction.get('rejected_count'),
                        official_parser_version=extraction.get('parser_version'),
                        official_note_scope='ROW_FRAGMENTS_NOT_FULL_MEDICAL_REASONS' if
                            any(row.get('reason_fragment') for row in extraction.get('rows',[])) else 'SOURCE_TABLE_CELLS')
                    base['official_pdf_sha256']=pdf['body_sha256']
                    base['official_pdf_http_status']=pdf.get('http_status')
                    base['official_rows_sha256']=extraction.get('rows_sha256')
                    base['official_worker_row_schema_verified']=extraction.get('worker_row_schema_verified')
                    base['official_worker_report_completeness_verified']=False
                    if extraction.get('rows'):
                        if (extraction.get('source_pdf_sha256') != pdf['body_sha256'] or
                                extraction.get('rows_sha256') != digest(extraction['rows']) or
                                len(extraction['rows']) > 500):
                            raise ValueError('ROSTER_EXTRACTION_PIN')
                        extraction_pin=digest(extraction)
                        self._publish(self.directory/('pdf-extraction-'+extraction_pin+'.json'),extraction)
                        base['official_extraction_receipt_sha256']=extraction_pin
                        directories = {}; base['directory_witnesses']={}
                        stage='PLAYER_IDENTITIES'
                        for team in teams.values():
                            try:
                                dr = self._get(PREFIX+'teams/'+team['id']+'/roster?season='+context['season'][-4:], deadline)
                                raw=json.loads(dr['body'])
                                directories[team['id']] = roster_ids(raw, team, context['season'])
                                ids=directories[team['id']]
                                base['directory_witnesses'][team['id']]=dict(team_id=team['id'],season=context['season'],
                                    players=sorted(ids.values()),name_to_id=ids,source_url=dr['url'],
                                    body_sha256=dr['body_sha256'],observed_at_utc=dr['observed_at_utc'],
                                    http_status=dr.get('http_status'),complete=8<=len(ids)<=30 and len(ids)==len(raw['athletes']) and len(set(ids.values()))==len(ids))
                                base['sources'].append({k: v for k, v in dr.items() if k != 'body'})
                            except (ValueError, KeyError, TypeError, OSError):
                                base['warnings'].append('PLAYER_DIRECTORY_UNVERIFIED')
                        stage='FIXTURE_ROWS'
                        official, rejected = nba_rows(extraction, teams, directories, context, ref['report_timestamp_utc'])
                        base['records'].extend(official); base['rejected_rows'] += rejected
                        base['official_fixture_rejected_rows']=rejected
                        base['official_target_identity_unmatched']=sum(r.get('identity_status')!='EXACT_ESPN_ROSTER_MATCH' for r in official)
                        base['official_target_team_rows']={t['id']:sum(r['team_id']==t['id'] for r in official) for t in teams.values()}
                        base['espn_directory_unmatched']=sum(directories.get(r['team_id'],{}).get(player_key(r['player_name']))!=r['player_id'] for r in rows if r['source']=='ESPN')
                        # Preserve the original source player ID as evidence but
                        # never feed a contradicted ID into the rotation path.
                        for r in rows:
                            if r['source']=='ESPN' and r['team_id'] in directories and directories[r['team_id']].get(player_key(r['player_name']))!=r['player_id']:
                                r['source_player_id']=r['player_id'];r['player_id']=None
                                r['identity_status']='PLAYER_ID_NOT_VERIFIED'
                        base['official_target_status_conflicts']=[]
                        for tid,pid in sorted({(r['team_id'],r['player_id']) for r in official if r['player_id']}):
                            grouped=[r for r in base['records'] if r['team_id']==tid and r['player_id']==pid]
                            if status_relationship(grouped)=='CONFLICTING_STATUS_DESIGNATIONS':
                                base['official_target_status_conflicts'].append(dict(team_id=tid,player_id=pid))
                        base.update(official_stage=stage,official_fixture_rows=len(official),
                            official_code='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED' if official else 'NO_MATCHING_OFFICIAL_ROWS')
            except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired, SourceDeferred) as exc:
                base.update(official_stage=stage,official_code=official_error_code(exc))
                if stage in ('INDEX_FETCH','PDF_FETCH') and self.last_source_failure:
                    base['official_http_status']=self.last_source_failure.get('http_status')
                    base['official_source_failure']=deepcopy(self.last_source_failure)
                base['warnings'].append('OFFICIAL_REPORT_UNAVAILABLE_OR_UNVERIFIED')
            now = int(self.clock()); base['observed_at_utc'] = now
            base['valid_until_utc'] = min([context['fixture_start_utc'], now+TTL]+
                                         [s['observed_at_utc']+TTL for s in base['sources']])
            if base.get('explicit_report_expires_at_utc') is not None:
                base['valid_until_utc']=min(base['valid_until_utc'],base['explicit_report_expires_at_utc'])
            if now >= context['fixture_start_utc']:
                base.update(status='TIPOFF_DURING_REVIEW', records=[])
            else:
                base['status'] = 'CURRENT_SOURCE_OBSERVATIONS' if base['records'] else 'NO_SOURCE_STATUS_RECORDS'
                if now >= base['valid_until_utc']:
                    base['status'] = 'SOURCE_OBSERVATIONS_STALE'
            base['source_available_after_original_forecast'] = (None if base['prediction_utc'] is None else
                any(s['observed_at_utc'] > base['prediction_utc'] for s in base['sources']))
            wrapped = dict(payload=base, sha256=digest(base))
            self._publish(self.directory/('review-'+wrapped['sha256']+'.json'), wrapped)
            if len(self.cache) >= 32: self.cache.pop(next(iter(self.cache)))
            self.cache[key] = deepcopy(base)
            return base
        except (ValueError, KeyError, TypeError, OSError):
            return dict(base, status='SOURCE_OR_FIXTURE_REVIEW_FAILED', records=[])
        finally:
            self.lock.release()


def render_review(review):
    esc = html.escape
    lines = ['🏥 <b>GÜNCEL KADRO / SAKATLIK GÖZLEMİ</b>',
             'İlk tahminin girdisi değildir; skor ve eski kayıt değiştirilmedi.',
             'Kontrol: '+tsi(review['observed_at_utc'])]
    if review['status'] in ('POST_TIPOFF_NO_CURRENT_BACKFILL', 'TIPOFF_DURING_REVIEW'):
        lines.append('Maç başladı; güncel bilgiler geçmiş maç öncesi kadrosu olarak toplanmadı.')
    elif review['status'] in ('SOURCE_OR_FIXTURE_REVIEW_FAILED', 'REVIEW_BUSY'):
        lines.append('Kaynak/maç denetimi tamamlanamadı; bu, sakat veya cezalı oyuncu yok demek değildir.')
    elif review['status'] == 'SOURCE_OBSERVATIONS_STALE':
        lines.append('Kaynak gözlemi inceleme sırasında eskidi; güncel kadro onayı değildir.')
    rows = review['records']; groups = {}
    for row in rows:
        key = (row['team_id'], row.get('player_id') or player_key(row['player_name']))
        groups.setdefault(key, []).append(row)
    for entries in groups.values():
        relation=status_relationship(entries)
        if relation=='CONFLICTING_STATUS_DESIGNATIONS':
            lines.append('⚠️ Kaynak durumları uyuşmuyor; katılım veya dakika tahmini yapılamadı.')
        elif relation=='BROAD_TRACKER_WITH_UNCERTAIN_OFFICIAL_NOT_CONTRADICTORY':
            lines.append('ℹ️ ESPN gün-gün izleme ile NBA maç bazlı belirsiz katılım sınıfları kesin çelişki değildir. '
                         'Oyuncunun oynayacağı ve kaç dakika alacağı hâlâ doğrulanmadı.')
        # Two source rows describe one player, not two absent players.
        # Show each source's designation and clock without duplicate headings.
        first=next((r for r in entries if r['source']=='ESPN'),entries[0])
        lines.extend(['','<b>'+esc(first['team_name'])+' · '+esc(first['player_name'])+'</b>'])
        for row in entries:
            src='NBA resmî rapor metni' if row['source']=='NBA_OFFICIAL_PDF' else 'ESPN maç kaydı'
            lines.append('• '+esc(src)+' · '+esc(STATUS[row['status']]))
            if row['player_name']!=first['player_name']:
                lines.append('Kaynak ad biçimi: '+esc(row['player_name']))
            lines.append('Kaynak durum zamanı: '+tsi(row['status_updated_at_utc']))
            if row['note']: lines.append('Kaynak notu: '+esc(row['note']))
            if review['observed_at_utc']-row['status_updated_at_utc']>24*3600:
                lines.append('Durum kaydının tarihi eski; bugünkü oynama durumunun onayı değildir.')
            if re.search(r'\bsuspend|\bsuspension', row['note'], re.I) or row['status'] == 'Suspended':
                lines.append('Kaynakta ceza bildirimi var; bağımsız uygunluk denetimi yapılmadı.')
            if row['identity_status'] == 'PLAYER_ID_NOT_VERIFIED':
                lines.append('Oyuncu kimliği bağımsız eşleşmedi; ham rapor satırı.')
    if any(row.get('source_clock_precision')=='MERIDIEM_NOT_STATED' for row in rows):
        lines.extend(['','Saat notu: PDF maç saati alanında AM/PM belirtilmemiş; tarih, sıralı takım çifti ve 12 saatlik saat değeri ESPN maç kaydıyla eşleştirildi. PDF yayın saati bu uyarıdan ayrıdır.'])
    if not rows:
        lines.append('Gösterilebilir oyuncu durum kaydı yok. Boş liste, tam kadro veya ceza yokluğu kanıtı değildir.')
    ref = review.get('official_report')
    if ref:
        lines.extend(['', 'NBA rapor yayını: '+tsi(ref['report_timestamp_utc']), esc(ref['source_url'])])
        if review.get('official_extraction_status') == 'PDF_DEPENDENCY_MISSING':
            lines.append('NBA PDF ayrıştırıcısı kurulu değil; resmî rapor içeriği doğrulanmadı.')
        elif not any(r['source'] == 'NBA_OFFICIAL_PDF' for r in rows):
            lines.append('Bu maç için resmî rapor satırı eşleştirilemedi; rapor verilmiş sayılmadı.')
    if review.get('warnings'): lines.append('Bazı kaynaklar veya oyuncu kimlikleri doğrulanamadı.')
    if review.get('official_discovery_mode')=='EXPLICIT_OFFICIAL_CDN_LINK':
        lines.append('NBA dizini 403 verdi; açıkça eklenen taze resmî PDF bağlantısı kullanıldı. En güncel rapor olduğu doğrulanmadı.')
    elif review.get('official_discovery_mode')=='BOUNDED_PUBLIC_OFFICIAL_CDN':
        if review.get('official_pdf_clock_verified') is True and review.get('official_stage')=='FIXTURE_ROWS':
            matched=review.get('official_fixture_rows',0)>0
            scope='maç oyuncu satırları eşleşti' if matched else 'bu maçın oyuncu satırları eşleşmedi'
            lines.append('İki resmî rapor dizini 403 verdi; resmî CDN üzerindeki sınırlı otomatik kontrolde PDF başlığı ve yayın saati doğrulandı; '+scope+'. En son yayımlanan rapor olduğu ayrıca doğrulanmadı.')
        else:
            lines.append('İki resmî dizin 403 verdi; resmî CDN yedek erişimi denendi ancak rapor içeriğinin güvenilir maç doğrulaması tamamlanmadı.')
    if review.get('official_stage'):
        stages={'INDEX_FETCH':'NBA sayfasına erişim','INDEX_DISCOVERY':'Yayımlanmış rapor seçimi',
            'PDF_FETCH':'PDF indirme','PDF_ARCHIVE':'PDF bütünlüğü ve arşiv',
            'PDF_EXTRACTION':'PDF ayrıştırma','PLAYER_IDENTITIES':'Oyuncu kimliği',
            'FIXTURE_ROWS':'Rapordaki maç eşleştirmesi'}
        lines.append('Resmî kaynak aşaması: '+stages.get(review['official_stage'],'Kaynak denetimi'))
        lines.append('Tanı kodu: '+esc(review.get('official_code')))
        if review.get('official_http_status') is not None:
            lines.append('Kaynak HTTP yanıtı: '+str(review['official_http_status']))
        if review.get('official_note_scope')=='ROW_FRAGMENTS_NOT_FULL_MEDICAL_REASONS':
            lines.append('Resmî rapor notları satır parçaları olabilir; tıbbi neden veya oyuncu etkisi çıkarılmadı.')
    for source in review['sources']:
        lines.append(esc(source['url']))
        lines.append('Kaynak SHA: '+source['body_sha256'][:12]+' · Erişim: '+tsi(source['observed_at_utc']))
    lines.extend(['', 'Kayıtlar kaynak gözlemidir; bağımsız tıbbi/ceza uygunluğu doğrulaması değildir.',
        'Bu bölüm yalnız kaynak gözlemleridir; kesin ilk beş veya dakika bilgisi içermez. Burada yeni skor hesaplanmadı, kaynak gözlemleri doğrudan modele uygulanmadı.',
        'NOT_CALIBRATED · Güven endeksi yok'])
    return '\n'.join(lines)


def main():
    """Public access probe without inventing a forecast or old prediction time."""
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture-id', required=True)
    parser.add_argument('--output-directory', required=True)
    parser.add_argument('--inspect',action='store_true',help='Read last archived source review; no network or writes')
    args = parser.parse_args()
    if re.fullmatch('[0-9]{1,15}', args.fixture_id) is None:
        parser.error('ESPN maç kimliği sayısal olmalıdır')
    if args.inspect:
        print(json.dumps(inspect_review(args.output_directory,args.fixture_id),sort_keys=True)); return
    service = CurrentRosterReview(args.output_directory)
    receipt = service._get(PREFIX+'summary?event='+args.fixture_id, time.monotonic()+10)
    document = json.loads(receipt['body']); header = document['header']; comp = header['competitions'][0]
    teams = {c['homeAway']: dict(provider_id=c['team']['id'], official_name=c['team']['displayName'])
             for c in comp['competitors']}
    year = header['season']['year']
    context = dict(league='NBA', season=f'{year-1}/{year}', fixture_id='ESPN:'+args.fixture_id,
        provider_fixture_ids=[args.fixture_id], fixture_start_utc=utc(comp['date']),
        prediction_generated_at_utc=None, model_digest=None, original_snapshot_sha256=None,
        source_probe=True, **teams)
    review = service.review(context)
    print(json.dumps(dict(status=review['status'], record_class=review['record_class'],
        records=len(review['records']), sources=len(review['sources']),
        official_extraction_status=review.get('official_extraction_status'),
        forecast_changed=False, actual_telegram_delivery_verified=False, sha256=digest(review))))


if __name__ == '__main__':
    main()
