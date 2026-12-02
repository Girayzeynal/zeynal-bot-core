"""Bounded live shadow collection on existing native adapters.
No predictions, ledger writes, paid-provider calls or historical backfill.
Raw receipts are archived separately; status reflects observed evidence only.
"""
import asyncio
from collections import Counter
from copy import deepcopy
import json
import threading
from datetime import datetime,timedelta
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from core.team_identity import digest
from hybrid_engine.boxes import publish_json,normalize_box
from hybrid_engine.source_policy import ControlledTransport
from historical_research import historical_rows
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog
from verified_history import nba_history,checked_fetch

IST=ZoneInfo('Europe/Istanbul')
PER_CYCLE=16
INTERVAL=300
HISTORY_REFRESH=3600
DISK_CAP=256*1024*1024
MAX_FILES=4096
ERRORS=(ValueError,KeyError,TypeError,OSError,RuntimeError,OverflowError,AttributeError)


def publisher_key(url):
    # www and non-www are the same publishing authority. Never reset a
    # refusal by switching URL or hostname alias.
    host=(urlsplit(url).hostname or '').lower().removeprefix('www.')
    return {'app.fcbayern.com':'fcbayern.com'}.get(host,host)


def allowed(provider,url):
    p=urlsplit(url)
    if p.scheme!='https' or p.username or p.password or p.port or p.fragment:return False
    if provider=='ESPN' and p.netloc=='site.api.espn.com':
        return bool(re.fullmatch(r'/apis/site/v2/sports/basketball/nba/(?:scoreboard\?dates=\d{8}&limit=1000|teams/\d+/schedule\?season=20\d{2}&seasontype=2|summary\?event=\d+)',p.path+'?'+p.query))
    if provider=='EUROLEAGUE_LIVE' and p.netloc=='api-live.euroleague.net' and not p.query:
        return bool(re.fullmatch(r'/v2/competitions/(E/seasons/E|U/seasons/U)20\d{2}/(?:games(?:/\d+/stats)?|clubs/[A-Z0-9]{2,5}/people)',p.path))
    return False


