import asyncio
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.team_identity import digest
from hybrid_engine.p0_source_guard import AsyncSingleFlight,SingleFlight,SourceDeferred
from hybrid_engine.p0_automatic_sources import SharedRosterCache,SharedRosterReview,P0AutomaticSources
from hybrid_engine.production_mobile_ui import decision_roster_summary
from hybrid_engine.current_roster import player_key

URL='https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-02_06_15PM.pdf'


@pytest.mark.parametrize('http,status',[(403,'SOURCE_HTTP_ERROR'),(429,'SOURCE_HTTP_ERROR'),(None,'SOURCE_TIMEOUT')])
def test_failure_stops_requests_and_survives_restart(tmp_path,http,status):
    now=int(time.time());calls=[]
    def getter(url,*,deadline):
        calls.append(url)
        return dict(status=status,http_status=http)
    cache=SharedRosterCache(tmp_path,clock=lambda:now)
    reviewer=SharedRosterReview(cache,getter=getter,clock=lambda:now,abort_cycle=True)
    with pytest.raises(SourceDeferred):reviewer._get(URL,time.monotonic()+5)
    restarted=SharedRosterCache(tmp_path,clock=lambda:now)
    assert restarted.cooldown_until()>=now+900
    second=SharedRosterReview(restarted,getter=getter,clock=lambda:now,abort_cycle=True)
    with pytest.raises(SourceDeferred):second._get(URL,time.monotonic()+5)
    assert calls==[URL]


def test_304_preserves_old_receipt_and_does_not_fake_200(tmp_path):
    import json
    now=int(time.time());body=b'%PDF-1.4 fixture';pin=hashlib.sha256(body).hexdigest()
    meta=dict(url=URL,status='RECEIVED',http_status=200,started_at_utc=now-302,
              observed_at_utc=now-301,body_sha256=pin,etag='"old"')
    (tmp_path/('source-'+digest(meta)+'.json')).write_text(json.dumps(dict(meta,body_hex=body.hex())))
    calls=[]
    def getter(url,*,deadline,headers):
        calls.append(headers);return dict(url=url,status='SOURCE_NOT_MODIFIED',http_status=304)
    cache=SharedRosterCache(tmp_path,clock=lambda:now)
    reviewer=SharedRosterReview(cache,getter=getter,clock=lambda:now,abort_cycle=True)
    with pytest.raises(SourceDeferred,match='NOT_MODIFIED'):reviewer._get(URL,time.monotonic()+5)
    assert calls==[{'If-None-Match':'"old"'}]
    assert cache.find(URL) is None
    assert len(list(tmp_path.glob('source-*.json')))==1
    assert len(list(tmp_path.glob('p0-pdf-validation-*.json')))==1
    again=SharedRosterReview(SharedRosterCache(tmp_path,clock=lambda:now),getter=getter,clock=lambda:now,abort_cycle=True)
    with pytest.raises(SourceDeferred,match='NOT_MODIFIED'):again._get(URL,time.monotonic()+5)
    assert len(calls)==1


def test_sync_singleflight_shares_first_result():
    flight=SingleFlight();started=threading.Event();release=threading.Event();calls=[]
    def work():
        calls.append(1);started.set();assert release.wait(3);return {'value':1}
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(flight.run,'same',work);assert started.wait(2)
        b=pool.submit(flight.run,'same',work);time.sleep(.05);release.set()
        assert a.result()==b.result()=={'value':1}
    assert calls==[1]


def test_async_analyze_refresh_share_task():
    async def run():
        flight=AsyncSingleFlight();calls=[];started=asyncio.Event();release=asyncio.Event()
        async def work():
            calls.append(1);started.set();await release.wait();return {'ok':True}
        a=asyncio.create_task(flight.run('same',work));await started.wait()
        b=asyncio.create_task(flight.run('same',work));await asyncio.sleep(0);release.set()
        assert await a==await b=={'ok':True}
        assert calls==[1]
    asyncio.run(run())


