"""Bounded live shadow collection on existing native adapters.
No predictions, ledger writes, paid-provider calls or historical backfill.
Raw receipts are archived separately; status reflects observed evidence only.
"""
import asyncio
from collections import Counter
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


def allowed(provider,url):
    p=urlsplit(url)
    if p.scheme!='https' or p.username or p.password or p.port or p.fragment:return False
    if provider=='ESPN' and p.netloc=='site.api.espn.com':
        return bool(re.fullmatch(r'/apis/site/v2/sports/basketball/nba/(?:scoreboard\?dates=\d{8}&limit=1000|teams/\d+/schedule\?season=20\d{2}&seasontype=2|summary\?event=\d+)',p.path+'?'+p.query))
    if provider=='EUROLEAGUE_LIVE' and p.netloc=='api-live.euroleague.net' and not p.query:
        return bool(re.fullmatch(r'/v2/competitions/(E/seasons/E|U/seasons/U)20\d{2}/games',p.path))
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
        self.last={};self.team_refresh={};self.calls=0;self.counts=Counter();self.bytes=0;self.files=0
        self.status={'status':'NOT_STARTED'}
        self.last_roster={};self.roster_reviewer=None

    def _native(self,provider,url):
        if self.calls>=PER_CYCLE:return dict(provider=provider,source_url=url,status='AGENT_CYCLE_BUDGET')
        self.calls+=1
        return self.fetcher(provider,url)

    def _disk(self):
        size=0;count=0
        for p in self.root.rglob('*'):
            if p.is_symlink():raise ValueError('AGENT_STORAGE_SYMLINK')
            if p.is_file():
                count+=1;size+=p.stat().st_size
                if size>=DISK_CAP or count>=MAX_FILES:break
        self.bytes=size;self.files=count
        if size>=DISK_CAP or count>=MAX_FILES:raise ValueError('AGENT_STORAGE_CAP_REACHED')

    def _save(self,folder,kind,value):
        import json
        path=folder/(kind+'-'+digest(value)+'.json')
        size=len((json.dumps(value,sort_keys=True,allow_nan=False)+'\n').encode())
        if path.exists():
            publish_json(path,value)
            return
        if self.bytes+size>DISK_CAP or self.files>=MAX_FILES:raise ValueError('AGENT_STORAGE_CAP_REACHED')
        publish_json(path,value);self.bytes+=size;self.files+=1

    def fetch(self,provider,url):
        if not allowed(provider,url):raise ValueError('AGENT_SOURCE_NOT_ALLOWLISTED')
        r=self.transport(provider,url)
        code=r.get('status','UNKNOWN')
        self.counts[code]+=1
        if code=='DOCUMENT_RECEIVED':
            # ControlledTransport validates provider, URL, content digest and
            # unchanged source clocks; persist the exact observed JSON envelope.
            self._save(self.raw,'source',r)
        return r

    def _catalog(self,provider,url,year,competition=None):
        r=checked_fetch(self.fetch,provider,url)
        cat=archive_catalog(r['document'],provider=provider,season_start_year=year,
            observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'],
            competition_code=competition,regular_season_filter=True)
        self._save(self.raw,'catalog',cat)
        return cat

    def step(self):
        self.calls=0;self.counts=Counter()
        now=int(self.clock());local=datetime.fromtimestamp(now,IST)
        year=local.year if local.month>=7 else local.year-1
        result=dict(status='LIVE_SHADOW_PARTIAL',observed_at_utc=now,leagues={},history=None,
            roster=None,paid_requests=0,production_changed=False)
        try:self._disk()
        except ERRORS as exc:
            self.status=dict(result,status='STORAGE_OR_PATH_BLOCKED',error=type(exc).__name__);return
        targets={};teams={}
        # Three partitions cover today/tomorrow TSİ while retaining yesterday's US slate.
        for day in (local.date()-timedelta(days=1),local.date(),local.date()+timedelta(days=1)):
            url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+day.strftime('%Y%m%d')+'&limit=1000'
            try:
                cat=self._catalog('ESPN',url,year)
                raw=cat['payload']['raw']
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
                c=self._catalog('EUROLEAGUE_LIVE',url,year,code)
                upcoming=sum(not g['completed'] and now+300<g['start_ts_utc']<=now+36*3600 for g in c['payload']['fixtures'])
                result['leagues'][league]=['CATALOG_OBSERVED',f'UPCOMING_{upcoming}']
            except ERRORS as exc:result['leagues'][league]=['UNAVAILABLE_'+type(exc).__name__]
        for g in sorted(targets.values(),key=lambda g:(g['start_ts_utc'],g['canonical_id'])):
            for side in ('home','away'):teams.setdefault(g[side+'_team_id'],g['start_ts_utc'])
        eligible=[t for t in teams if now-self.team_refresh.get(t,0)>=HISTORY_REFRESH]
        if eligible:
            team=min(eligible,key=lambda t:(self.team_refresh.get(t,0),teams[t],t))
            # One team per cycle; schedule plus ten summaries fit within the budget.
            self.team_refresh[team]=now
            receipts={};catalogs=[]
            def get(provider,url):
                r=self.fetch(provider,url)
                if r.get('status')=='DOCUMENT_RECEIVED' and '/summary?event=' in url:receipts[url]=r
                return r
            try:
                games,pins=nba_history(get,team,year,now,result_sink=catalogs.append)
                accepted=0;rejected=0
                from hybrid_engine.boxes import url_for
                for c in catalogs:self._save(self.raw,'catalog',c)
                for versions in historical_rows([(c,c['sha256']) for c in catalogs]):
                    row=versions[-1]
                    try:
                        box=normalize_box(row,receipts[url_for(row)])
                        self._save(self.raw,'box',box)
                        accepted+=1
                    except ERRORS:rejected+=1
                result['history']=dict(team_id=team,games=len(games),boxes=accepted,box_rejected=rejected,status='OBSERVED')
            except ERRORS as exc:
                result['history']=dict(team_id=team,status='PARTIAL_OR_UNAVAILABLE',error=type(exc).__name__)
        result['native_requests']=self.calls;result['source_status']=dict(self.counts)
        result['stored_bytes']=self.bytes;result['stored_files']=self.files
        result['roster']='NOT_COLLECTED_IN_THIS_STAGE'
        result['market']='PAID_QUERIES_DISABLED'
        result['completed_at_utc']=int(self.clock())
        result['status']='LIVE_SHADOW_OBSERVED' if any('CATALOG_OBSERVED' in v for v in result['leagues'].values()) else 'LIVE_SHADOW_NO_SOURCE'
        self.status=result

    def render(self):
        from telegram_delivery import tsi
        r=self.status
        lines=['','ZEYNAL | CANLI VERİ AJANI • SHADOW',
               r['status'],'Tahmin motoruna bağlı değil • ücretli sorgu 0']
        if r.get('observed_at_utc'):lines.append('Kontrol '+tsi(r['observed_at_utc']))
        for league,v in r.get('leagues',{}).items():lines.append(league+' | '+ ' / '.join(v))
        if 'nba_upcoming_observed' in r:lines.append(f"NBA gözlenen yaklaşan maç: {r['nba_upcoming_observed']}")
        if r.get('history'):lines.append('Takım geçmişi: '+str(r['history']))
        lines.append(f"Son döngü native sorgu: {r.get('native_requests',0)} | üst sınır {PER_CYCLE}")
        lines.extend(k+': '+str(v) for k,v in sorted(r.get('source_status',{}).items()))
        lines.append(f"Kanıt alanı: {r.get('stored_files',0)} dosya / {r.get('stored_bytes',0)} bayt")
        lines.append('Sakatlık ve Avrupa box/dakika/piyasa toplama bu aşamada bağlı değil.')
        lines.append('Gözlenen veri ≠ eksiksiz veri. Canlı skor faydası ölçülmedi.')
        return lines


async def run(app):
    agent=app.bot_data['live_data_agent']
    while True:
        try:await asyncio.to_thread(agent.step)
        except asyncio.CancelledError:raise
        except Exception as exc:agent.status={'status':'LIVE_SHADOW_ERROR','error':type(exc).__name__}
        await asyncio.sleep(INTERVAL)