class LiveDataAgent:
    def __init__(self,root,*,fetcher=fetch_document,clock=time.time):
        self.root=Path(root).absolute()
        if self.root.resolve()!=self.root or Path('/data') in self.root.parents or self.root==Path('/data'):
            raise ValueError('AGENT_SHADOW_PATH_REQUIRED')
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.raw=self.root/'receipts';self.raw.mkdir(mode=0o700,exist_ok=True)
        if self.raw.resolve()!=self.raw:raise ValueError('AGENT_SHADOW_SYMLINK')
        self.clock=clock;self.fetcher=fetcher
        self.transport=ControlledTransport(self._native,max_age=240,reuse_seconds=239)
        self.team_refresh={};self.calls=0;self.counts=Counter();self.bytes=0;self.files=0
        self.status={'status':'NOT_STARTED'}
        self.storage_limited=False;self.unstored=0;self.handoff_fallbacks=0
        self.last_roster={};self.roster_reviewer=None
        self.cycle_started=None
        self.euro_cache={};self.euro_tasks={};self.euro_box_attempts={};self.news_attempts={}
        self.news_next={};self.news_host_next={};self.news_backoff_loaded=False
        self.admitted={};self.admission_lock=threading.Lock();self.handoff_hits=0
        self.last_euro=0;self.last_nba=0
        self.euro_history_index={};self.nba_history_index={};self.history_index_ready=False;self.euro_handoff_hits=0

    def _progress(self,provider=None,stage=None):
        # Publish a fresh, immutable status summary before blocking I/O.
        # Telegram may read it while the worker is still inside a request.
        if self.status.get('status')!='LIVE_SHADOW_RUNNING':return
        self.status=dict(self.status,native_requests=self.calls,source_status=dict(self.counts),
            stored_bytes=self.bytes,stored_files=self.files,progress_at_utc=int(self.clock()),
            current_provider=provider or self.status.get('current_provider'),
            current_stage=stage or self.status.get('current_stage'))

    def _roster_get(self,url,*,deadline):
        from hybrid_engine.current_roster import native_get
        if self.calls>=PER_CYCLE:
            return dict(status='AGENT_CYCLE_BUDGET')
        self.calls+=1
        self._progress('NBA_ROSTER','REQUEST_IN_PROGRESS')
        result=native_get(url,deadline=deadline)
        self.counts['ROSTER_'+str(result.get('status','UNKNOWN'))]+=1
        self._progress('NBA_ROSTER','RESPONSE_OBSERVED')
        return result

    def _native(self,provider,url):
        if self.calls>=PER_CYCLE:return dict(provider=provider,source_url=url,status='AGENT_CYCLE_BUDGET')
        self.calls+=1
        self._progress(provider,'REQUEST_IN_PROGRESS')
        return self.fetcher(provider,url)

    def _disk(self):
        size=0;count=0
        for p in self.root.rglob('*'):
            if p.is_symlink():raise ValueError('AGENT_STORAGE_SYMLINK')
            if p.is_file():
                count+=1;size+=p.stat().st_size
                if size>=DISK_CAP or count>=MAX_FILES:break
        self.bytes=size;self.files=count
        self.storage_limited=size>=DISK_CAP or count>=MAX_FILES

    def _save(self,folder,kind,value):
        import json
        # Deduplicate large native documents while retaining each receipt's
        # original clocks and envelope hash. Reconstruction requires the body pin.
        if kind=='source' and 'document' in value:
            body=value['document'];pin=digest(body)
            if self._save(folder,'document',body) is None:return None
            value=dict(format='AGENT_SOURCE_ENVELOPE_V1',original_sha256=digest(value),
                document_sha256=pin,receipt={k:v for k,v in value.items() if k!='document'})
        elif kind=='catalog' and 'raw' in value.get('payload',{}):
            body=value['payload']['raw'];pin=digest(body)
            if self._save(folder,'document',body) is None:return None
            value=dict(format='AGENT_CATALOG_ENVELOPE_V1',original_sha256=digest(value),
                raw_sha256=pin,catalog_sha256=value['sha256'],
                payload={k:v for k,v in value['payload'].items() if k!='raw'})
        path=folder/(kind+'-'+digest(value)+'.json')
        body=(json.dumps(value,sort_keys=True,allow_nan=False)+'\n').encode()
        size=len(body)
        if path.exists():
            if path.is_symlink() or path.read_bytes()!=body:raise ValueError('BOX_ARCHIVE_CONTENT_CONFLICT')
            return path
        if self.bytes+size>DISK_CAP or self.files>=MAX_FILES:
            self.storage_limited=True;self.unstored+=1
            return None
        publish_json(path,value);self.bytes+=size;self.files+=1
        return path

    def fetch(self,provider,url):
        if not allowed(provider,url):raise ValueError('AGENT_SOURCE_NOT_ALLOWLISTED')
        r=self.transport(provider,url)
        code=r.get('status','UNKNOWN')
        self.counts[code]+=1
        if code=='DOCUMENT_RECEIVED':
            # ControlledTransport validates provider, URL, content digest and
            # unchanged source clocks; persist the exact observed JSON envelope.
            path=self._save(self.raw,'source',r)
            if path is None:
                self.counts['RECEIPT_NOT_PERSISTED_STORAGE_LIMIT']+=1
            else:
                if (provider=='EUROLEAGUE_LIVE' and url.endswith(('/stats','/people'))) or (provider=='ESPN' and '/summary?event=' in url):
                    self._remember_euro(url,r['ingested_at_utc'],path)
                with self.admission_lock:
                    self.admitted[(provider,url)]=(r['document_sha256'],r['observed_at_utc'],r['ingested_at_utc'])
                    while len(self.admitted)>64:self.admitted.pop(next(iter(self.admitted)))
        self._progress(provider,'RESPONSE_OBSERVED')
        return r

    def forecast_transport(self,provider,url):
        """Share only already admitted fresh history receipts. No final-fixture
        cache substitution, new analysis, paid calls or timestamp rewriting.
        Normal transport is the fallback when the agent has no eligible data.
        """
        if provider=='ESPN' and allowed(provider,url) and ('/summary?event=' in url or '/schedule?' in url):
            key=(provider,url);now=int(time.time())
            with self.transport.lock:
                cached=self.transport._cached(key,now)
            with self.admission_lock:
                if (cached and now-cached['observed_at_utc']<=90 and
                    self.admitted.get(key)==(cached['document_sha256'],cached['observed_at_utc'],cached['ingested_at_utc'])
                    and not cached.get('transport_fallback')):
                    self.handoff_hits+=1
                    return cached
                self.handoff_fallbacks+=1
        return self.fetcher(provider,url)

    def result_transport(self,provider,url):
        now=int(time.time())
        if allowed(provider,url):
            with self.transport.lock:cached=self.transport._cached((provider,url),now)
            if cached and not cached.get('transport_fallback'):return cached
        return self.fetcher(provider,url)

    def _remember_euro(self,url,stamp,path):
        with self.admission_lock:
            index=self.nba_history_index if '/summary?event=' in url else self.euro_history_index
            old=index.get(url)
            if old is None or (stamp,path.name)>(old[0],old[1].name):
                index[url]=(stamp,path)

    def _index_archive(self):
        # No live fetch or arbitrary file path supplied by an external source.
        # Only compact, immutable agent envelopes are indexed; validate body
        # and envelope hashes again on every handoff.
        if self.history_index_ready:return
        for index,path in enumerate(self.raw.glob('source-*.json')):
            if index>=MAX_FILES:break
            try:
                if path.is_symlink() or path.stat().st_size>32768:continue
                envelope=json.loads(path.read_text())
                if path.name!='source-'+digest(envelope)+'.json':continue
                r=envelope['receipt'];url=r['source_url'];stamp=r['ingested_at_utc']
                if (envelope['format']=='AGENT_SOURCE_ENVELOPE_V1' and allowed(r['provider'],url) and type(stamp) is int
                    and ((r['provider']=='EUROLEAGUE_LIVE' and url.endswith(('/stats','/people'))) or
                         (r['provider']=='ESPN' and '/summary?event=' in url))):
                    self._remember_euro(url,stamp,path)
            except ERRORS:continue
        self.history_index_ready=True

    def _historical_receipt(self,path,expected_url,cutoff,*,registration=False,provider='EUROLEAGUE_LIVE'):
        if path.parent!=self.raw or path.is_symlink() or path.stat().st_size>32768:
            raise ValueError('AGENT_HISTORY_ENVELOPE_PATH')
        envelope=json.loads(path.read_text())
        if (envelope.get('format')!='AGENT_SOURCE_ENVELOPE_V1'
            or path.name!='source-'+digest(envelope)+'.json'):
            raise ValueError('AGENT_HISTORY_ENVELOPE_PIN')
        pin=envelope['document_sha256']
        if not isinstance(pin,str) or not re.fullmatch(r'[0-9a-f]{64}',pin):
            raise ValueError('AGENT_HISTORY_DOCUMENT_PIN')
        document=self.raw/('document-'+pin+'.json')
        if document.is_symlink() or document.stat().st_size>8*1024*1024:
            raise ValueError('AGENT_HISTORY_DOCUMENT_PATH')
        raw=json.loads(document.read_text())
        r=dict(envelope['receipt'],document=raw)
        if (digest(raw)!=pin or r.get('document_sha256')!=pin or digest(r)!=envelope['original_sha256']
            or r.get('provider')!=provider or r.get('source_url')!=expected_url
            or not allowed(provider,expected_url)
            or not (('/summary?event=' in expected_url) if provider=='ESPN' and not registration else
                    expected_url.endswith('/people' if registration else '/stats'))
            or r.get('status')!='DOCUMENT_RECEIVED' or r.get('http_status')!=200
            or r.get('transport_fallback')
            or any(type(r.get(k)) is not int for k in ('observed_at_utc','ingested_at_utc'))
            or not 0<r['observed_at_utc']<=r['ingested_at_utc']<=cutoff
            or cutoff-r['observed_at_utc']>(3600 if registration else 7*86400)):
            raise ValueError('AGENT_HISTORY_RECEIPT_REFUSED')
        return r

    def archived_nba_summary(self,url,cutoff):
        if not allowed('ESPN',url) or '/summary?event=' not in url:return None
        with self.admission_lock:entry=self.nba_history_index.get(url)
        if entry is None:return None
        try:return self._historical_receipt(entry[1],url,cutoff,provider='ESPN')
        except ERRORS:return None

    def archived_euro_boxes(self,catalog,target,cutoff):
        """Historical completed-game evidence, NOT current availability.
        Strict target/league/season, acquisition time, official box and score
        binding. No network or rewrites. At most 20 recent team games.
        """
        from hybrid_engine.boxes import url_for
        from season_archive_inventory import validate_catalog
        validate_catalog(catalog,trusted_sha256=catalog['sha256'])
        if target['league'] not in ('EuroLeague','EuroCup'):
            return []
        rows=[v[-1] for v in historical_rows([(catalog,catalog['sha256'])])]
        rows=[r for r in rows if r['league']==target['league'] and r['season']==target['season']
              and r['fixture_id']!=target['fixture_id'] and r['fixture_start_utc']<cutoff
              and r['ingested_at_utc']<=cutoff and r['periods'] is not None]
        selected={}
        for side in ('home','away'):
            team=target[side+'_team_id']
            for row in sorted((r for r in rows if team in (r['home_team_id'],r['away_team_id'])),
                              key=lambda r:r['fixture_start_utc'],reverse=True)[:10]:
                if all(len(row['periods'][k])==4 for k in ('home','away')):
                    selected[row['fixture_id']]=row
        with self.admission_lock:index=dict(self.euro_history_index)
        receipts=[]
        for row in selected.values():
            try:
                url=url_for(row)
                if url not in index:continue
                r=self._historical_receipt(index[url][1],url,cutoff)
                if not row['fixture_start_utc']<r['observed_at_utc']:continue
                box=normalize_box(row,r)
                if box['regulation_eligible']:receipts.append(r)
            except ERRORS:continue
        with self.admission_lock:self.euro_handoff_hits+=len(receipts)
        return receipts

    def archived_euro_registration(self,target,cutoff):
        """Read a recent season directory, never imply match availability."""
        from hybrid_engine.europe_native_roster_source import endpoint,parse_native
        league=target['league'].upper();season=target['season']
        with self.admission_lock:index=dict(self.euro_history_index)
        teams={}
        for side in ('home','away'):
            club=target[side+'_team_id'];url=endpoint(league,season,club)
            if url not in index:return None
            r=self._historical_receipt(index[url][1],url,cutoff,registration=True)
            body=json.dumps(r['document'],sort_keys=True,allow_nan=False).encode()
            parsed=parse_native(dict(status='RECEIVED',body=body,observed_at_utc=r['observed_at_utc']),
                                league,season,club,now=r['observed_at_utc'])
            if parsed['status']!='OFFICIAL_SEASON_REGISTRATION_OBSERVED' or parsed['mapped_player_ids']!=parsed['named_players']:
                return None
            teams[side]=dict(team_id=club,players=sorted(p['player_id'] for p in parsed['registered_players']),
                player_names={p['player_id']:p['name'] for p in parsed['registered_players']},
                observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'],
                document_sha256=r['document_sha256'],receipt_sha256=digest(r),source_url=url)
        return dict(league=target['league'],season=season,fixture_id=target['fixture_id'],
                    teams=teams,scope='SEASON_REGISTRATION_NOT_MATCH_AVAILABILITY')

    def _participation_receipts(self,ctx,cutoff):
        from hybrid_engine.europe_injury_public_sources import participation_sources,PARTICIPATION_MAX_AGE
        urls={x['url'] for x in participation_sources(ctx)}
        observations=[];total_bytes=0
        for i,path in enumerate(self.raw.glob('news-candidate-*.json')):
            if i>=MAX_FILES:raise ValueError('PARTICIPATION_ARCHIVE_SCAN_LIMIT')
            try:
                if path.is_symlink() or path.stat().st_size>2*1024*1024:raise ValueError('RECEIPT_PATH_OR_SIZE')
                obs=json.loads(path.read_text())
                if not isinstance(obs,dict) or path.name!='news-candidate-'+digest(obs)+'.json':raise ValueError('RECEIPT_SHA')
                if obs.get('url') not in urls:continue
                stamp=obs.get('observed_at_utc');ingested=obs.get('ingested_at_utc')
                if type(stamp) is not int or type(ingested) is not int or not 0<stamp<=ingested:
                    raise ValueError('RECEIPT_CLOCK')
                if ingested<=cutoff and cutoff-stamp<=PARTICIPATION_MAX_AGE:
                    observations.append(obs);total_bytes+=path.stat().st_size
            except ERRORS as exc:
                # A missing/corrupt newer conflict must not silently expose
                # an older OUT as the only apparent evidence.
                raise ValueError('PARTICIPATION_ARCHIVE_INTEGRITY_REFUSED') from exc
            # Never select a partial source set for primary admission.
            if total_bytes>32*1024*1024:raise ValueError('PARTICIPATION_WITNESS_BUDGET')
        return sorted(observations,key=digest)

    def archived_euro_participation(self,ctx,registration,cutoff):
        from hybrid_engine.europe_injury_public_sources import bind_participation
        observations=self._participation_receipts(ctx,cutoff)
        packet=bind_participation(ctx,registration,observations,cutoff)
        # The analysis service replays the exact raw receipts, then strips
        # raw bytes from the forecast snapshot. Archive files remain pinned.
        return dict(packet,raw_receipts=observations)

    def _restore_news_backoff(self):
        """Recover persisted rate-limit/refusal deadlines after a process restart."""
        if self.news_backoff_loaded:return
        for i,path in enumerate(self.raw.glob('news-candidate-*.json')):
            if i>=MAX_FILES:raise ValueError('PARTICIPATION_BACKOFF_SCAN_LIMIT')
            try:
                if path.is_symlink() or path.stat().st_size>2*1024*1024:raise ValueError('RECEIPT_PATH_OR_SIZE')
                x=json.loads(path.read_text())
                if not isinstance(x,dict) or path.name!='news-candidate-'+digest(x)+'.json':raise ValueError('RECEIPT_SHA')
                url=x['url'];host=publisher_key(url)
                for mapping,key,field in ((self.news_next,url,'next_attempt_utc'),
                        (self.news_host_next,host,'host_retry_after_utc'),(self.news_attempts,url,'observed_at_utc')):
                    stamp=x.get(field)
                    if type(stamp) is int and stamp>0:mapping[key]=max(mapping.get(key,0),stamp)
            except ERRORS as exc:raise ValueError('PARTICIPATION_BACKOFF_ARCHIVE_REFUSED') from exc
        self.news_backoff_loaded=True

    def euro_participation_schedule(self,ctx,*,call_limit=PER_CYCLE,required_first=()):
        """Read-only scheduling diagnostics, not evidence of source access.
        All official sources precede editorial sources. Oldest attempts
        win inside each tier, including after a restart.
        """
        from hybrid_engine.europe_injury_public_sources import participation_sources,participation_priority
        self._restore_news_backoff()
        now=int(self.clock());limit=min(PER_CYCLE,call_limit)
        required=frozenset(required_first)
        def tier(spec):
            if spec['kind'] in ('OFFICIAL_LEAGUE','OFFICIAL_CLUB_INDEX'):return 0
            if spec['name'] in required:return 1
            return 2
        specs=sorted(participation_sources(ctx),key=lambda spec:(
            tier(spec),self.news_attempts.get(spec['url'],0),participation_priority(spec),spec['name']))
        rows=[]
        for spec in specs:
            url=spec['url'];host=publisher_key(url)
            host_next=self.news_host_next.get(host,0)
            source_next=self.news_next.get(url,0)
            if now>=ctx['fixture_start_utc']:status='POST_TIPOFF_NO_NEW_NEWS'
            elif now<host_next:status='PUBLISHER_COOLDOWN_NO_REQUEST'
            elif now<source_next:status='SOURCE_COOLDOWN_NO_REQUEST'
            elif self.storage_limited or self.bytes+2*1024*1024>DISK_CAP or self.files>=MAX_FILES:
                status='PARTICIPATION_STORAGE_LIMIT_NO_REQUEST'
            elif self.calls+2>limit:status='AGENT_CYCLE_BUDGET'
            else:status='ELIGIBLE_NOT_ATTEMPTED'
            rows.append(dict(spec,source=spec['name'],status=status,priority_tier=tier(spec),
                next_attempt_utc=max(host_next,source_next),host_retry_after_utc=host_next,
                source_retry_after_utc=source_next,remaining_cycle_requests=max(0,limit-self.calls),
                actual_http_attempted=False))
        return rows

    def collect_euro_participation(self,ctx,*,prefer_official=False,call_limit=PER_CYCLE,required_first=()):
        """One actual public-source attempt within the existing cycle budget.
        The opt-in live acceptance test uses this same path.
        """
        from hybrid_engine.europe_injury_public_sources import participation_sources,participation_priority,probe,request
        now=int(self.clock())
        if now>=ctx['fixture_start_utc']:return dict(status='POST_TIPOFF_NO_NEW_NEWS')
        self._restore_news_backoff()
        if self.storage_limited or self.bytes+2*1024*1024>DISK_CAP or self.files>=MAX_FILES:
            return dict(status='PARTICIPATION_STORAGE_LIMIT_NO_REQUEST')
        limit=min(PER_CYCLE,call_limit)
        plan=self.euro_participation_schedule(ctx,call_limit=limit,required_first=required_first)
        specs=[x for x in plan if x['status']=='ELIGIBLE_NOT_ATTEMPTED']
        if not specs:
            return dict(status='AGENT_CYCLE_BUDGET' if self.calls+2>limit else 'NO_ELIGIBLE_SOURCE_COOLDOWN',
                deferred_sources=plan)
        spec=specs[0]
        # Reserve at least two requests (robots + index) for the remaining
        # eligible official sources, plus an optional wider read when room
        # permits. Do not spend that reserve on nested editorial articles.
        later_official=sum(x['priority_tier']==0 for x in specs[1:])
        remaining=limit-self.calls
        reserve=min(3*later_official,max(0,remaining-2))
        attempt_limit=min(limit,self.calls+min(5,remaining-reserve))
        before_calls=self.calls
        seen_articles=set()
        for obs in self._participation_receipts(ctx,now):
            if obs.get('url')==spec['url'] and obs.get('article_fixture_id')==ctx.get('fixture_id'):
                for article in obs.get('participation_articles') or []:
                    if (isinstance(article,dict) and isinstance(article.get('url'),str)
                        and article.get('status')=='SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY'
                        and article.get('http_status')==200 and article.get('participation_body_b64')):
                        seen_articles.add(article['url'])
        self.news_attempts[spec['url']]=now
        self.news_next[spec['url']]=now+300
        failures=[]
        def budgeted(url,**kw):
            if self.calls>=attempt_limit:return dict(status='AGENT_CYCLE_BUDGET')
            if publisher_key(url)!=publisher_key(spec['url']) or failures:return dict(status='PUBLISHER_BLOCKED_NO_REQUEST')
            if int(self.clock())>=ctx['fixture_start_utc']:return dict(status='POST_TIPOFF_NO_NEW_NEWS')
            if int(self.clock())<self.news_host_next.get(publisher_key(url),0):return dict(status='PUBLISHER_COOLDOWN_NO_REQUEST')
            self.calls+=1
            self._progress('EUROPE_PUBLIC_NEWS','REQUEST_IN_PROGRESS')
            answer=request(url,**kw)
            answer=dict(answer,observed_at_utc=int(self.clock()))
            if (answer.get('http_status') in (401,403,429) or
                answer.get('status') in ('SOURCE_TIMEOUT','SOURCE_DEADLINE','SOURCE_UNREACHABLE')):
                failures.append(answer)
            return answer
        try:
            news=probe(spec,requester=budgeted,now=now,read_article=False,capture_participation=True,
                       participation_context=ctx,seen_articles=seen_articles,
                       remaining_requests=lambda:max(0,attempt_limit-self.calls))
        except ERRORS as exc:
            news=dict(source=spec['name'],url=spec['url'],kind=spec['kind'],status='SOURCE_ADAPTER_ERROR',error=type(exc).__name__,observed_at_utc=int(self.clock()))
        finished=int(self.clock())
        stamp=news.get('observed_at_utc')
        # Preserve actual index and article response clocks. Failure receipts
        # may use completion time; never refresh a successful document clock.
        if type(stamp) is not int or not 0<stamp<=finished:
            news=dict(source=spec['name'],url=spec['url'],kind=spec['kind'],status='SOURCE_OBSERVATION_CLOCK_REFUSED',observed_at_utc=finished)
        news['ingested_at_utc']=finished;host=publisher_key(spec['url'])
        news['actual_request_count']=self.calls-before_calls
        news['official_reserve_requests']=reserve
        # 900s success overlaps the unchanged 1800s evidence age.
        # 300s transient retry; never retry a denied host by switching its URL.
        delay=900 if news.get('status')=='SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY' else 300
        if news.get('article_fetch_status')=='ARTICLE_DEFERRED_CYCLE_BUDGET':delay=300
        if news.get('status') in ('SOURCE_ROBOTS_DISALLOW','SOURCE_ROBOTS_INVALID'):
            delay=21600
            self.news_host_next[host]=max(self.news_host_next.get(host,0),finished+delay)
        for failure in failures:
            code=failure.get('http_status')
            hold=1800 if code==429 else 21600 if code in (401,403) else 300
            retry=failure.get('retry_after')
            try:
                if isinstance(retry,str) and retry.strip().isdigit():hold=max(hold,int(retry.strip()))
                elif retry:
                    from email.utils import parsedate_to_datetime
                    dt=parsedate_to_datetime(retry)
                    if dt.tzinfo is not None:hold=max(hold,int(dt.timestamp())-finished)
            except (TypeError,ValueError,OverflowError):pass
            self.news_host_next[host]=max(self.news_host_next.get(host,0),finished+hold)
        self.news_next[spec['url']]=max(finished+delay,self.news_host_next.get(host,0))
        news['next_attempt_utc']=self.news_next[spec['url']]
        news['host_retry_after_utc']=self.news_host_next.get(host,0)
        path=self._save(self.raw,'news-candidate',news)
        if path is None:
            self.storage_limited=True
        return dict(source=spec['name'],status=news['status'] if path else 'SOURCE_RECEIPT_NOT_PERSISTED',
            http_status=news.get('http_status'),candidates=news.get('candidate_count',0),
            stored=path is not None,player_status_verified=False,next_attempt_utc=news['next_attempt_utc'],
            actual_request_count=news['actual_request_count'],official_reserve_requests=reserve,
            article_fetch_status=news.get('article_fetch_status'),
            host_retry_after_utc=news['host_retry_after_utc'])

    def _euro_task(self,g,rows,year,now):
        from hybrid_engine.europe_native_roster_source import endpoint,parse_native
        from hybrid_engine.boxes import url_for
        league=g['league'].upper();season=f'{year}/{year+1}'
        report=dict(league=league,fixture_id=g['canonical_id'],registration={},boxes=0,box_rejected=0,
                    injury_status_verified=False,lineup_verified=False,model_input=False)
        for side in ('home','away'):
            club=g[side+'_team_id']
            try:
                url=endpoint(league,season,club)
                r=checked_fetch(self.fetch,'EUROLEAGUE_LIVE',url)
                # Parse the exact JSON document from the pinned native envelope.
                native=dict(status='RECEIVED',body=json.dumps(r['document'],sort_keys=True,allow_nan=False).encode(),
                            observed_at_utc=r['observed_at_utc'])
                parsed=parse_native(native,league,season,club,now=int(time.time()))
                parsed['canonical_document_sha256']=r['document_sha256']
                parsed['body_encoding']='CANONICAL_JSON_REENCODE_NOT_NATIVE_BYTES'
                self._save(self.raw,'registration',dict(league=league,season=season,club=club,report=parsed))
                report['registration'][side]=dict(status=parsed['status'],named=parsed.get('named_players',0),mapped=parsed.get('mapped_player_ids',0))
            except ERRORS as exc:report['registration'][side]=dict(status='UNAVAILABLE',error=type(exc).__name__)
        # At most three previously unobserved/retry-eligible recent finished
        # matches per task. Both clubs are represented where evidence permits.
        candidates=[]
        for side in ('home','away'):
            club=g[side+'_team_id']
            recent=sorted((r for r in rows if club in (r['home_team_id'],r['away_team_id'])
                           and r['fixture_start_utc']<now and r.get('periods') is not None
                           and all(len(r['periods'][s])==4 for s in ('home','away'))),
                          key=lambda r:r['fixture_start_utc'],reverse=True)[:10]
            candidates.append(recent)
        merged={}
        for pair in zip(candidates[0]+[None]*10,candidates[1]+[None]*10):
            for row in pair:
                if row is not None:merged.setdefault(row['fixture_id'],row)
        pending=[]
        with self.admission_lock:index=dict(self.euro_history_index)
        for row in merged.values():
            try:
                url=url_for(row)
                if url in index:
                    old=self._historical_receipt(index[url][1],url,now)
                    if row['fixture_start_utc']<old['observed_at_utc'] and normalize_box(row,old)['regulation_eligible']:continue
            except ERRORS:pass
            if now-self.euro_box_attempts.get(row['fixture_id'],0)>=3600:pending.append(row)
        # Near-tip public evidence gets a bounded share of the SAME 16-call
        # cycle, leaving room for up to three historical box requests.
        ctx=dict(league=league,season=season,fixture_id=g['canonical_id'],fixture_start_utc=g['start_ts_utc'],
            home_team_id=g['home_team_id'],away_team_id=g['away_team_id'],native_round=g.get('native_round'),
            home=dict(official_name=g['names']['home']),away=dict(official_name=g['names']['away']))
        reports=[]
        try:
            limit=PER_CYCLE-min(3,len(pending))
            near=0<g['start_ts_utc']-now<=5400
            for _ in range(3 if near else 1):
                if self.calls+2>limit:break
                observed=self.collect_euro_participation(ctx,prefer_official=near,call_limit=limit)
                reports.append(observed)
                if not observed.get('source'):break
            report['news']=reports or [dict(status='AGENT_CYCLE_BUDGET')]
            report['news_schedule']=self.euro_participation_schedule(ctx,call_limit=limit)
        except ERRORS as exc:report['news']=reports+[dict(status='UNAVAILABLE',error=type(exc).__name__)]
        for row in pending[:3]:
            self.euro_box_attempts[row['fixture_id']]=now
            try:
                receipt=checked_fetch(self.fetch,'EUROLEAGUE_LIVE',url_for(row))
                box=normalize_box(row,receipt)
                if not box['regulation_eligible'] or self._save(self.raw,'box',box) is None:
                    report['box_rejected']+=1
                else:report['boxes']+=1
            except ERRORS:report['box_rejected']+=1
        return report

    def _catalog(self,provider,url,year,competition=None):
        r=checked_fetch(self.fetch,provider,url)
        cat=archive_catalog(r['document'],provider=provider,season_start_year=year,
            observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'],
            competition_code=competition,regular_season_filter=True)
        self._save(self.raw,'catalog',cat)
        return cat

    def step(self):
        self.calls=0;self.counts=Counter();self.unstored=0
        now=int(self.clock());local=datetime.fromtimestamp(now,IST)
        self.cycle_started=now
        self.status=dict(status='LIVE_SHADOW_RUNNING',observed_at_utc=now,progress_at_utc=now,
            native_requests=0,source_status={},stored_bytes=self.bytes,stored_files=self.files,
            current_stage='STORAGE_AND_ARCHIVE_CHECK',paid_requests=0)
        year=local.year if local.month>=7 else local.year-1
        result=dict(status='LIVE_SHADOW_PARTIAL',observed_at_utc=now,leagues={},history=None,
            roster=None,paid_requests=0,production_changed=False)
        try:
            self._disk();self._index_archive()
        except ERRORS as exc:
            self.status=dict(result,status='STORAGE_OR_PATH_BLOCKED',error=type(exc).__name__);return
        targets={};teams={};euro_targets=[];euro_rows={};espn_quote_count=0;espn_quote_stored=0
        # Three partitions cover today/tomorrow TSİ while retaining yesterday's US slate.
        for day in (local.date()-timedelta(days=1),local.date(),local.date()+timedelta(days=1)):
            url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+day.strftime('%Y%m%d')+'&limit=1000'
            try:
                cat=self._catalog('ESPN',url,year)
                raw=cat['payload']['raw']
                # Parse supported ESPN quotes from the already fetched document.
                # No extra odds-provider calls; quotes are observations only.
                try:
                    from hybrid_engine.observed_markets import observe_espn
                    with self.transport.lock:
                        receipt=self.transport._cached(('ESPN',url),int(time.time()))
                    if receipt:
                        quotes=observe_espn(receipt,now_utc=int(time.time()))['quotes']
                        espn_quote_count+=len(quotes)
                        if quotes and self._save(self.raw,'market-observation',dict(format='AGENT_MARKET_BATCH_V1',source_document_sha256=receipt['document_sha256'],quotes=quotes)) is not None:
                            espn_quote_stored+=len(quotes)
                except ERRORS:pass
                events={e['id']:e for e in raw['events']}
                for g in cat['payload']['fixtures']:
                    if g['completed'] or not now+300<g['start_ts_utc']<=now+36*3600:continue
                    e=events[g['provider_fixture_ids'][0]]
                    if e['competitions'][0]['status']['type']['name']!='STATUS_SCHEDULED':continue
                    names={x['homeAway']:x['team']['displayName'] for x in e['competitions'][0]['competitors']}
                    target=dict(g,names=names)
                    old=targets.get(g['canonical_id'])
                    if old is not None and old!=target:raise ValueError('AGENT_FIXTURE_CONFLICT')
                    targets[g['canonical_id']]=target
                result['leagues'].setdefault('NBA',[]).append('CATALOG_OBSERVED')
            except ERRORS as exc:
                result['leagues'].setdefault('NBA',[]).append('UNAVAILABLE_'+type(exc).__name__)
        result['nba_upcoming_observed']=len(targets)
        for league,code in (('EUROLEAGUE','E'),('EUROCUP','U')):
            url=f'https://api-live.euroleague.net/v2/competitions/{code}/seasons/{code}{year}/games'
            try:
                cached=self.euro_cache.get((code,year))
                if cached and 0<=now-cached[0]<1800:
                    stamp,fixtures,upcoming_rows,history_rows=cached
                    state='CATALOG_CACHED_NOT_FRESH'
                else:
                    c=self._catalog('EUROLEAGUE_LIVE',url,year,code)
                    fixtures=[(g['completed'],g['start_ts_utc']) for g in c['payload']['fixtures']]
                    stamp=c['payload']['observed_at_utc']
                    self.euro_cache={(k,v):x for (k,v),x in self.euro_cache.items() if v==year}
                    native={x['identifier']:x for x in c['payload']['raw']['data']}
                    upcoming_rows=[]
                    for g in c['payload']['fixtures']:
                        if g['completed'] or not now+300<g['start_ts_utc']<=now+36*3600:continue
                        x=native[g['provider_fixture_ids'][0]]
                        names={side:x[k]['club'].get('name',g[side+'_team_id']) for side,k in (('home','local'),('away','road'))}
                        upcoming_rows.append(dict(g,names=names,native_round=x.get('round')))
                    history_rows=[v[-1] for v in historical_rows([(c,c['sha256'])])]
                    self.euro_cache[(code,year)]=(stamp,fixtures,upcoming_rows,history_rows)
                    state='CATALOG_OBSERVED'
                upcoming=sum(not completed and now+300<start<=now+36*3600 for completed,start in fixtures)
                result['leagues'][league]=[state,f'UPCOMING_{upcoming}',f'SOURCE_AGE_{now-stamp}s']
                # Cached schedules may inform collection only, never final prematch eligibility.
                euro_targets.extend(g for g in upcoming_rows if now+900<g['start_ts_utc']<=now+36*3600)
                euro_rows[code]=history_rows
            except ERRORS as exc:result['leagues'][league]=['UNAVAILABLE_'+type(exc).__name__]
        for g in sorted(targets.values(),key=lambda g:(g['start_ts_utc'],g['canonical_id'])):
            for side in ('home','away'):teams.setdefault(g[side+'_team_id'],g['start_ts_utc'])
        eligible=[t for t in teams if now-self.team_refresh.get(t,0)>=HISTORY_REFRESH]
        self.last_roster={k:v for k,v in self.last_roster.items() if now-v<7200}
        roster_targets=[g for g in targets.values()
            if 900<g['start_ts_utc']-now<=5400
            and now-self.last_roster.get(g['canonical_id'],0)>=900]
        eu_eligible=[g for g in euro_targets if now-self.euro_tasks.get(g['canonical_id'],0)>=900]
        # Alternate eligible league tasks; prioritize near-tip NBA injuries.
        if eu_eligible and (not roster_targets or now-self.last_euro>=900) and (not eligible or self.last_euro<=self.last_nba):
            g=min(eu_eligible,key=lambda x:(x['start_ts_utc']-now>5400,self.euro_tasks.get(x['canonical_id'],0),x['start_ts_utc'],x['canonical_id']))
            self.euro_tasks[g['canonical_id']]=now;self.last_euro=now
            try:result['europe']=self._euro_task(g,euro_rows['U' if g['league']=='EuroCup' else 'E'],year,now)
            except ERRORS as exc:result['europe']=dict(status='PARTIAL_OR_UNAVAILABLE',error=type(exc).__name__)
        elif roster_targets and self.bytes<DISK_CAP-100*1024*1024 and self.files<MAX_FILES-32:
            self.last_nba=now
            # Prioritize near-tip availability instead of an extra history task.
            g=min(roster_targets,key=lambda x:(self.last_roster.get(x['canonical_id'],0),x['start_ts_utc'],x['canonical_id']))
            self.last_roster[g['canonical_id']]=now
            try:
                from hybrid_engine.current_roster import CurrentRosterReview
                if self.roster_reviewer is None:
                    self.roster_reviewer=CurrentRosterReview(self.root/'roster',getter=self._roster_get,
                        bounded_public_pdf_fallback=False)
                ctx=dict(league='NBA',season=f'{year}/{year+1}',fixture_id=g['canonical_id'],
                    provider_fixture_ids=g['provider_fixture_ids'],fixture_start_utc=g['start_ts_utc'],
                    prediction_generated_at_utc=None,source_probe=True,
                    home=dict(provider_id=g['home_team_id'],official_name=g['names']['home']),
                    away=dict(provider_id=g['away_team_id'],official_name=g['names']['away']))
                ctx['original_snapshot_sha256']=digest(ctx)
                review=self.roster_reviewer.review(ctx)
                result['roster']=dict(fixture_id=g['canonical_id'],status=review.get('status'),
                    official_code=review.get('official_code'),official_rows=review.get('official_fixture_rows',0),
                    observed_rows=len(review.get('records',[])),lineup_verified=False)
                self._disk()
            except ERRORS as exc:
                result['roster']=dict(status='PARTIAL_OR_UNAVAILABLE',error=type(exc).__name__)
        elif eligible:
            team=min(eligible,key=lambda t:(self.team_refresh.get(t,0),teams[t],t))
            # One team per cycle; schedule plus ten summaries fit within the budget.
            self.team_refresh[team]=now;self.last_nba=now
            receipts={};catalogs=[]
            def get(provider,url):
                r=self.fetch(provider,url)
                if r.get('status')=='DOCUMENT_RECEIVED' and '/summary?event=' in url:receipts[url]=r
                return r
            try:
                games,pins=nba_history(get,team,year,now,result_sink=catalogs.append)
                accepted=0;rejected=0;stored=0
                from hybrid_engine.boxes import url_for
                for c in catalogs:self._save(self.raw,'catalog',c)
                for versions in historical_rows([(c,c['sha256']) for c in catalogs]):
                    row=versions[-1]
                    try:
                        box=normalize_box(row,receipts[url_for(row)])
                        if self._save(self.raw,'box',box) is not None:stored+=1
                        accepted+=1
                    except ERRORS:rejected+=1
                result['history']=dict(team_id=team,games=len(games),boxes=accepted,box_rejected=rejected,box_artifacts_stored=stored,status='OBSERVED')
            except ERRORS as exc:
                result['history']=dict(team_id=team,status='PARTIAL_OR_UNAVAILABLE',error=type(exc).__name__)
        result['native_requests']=self.calls;result['source_status']=dict(self.counts)
        result['stored_bytes']=self.bytes;result['stored_files']=self.files
        result['storage_status']='CAP_REACHED_COLLECTION_CONTINUES' if self.storage_limited else 'WITHIN_CAP'
        result['storage_refusals']=self.unstored
        if result['roster'] is None:result['roster']='NO_ELIGIBLE_WINDOW_OR_STORAGE_RESERVE'
        result['market']=dict(status='ESPN_OBSERVATIONS_ONLY_PAID_QUERIES_DISABLED',quotes=espn_quote_count,stored_quotes=espn_quote_stored)
        with self.admission_lock:
            result['forecast_handoff_hits']=self.handoff_hits
            result['euro_handoff_hits']=self.euro_handoff_hits
            result['euro_history_indexed']=len(self.euro_history_index)
        result['completed_at_utc']=int(self.clock())
        result['status']='LIVE_SHADOW_OBSERVED' if any('CATALOG_OBSERVED' in v for v in result['leagues'].values()) else 'LIVE_SHADOW_NO_SOURCE'
        self.status=result

    def render(self):
        from telegram_delivery import tsi
        r=self.status
        lines=['','ZEYNAL | CANLI VERİ AJANI • SHADOW',
               r['status'],'NBA geçmişi: güvenli önbellek aktarımı • ek ücretli sorgu 0']
        if r.get('observed_at_utc'):lines.append('Döngü başlangıcı '+tsi(r['observed_at_utc']))
        if r.get('status')=='LIVE_SHADOW_RUNNING':
            lines.append('İlk/sonraki döngü sürüyor; sonuç bekleniyor.')
            lines.append('Son ilerleme '+tsi(r['progress_at_utc'])+' | '+str(r.get('current_provider') or 'YEREL')+' | '+str(r.get('current_stage')))
        if r.get('completed_at_utc'):lines.append('Döngü tamamlandı '+tsi(r['completed_at_utc']))
        if r.get('error'):lines.append('Hata: '+str(r['error']))
        for league,v in r.get('leagues',{}).items():lines.append(league+' | '+ ' / '.join(v))
        if 'nba_upcoming_observed' in r:lines.append(f"NBA gözlenen yaklaşan maç: {r['nba_upcoming_observed']}")
        if r.get('history'):lines.append('Takım geçmişi: '+str(r['history']))
        lines.append(f"Son döngü native sorgu: {r.get('native_requests',0)} | üst sınır {PER_CYCLE}")
        lines.extend(k+': '+str(v) for k,v in sorted(r.get('source_status',{}).items()))
        lines.append(f"Kanıt alanı: {r.get('stored_files',0)} dosya / {r.get('stored_bytes',0)} bayt")
        lines.append('Depolama: '+str(r.get('storage_status','NOT_YET_REPORTED'))+' | yeni yazım reddi '+str(r.get('storage_refusals',0)))
        lines.append('NBA sakatlık: '+str(r.get('roster','NOT_STARTED')))
        lines.append('Avrupa görev: '+str(r.get('europe','NOT_YET_REPORTED' if r['status'] in ('NOT_STARTED','LIVE_SHADOW_RUNNING') else 'NO_ELIGIBLE_TASK')))
        lines.append('Piyasa: '+str(r.get('market','NOT_STARTED')))
        with self.admission_lock:
            nba_hits,nba_fallbacks,eu_hits,eu_index=self.handoff_hits,self.handoff_fallbacks,self.euro_handoff_hits,len(self.euro_history_index)
            nba_index=len(self.nba_history_index)
        lines.append(f'Tahmin veri aktarımı (NBA canlı önbellek, toplam): {nba_hits} | mevcut kaynağa dönüş {nba_fallbacks}')
        lines.append(f'NBA geçmiş maç arşiv indeksi: {nba_index} | kullanılan arşiv adedi her tahminde ayrı gösterilir.')
        lines.append(f'Avrupa arşivlenmiş box aktarımı (toplam): {eu_hits} | indeks {eu_index}')
        lines.append('Avrupa resmî OUT kanıtı ve oyuncu etkisi analiz başına kabul edilir; canlı etki ve piyasa ödeme kuralı ayrıca doğrulanmalıdır.')
        lines.append('Gözlenen veri ≠ eksiksiz veri. Canlı skor faydası ölçülmedi.')
        return lines


async def run(app):
    agent=app.bot_data['live_data_agent']
    while True:
        try:await asyncio.to_thread(agent.step)
        except asyncio.CancelledError:raise
        except Exception as exc:agent.status=dict(agent.status,status='LIVE_SHADOW_ERROR',error=type(exc).__name__,completed_at_utc=int(agent.clock()))
        await asyncio.sleep(INTERVAL)