def test_roster_only_two_teams_and_one_player_row():
    now=int(time.time())
    def directory(tid,name,pid):
        return dict(team_id=tid,complete=True,http_status=200,players=[pid],name_to_id={player_key(name):pid})
    def row(tid,team,pid,name,source):
        return dict(team_id=tid,team_name=team,player_id=pid,player_name=name,source=source,status='Out',
            note='Knee',status_updated_at_utc=now-30,identity_status='SOURCE_PLAYER_ID' if source=='ESPN' else 'EXACT_ESPN_ROSTER_MATCH')
    entry=dict(tipoff_utc=now+3600,decision_roster_teams={'1':'Philadelphia 76ers','2':'Denver Nuggets'},
        decision_roster_directories={'1':directory('1','Joel Embiid','11'),'2':directory('2','Nikola Jokic','22')},
        decision_roster_records=[row('1','Philadelphia 76ers','11','Joel Embiid','ESPN'),
            row('1','Philadelphia 76ers','11','Embiid,Joel','NBA_OFFICIAL_PDF'),
            row('1','Philadelphia 76ers','11','Joel Embiid','ESPN'),
            row('2','Denver Nuggets','22','Nikola Jokic','ESPN'),
            row('3','Boston Celtics','33','Foreign Player','ESPN')])
    value=decision_roster_summary(entry,now)
    assert value.count('Joel Embiid')==1 and value.count('Nikola Jokic')==1
    assert 'Foreign Player' not in value and 'Boston Celtics' not in value
    assert 'PDF/ESPN' in value and 'Tekil oyuncu: 2' in value


def test_fallback_is_separate_from_admitted_model_pin(tmp_path):
    import json
    now=int(time.time());root=tmp_path/'roster';root.mkdir()
    original=dict(league='NBA',fixture_id='game-1',fixture_start_utc=now+3600,
        season='2026/2027',provider_fixture_ids=['123'])
    review=dict({k:original[k] for k in ('fixture_id','fixture_start_utc','season','provider_fixture_ids')},
        observed_at_utc=now-600,valid_until_utc=now-300,
        record_class='SOURCE_ACCESS_PROBE_NOT_FORECAST_LINKED',status='CURRENT_SOURCE_OBSERVATIONS',
        official_pdf_http_status=200,official_pdf_clock_verified=True,
        official_code='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED')
    pin=digest(review);(root/('review-'+pin+'.json')).write_text(json.dumps(dict(payload=review,sha256=pin)))
    cache=SharedRosterCache(root,clock=lambda:now);cache.note_failure(dict(status='SOURCE_HTTP_ERROR',http_status=429),url=URL)
    source=P0AutomaticSources(tmp_path,cache,clock=lambda:now)
    source._prepare=lambda *a,**kw:dict(status='P0_AUTO_SOURCE_OR_ARCHIVE_BLOCKED',source_failure=cache.blocked(URL),review_sha256=None,actual_cycle_requests=0,request_limit=16,forecast_created=False,production_changed=False)
    out=source.prepare(original)
    assert out['status']=='P0_AUTO_SOURCE_FALLBACK'
    assert out['fallback_review_sha256']==pin and out['review_sha256'] is None
    assert out['fallback_display_only'] and out['actual_cycle_requests']==0
    assert out['request_limit']==16 and out['forecast_created'] is False and out['production_changed'] is False


@pytest.mark.parametrize('http,status',[(403,'SOURCE_HTTP_ERROR'),(429,'SOURCE_HTTP_ERROR'),(None,'SOURCE_TIMEOUT')])
def test_scoped_circuit_does_not_block_independent_source(tmp_path,http,status):
    now=int(time.time());cache=SharedRosterCache(tmp_path,clock=lambda:now)
    cache.note_failure(dict(http_status=http,status=status),url=URL)
    from hybrid_engine.current_roster import PREFIX
    espn=PREFIX+'summary?event=123'
    other=URL.replace('06_15PM','06_30PM')
    restarted=SharedRosterCache(tmp_path,clock=lambda:now)
    assert restarted.blocked(URL)
    assert restarted.blocked(espn) is None
    assert bool(restarted.blocked(other))==(http in (403,429))
    calls=[]
    body=b'{}'
    def getter(url,*,deadline):
        calls.append(url)
        return dict(url=url,status='RECEIVED',http_status=200,started_at_utc=now,
            observed_at_utc=now,body_sha256=hashlib.sha256(body).hexdigest(),body=body)
    review=SharedRosterReview(restarted,getter=getter,clock=lambda:now,abort_cycle=True)
    assert review._get(espn,time.monotonic()+5)['body']==body
    with pytest.raises(SourceDeferred):review._get(URL,time.monotonic()+5)
    assert calls==[espn]


