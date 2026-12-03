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