def test_legacy_scope_recovered_only_from_exact_native_receipt(tmp_path):
    import json
    from hybrid_engine.current_roster import PREFIX
    now=int(time.time());root=tmp_path/'roster';root.mkdir()
    old=dict(observed_at_utc=now,next_attempt_utc=now+1800,http_status=429,status='SOURCE_HTTP_ERROR')
    old_path=root/('p0-auto-failure-'+digest(old)+'.json');old_path.write_text(json.dumps(old))
    cache=SharedRosterCache(root,clock=lambda:now)
    espn=PREFIX+'summary?event=123'
    assert cache.blocked(espn)['scope']=='LEGACY_UNKNOWN'
    native=dict(format='NBA_SOURCE_FAILURE_V1',url=URL,scope='HOST',status='SOURCE_HTTP_ERROR',
        http_status=429,observed_at_utc=now,next_attempt_utc=now+1800)
    (root/('nba-source-failure-'+digest(native)+'.json')).write_text(json.dumps(native))
    assert cache.blocked(URL)['legacy_scope_recovered']
    assert cache.blocked(espn) is None
    assert json.loads(old_path.read_text())==old


def test_304_followed_by_fresh_200_after_quiet_window(tmp_path):
    import json
    now=[int(time.time())];body=b'%PDF-1.4 fixture';pin=hashlib.sha256(body).hexdigest()
    meta=dict(url=URL,status='RECEIVED',http_status=200,started_at_utc=now[0]-302,
              observed_at_utc=now[0]-301,body_sha256=pin,etag='"old"')
    (tmp_path/('source-'+digest(meta)+'.json')).write_text(json.dumps(dict(meta,body_hex=body.hex())))
    calls=[]
    def getter(url,*,deadline,headers=None):
        calls.append(headers)
        if headers:return dict(url=url,status='SOURCE_NOT_MODIFIED',http_status=304)
        return dict(url=url,status='RECEIVED',http_status=200,started_at_utc=now[0],
            observed_at_utc=now[0],body_sha256=pin,body=body,etag='"old"')
    cache=SharedRosterCache(tmp_path,clock=lambda:now[0])
    with pytest.raises(SourceDeferred):SharedRosterReview(cache,getter=getter,clock=lambda:now[0],abort_cycle=True)._get(URL,time.monotonic()+5)
    now[0]+=300
    fresh=SharedRosterReview(cache,getter=getter,clock=lambda:now[0],abort_cycle=True)._get(URL,time.monotonic()+5)
    assert calls==[{'If-None-Match':'"old"'},None]
    assert fresh['observed_at_utc']==now[0] and fresh['http_status']==200
    assert len(list(tmp_path.glob('source-*.json')))==2


def test_p0_card_does_not_start_second_legacy_source_pipeline():
    from types import SimpleNamespace
    from hybrid_engine.auto_nba_evidence import schedule_auto
    app=SimpleNamespace(bot_data={'auto_nba_player_pipeline':{'chat_id':123}})
    assert schedule_auto(app,'NBA',{'status':'ANALYSIS_OK','p0_mobile_card':True},123) is False
    assert 'auto_nba_last_attempt' not in app.bot_data


def test_independent_history_continues_after_pdf_error(tmp_path,monkeypatch):
    from collections import Counter
    from hybrid_engine import p0_automatic_sources as auto
    now=int(time.time())
    original=dict(league='NBA',fixture_id='game-1',season='2026/2027',fixture_start_utc=now+3600,
        provider_fixture_ids=['123'],home=dict(provider_id='1',official_name='Home'),away=dict(provider_id='2',official_name='Away'))
    cache=SharedRosterCache(tmp_path/'roster',clock=lambda:now)
    monkeypatch.setattr(auto,'history_due',lambda *a:['1','2'])
    monkeypatch.setattr(auto,'fresh_review',lambda *a:None)
    class Agent:
        calls=0;counts=Counter();storage_limited=False
        def __init__(self,*a,**kw):pass
        def _disk(self):pass
        def _index_archive(self):pass
        def _roster_get(self,*a,**kw):raise AssertionError('no network')
        def nba_p0_targets(self,*a):
            self.calls+=2
            return 2026,[dict(canonical_id='game-1',start_ts_utc=now+3600,provider_fixture_ids=['123'],home_team_id='1',away_team_id='2')]
        def nba_p0_rosters(self,*a):
            self.calls+=1
            cache.note_failure(dict(http_status=403,status='SOURCE_HTTP_ERROR'),url=URL)
            raise SourceDeferred('P0_AUTO_SOURCE_FALLBACK',cache.blocked(URL))
        def nba_p0_history(self,*a,**kw):
            self.calls+=13
            return {'1':{'history_ready':True},'2':{'history_ready':True}}
    out=P0AutomaticSources(tmp_path,cache,clock=lambda:now,agent_factory=Agent).prepare(original)
    assert out['status']=='P0_AUTO_SOURCE_FALLBACK' and out['actual_cycle_requests']==16
    assert out['source_failure']['http_status']==403
    assert all(v['history_ready'] for v in out['history'].values())
    assert out['review_sha256'] is None and out['forecast_created'] is False


@pytest.mark.parametrize('second_status',[200,403,429])
def test_scoped_primary_403_preserves_independent_official_index(tmp_path,second_status):
    from tests.test_current_roster import FixtureSources,snapshot,extraction,PDF,NOW
    from hybrid_engine.current_roster import context_for,season_index,NBA_COM_INJURY_INDEX
    import hashlib
    primary=season_index('2026/2027')
    url='https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-11-16_11_00AM.pdf'
    native=FixtureSources(now=NOW);calls=[]
    def getter(source,*,deadline):
        calls.append(source)
        if source==primary:return dict(status='SOURCE_HTTP_ERROR',http_status=403)
        if source==NBA_COM_INJURY_INDEX and second_status!=200:
            return dict(status='SOURCE_HTTP_ERROR',http_status=second_status)
        if source in (NBA_COM_INJURY_INDEX,url):
            body=('<a href="'+url+'">report</a>').encode() if source==NBA_COM_INJURY_INDEX else PDF
            return dict(url=source,status='RECEIVED',http_status=200,body=body,body_sha256=hashlib.sha256(body).hexdigest(),started_at_utc=NOW-1,observed_at_utc=NOW)
        return dict(native(source,deadline=deadline),http_status=200)
    cache=SharedRosterCache(tmp_path,clock=lambda:NOW)
    reviewer=SharedRosterReview(cache,getter=getter,clock=lambda:NOW,abort_cycle=True)
    reviewer.extractor=lambda path,deadline:dict(extraction(),report_titles=['InjuryReport:11/16/2611:00AM'])
    context=context_for(snapshot())
    out=reviewer.review(context)
    assert calls.count(primary)==calls.count(NBA_COM_INJURY_INDEX)==1
    assert cache.blocked(primary)['http_status']==403
    assert out['index_failure']['http_status']==403
    if second_status==200:
        assert out['official_discovery_mode']=='LIVE_NBA_COM_OFFICIAL_INDEX'
        assert calls.count(url)==1
        assert out['official_pdf_clock_verified']
        assert any(row['source']=='NBA_OFFICIAL_PDF' for row in out['records'])
    else:
        assert out['alternate_index_failure']['http_status']==second_status
        assert not any('ak-static' in source for source in calls)
        assert not any(row['source']=='NBA_OFFICIAL_PDF' for row in out['records'])
        assert cache.blocked(NBA_COM_INJURY_INDEX)['http_status']==second_status
    assert not out['forecast_changed'] and not out['model_adjustment_applied']
