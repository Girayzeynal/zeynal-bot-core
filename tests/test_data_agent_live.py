from hybrid_engine.data_agent_live import LiveDataAgent,allowed,PER_CYCLE


def test_live_agent_bounded_native_failure_and_no_paid_access(tmp_path):
    calls=[]
    def denied(provider,url):
        calls.append((provider,url))
        return dict(provider=provider,source_url=url,status='SOURCE_RATE_LIMITED',http_status=429,retry_after_seconds=600)
    a=LiveDataAgent(tmp_path/'agent',fetcher=denied)
    a.step()
    assert a.status['status']=='LIVE_SHADOW_NO_SOURCE'
    assert 0<len(calls)<=PER_CYCLE
    assert a.status['paid_requests']==0
    assert not a.status['production_changed']
    assert not list(a.raw.glob('*.json'))
    assert all(allowed(p,u) for p,u in calls)
    assert not allowed('THE_ODDS_API','https://api.the-odds-api.com/v4/sports')
    assert not allowed('ESPN','https://site.api.espn.com.evil.test/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261202&limit=1000')


def test_forecast_handoff_only_admitted_fresh_history(tmp_path):
    import time
    from core.team_identity import digest
    stamp=int(time.time());calls=[]
    def native(provider,url):
        calls.append(url);doc={'a':1}
        return dict(provider=provider,source_url=url,status='DOCUMENT_RECEIVED',http_status=200,document=doc,
                    document_sha256=digest(doc),observed_at_utc=stamp,ingested_at_utc=stamp)
    a=LiveDataAgent(tmp_path/'agent',fetcher=native)
    url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401000123'
    original=a.fetch('ESPN',url)
    assert a.forecast_transport('ESPN',url)==original
    assert len(calls)==1 and a.handoff_hits==1
    fixture='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261202&limit=1000'
    a.fetch('ESPN',fixture);a.forecast_transport('ESPN',fixture)
    assert len(calls)==3 and a.handoff_hits==1


def test_euro_history_envelope_reopens_without_clock_rewrite(tmp_path):
    import time
    import pytest
    from core.team_identity import digest
    stamp=int(time.time())-600
    url='https://api-live.euroleague.net/v2/competitions/E/seasons/E2026/games/12/stats'
    doc={'example':'historical not live'}
    r=dict(provider='EUROLEAGUE_LIVE',source_url=url,status='DOCUMENT_RECEIVED',
           http_status=200,document=doc,document_sha256=digest(doc),
           observed_at_utc=stamp,ingested_at_utc=stamp)
    a=LiveDataAgent(tmp_path/'agent')
    path=a._save(a.raw,'source',r)
    restored=LiveDataAgent(a.root)
    restored._index_archive()
    assert restored.euro_history_index[url][1]==path
    assert restored._historical_receipt(path,url,stamp+1)==r
    with pytest.raises(ValueError):
        restored._historical_receipt(path,url,stamp-1)
    (a.raw/('document-'+digest(doc)+'.json')).write_text('{"changed":true}')
    with pytest.raises(ValueError):
        restored._historical_receipt(path,url,stamp+1)


def test_europe_rotation_units_and_shadow_no_primary_mutation():
    from hybrid_engine.europe_player_shadow import euro_rotation,attach
    import pytest
    weights=[40,37,33,28,24,18,12,8]
    values=euro_rotation(weights)
    assert sum(values)==pytest.approx(200) and max(values)<=40+1e-8
    p=dict(home=80,away=76,quarters=dict(home=[20]*4,away=[19]*4))
    result=attach(p,dict(player_delta=dict(home=2,away=-1)))
    assert result['shadow_score']==dict(home=82,away=75,total=157)
    assert p['home']==80 and p['quarters']['home']==[20]*4


def test_live_status_is_running_before_native_response(tmp_path):
    seen=[]
    def denied(provider,url):
        seen.append(dict(a.status))
        return dict(provider=provider,source_url=url,status='SOURCE_RATE_LIMITED',http_status=429,retry_after_seconds=600)
    a=LiveDataAgent(tmp_path/'agent',fetcher=denied)
    a.step()
    assert seen and seen[0]['status']=='LIVE_SHADOW_RUNNING'
    assert seen[0]['native_requests']==1
    assert seen[0]['current_stage']=='REQUEST_IN_PROGRESS'
    assert a.status['status']=='LIVE_SHADOW_NO_SOURCE'


def test_storage_cap_does_not_admit_unsaved_receipt_or_stop_live_fetch(tmp_path,monkeypatch):
    import time
    from core.team_identity import digest
    import hybrid_engine.data_agent_live as mod
    stamp=int(time.time());calls=[]
    def native(provider,url):
        calls.append(url);doc={'a':1}
        return dict(provider=provider,source_url=url,status='DOCUMENT_RECEIVED',http_status=200,document=doc,
                    document_sha256=digest(doc),observed_at_utc=stamp,ingested_at_utc=stamp)
    a=LiveDataAgent(tmp_path/'agent',fetcher=native)
    monkeypatch.setattr(mod,'MAX_FILES',1)
    url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401000123'
    r=a.fetch('ESPN',url)
    assert r['status']=='DOCUMENT_RECEIVED' and a.storage_limited
    assert ('ESPN',url) not in a.admitted and a.counts['RECEIPT_NOT_PERSISTED_STORAGE_LIMIT']==1
    a._disk()
    assert a.storage_limited
    a.forecast_transport('ESPN',url)
    assert len(calls)==2 and a.handoff_hits==0
    assert len(list(a.raw.glob('*.json')))==1


def test_nba_archive_index_preserves_old_summary_clock(tmp_path):
    import time
    from core.team_identity import digest
    stamp=int(time.time())-3600
    url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401000123'
    doc={'header':{'id':'401000123'}}
    r=dict(provider='ESPN',source_url=url,status='DOCUMENT_RECEIVED',http_status=200,
           document=doc,document_sha256=digest(doc),observed_at_utc=stamp,ingested_at_utc=stamp)
    a=LiveDataAgent(tmp_path/'agent')
    a._save(a.raw,'source',r)
    b=LiveDataAgent(a.root);b._index_archive()
    assert b.archived_nba_summary(url,stamp+3600)==r
    assert b.archived_nba_summary(url,stamp-1) is None
    assert b.archived_nba_summary(url,stamp+8*86400) is None


def test_euro_participation_agent_exact_player_conflict_and_missing(tmp_path):
    import base64,hashlib
    from hybrid_engine.data_agent_live import LiveDataAgent
    from hybrid_engine.europe_injury_public_sources import participation_sources
    from core.team_identity import digest
    from datetime import datetime,timezone
    now=int(datetime(2026,12,2,13,tzinfo=timezone.utc).timestamp())
    ctx=dict(league='EUROLEAGUE',season='2026/2027',fixture_id='a'*64,fixture_start_utc=now+99000,
        home_team_id='IST',away_team_id='VBC',home=dict(official_name='Anadolu Efes Istanbul'),
        away=dict(official_name='Valencia Basket'),native_round=15)
    reg=dict(league='EuroLeague',season=ctx['season'],fixture_id=ctx['fixture_id'],teams={
        'home':dict(team_id='IST',players=['P1','P2'],player_names={'P1':'Bruno Fernando','P2':'Other Player'},observed_at_utc=now-5,ingested_at_utc=now-5),
        'away':dict(team_id='VBC',players=['P3'],player_names={'P3':'Jasiel Rivero'},observed_at_utc=now-5,ingested_at_utc=now-5)})
    agent=LiveDataAgent(tmp_path/'participation')
    def store(name,status):
        spec=next(x for x in participation_sources(ctx) if x['name']==name)
        html=f'<table><tr><th>Player</th><th>Team</th><th>Status</th><th>Round</th></tr><tr><td>Bruno Fernando</td><td>Anadolu Efes</td><td>{status}</td><td>Round 15</td></tr></table>'.encode()
        row=dict(source=name,url=spec['url'],kind=spec['kind'],status='SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY',
            observed_at_utc=now-2,ingested_at_utc=now-1,incomplete_html=False,
            document_sha256=hashlib.sha256(html).hexdigest(),participation_body_b64=base64.b64encode(html).decode())
        assert agent._save(agent.raw,'news-candidate',row)
    empty=agent.archived_euro_participation(ctx,reg,now)
    assert empty['status']=='NO_ADMITTED_REPORTS'
    assert all(x['resolved_status']=='UNKNOWN' for x in empty['players'])
    store('BASKETNEWS','Doubtful');store('BASKETBALL_SPHERE','Out')
    packet=agent.archived_euro_participation(ctx,reg,now)
    assert packet['status']=='REPORTS_BOUND_CONDITIONAL_ONLY'
    p1=next(x for x in packet['players'] if x['player_id']=='P1')
    assert p1['resolved_status']=='CONFLICT' and p1['preferred_source']=='BASKETNEWS'
    assert p1['reported_absence_candidate'] and p1['availability_probability'] is None
    assert not p1['actual_participation_verified']
    assert all(x['resolved_status']=='UNKNOWN' for x in packet['players'] if x['player_id']!='P1')
    assert agent.archived_euro_participation(ctx,reg,now+1801)['status']=='NO_ADMITTED_REPORTS'


def test_euro_participation_rotation_condition_and_fail_closed_fallback():
    """Synthetic arithmetic and fit integration, not live Efes/Valencia data."""
    from types import SimpleNamespace
    from copy import deepcopy
    import numpy as np
    from core.team_identity import digest
    from hybrid_engine.boxes import checked_stats
    from hybrid_engine.europe_player_shadow import candidate
    from tests.test_hybrid_models import synthetic_cohort

    rows=[v[0] for v in synthetic_cohort(8)]
    now=rows[-1]['fixture_start_utc']+86400
    target=dict(league='EuroLeague',season='SYNTHETIC',fixture_id='target',
        home_team_id='A',away_team_id='B',fixture_start_utc=now+3600)
    for i,row in enumerate(rows):
        row['league']='EuroLeague'
        box=row['box'];box['players']=[]
        for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id'):
            box[k]=row[k]
        box['source_digest']=digest(box['source'])
        for side,stats in box['teams'].items():
            box['teams'][side]=checked_stats(stats)
            points=stats['points']
            row['periods'][side]=[points//4]*3+[points-3*(points//4)]
            team=row[side+'_team_id']
            # Eight historically observed players, exact 200 minutes.
            weights=[35+i%3,32-i%3,30,28,25,20,17,13]
            assert sum(weights)==200
            for j,m in enumerate(weights):
                box['players'].append(dict(side=side,team_id=team,player_id=team+str(j),
                    seconds_played=m*60,data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP'))
    registration=dict(league=target['league'],season=target['season'],fixture_id=target['fixture_id'],
        scope='SEASON_REGISTRATION_NOT_MATCH_AVAILABILITY',
        teams={side:dict(team_id=target[side+'_team_id'],
            players=[target[side+'_team_id']+str(j) for j in range(8)],
            observed_at_utc=now-2,ingested_at_utc=now-1) for side in ('home','away')})
    cut=SimpleNamespace(target=target,cutoff_utc=now,history=rows)
    baseline=candidate(cut,registration)
    packet=dict(target,asof_utc=now,actual_participation_verified=False,availability_probability=None,
        model_input='CONDITIONAL_SENSITIVITY_ONLY',status='REPORTS_BOUND_CONDITIONAL_ONLY',
        source_rows=[],players=[dict(side='home',team_id='A',player_id='A0',player_name='Synthetic Player',
            resolved_status='CONFLICT',reported_absence_candidate=True,actual_participation_verified=False,
            availability_probability=None,evidence_sha256='a'*64)])
    packet['source_rows']=[dict(target,side='home',team_id='A',player_id='A0',source=source,priority=i,
        reported_status=status,observed_at_utc=now-2,ingested_at_utc=now-1,
        actual_participation_verified=False,availability_probability=None)
        for i,(source,status) in enumerate((('BASKETNEWS','QUESTIONABLE'),('BASKETBALL_SPHERE','OUT')),1)]
    packet['players'][0]['evidence_sha256']=digest(packet['source_rows'])
    result=candidate(cut,registration,packet)
    assert result['primary_rotation_policy']=='HISTORICAL_MINUTE_REFERENCE'
    assert result['participation_changes_primary'] is False
    assert result['expected_minutes']==baseline['expected_minutes']
    assert result['player_model']==baseline['player_model']
    case=result['participation_scenarios'][0]
    assert case['status']=='CONDITIONAL_ONLY' and case['expected_minutes']['A0']==0
    assert abs(sum(case['expected_minutes'].values())-200)<1e-7
    assert max(case['expected_minutes'].values())<=40+1e-8
    assert np.isfinite(list(case['score_delta_from_selected'].values())).all()
    assert case['availability_probability'] is None and not case['primary_changed'] and not case['active_for_primary_score']
    for broken in (dict(packet,source_rows=[]),dict(packet,source_rows=[dict(packet['source_rows'][0],fixture_id='wrong')]),
                   dict(packet,players=[None,{}])):
        refused=candidate(cut,registration,broken)
        assert not refused['participation_scenarios']
        assert refused['player_model']==baseline['player_model']
    for bad in (dict(packet,fixture_id='wrong'),dict(packet,availability_probability=.5),
                dict(packet,asof_utc=now+1),dict(packet,actual_participation_verified=True)):
        fallback=candidate(cut,registration,bad)
        assert fallback['participation']['status']=='EURO_PARTICIPATION_CONTEXT_REFUSED'
        assert fallback['player_model']==baseline['player_model']
        assert fallback['expected_minutes']==baseline['expected_minutes']
        assert not fallback['participation_scenarios']
    missing=candidate(cut,registration,dict(packet,players=[],status='NO_ADMITTED_REPORTS'))
    assert not missing['participation_scenarios']
    assert missing['player_model']==baseline['player_model']
    assert missing['expected_minutes']==baseline['expected_minutes']


def test_euro_participation_source_failures_use_same_agent_path(tmp_path,monkeypatch):
    import time
    from hybrid_engine import europe_injury_public_sources as src
    now=int(time.time())
    ctx=dict(league='EUROLEAGUE',season='2026/2027',fixture_id='target',fixture_start_utc=now+3600,
        home_team_id='A',away_team_id='B',home=dict(official_name='Anadolu Efes Istanbul'),
        away=dict(official_name='Valencia Basket'))
    reg=dict(league='EuroLeague',season=ctx['season'],fixture_id='target',teams={
        side:dict(team_id=ctx[side+'_team_id'],players=[side+'1'],player_names={side+'1':'Test Player'},
                  observed_at_utc=now-2,ingested_at_utc=now-1) for side in ('home','away')})
    for i,(code,status) in enumerate(((403,'SOURCE_HTTP_NOT_200'),(429,'SOURCE_RATE_LIMITED'),(None,'SOURCE_TIMEOUT'))):
        def requester(url,**kw):
            if url.endswith('/robots.txt'):return dict(status='RECEIVED',body=b'User-agent: *\nAllow: /')
            return dict(status=status,http_status=code)
        monkeypatch.setattr(src,'request',requester)
        agent=LiveDataAgent(tmp_path/str(i),clock=lambda:now)
        report=agent.collect_euro_participation(ctx)
        assert report['status']==status and report['stored']
        packet=agent.archived_euro_participation(ctx,reg,now)
        assert packet['status']=='NO_ADMITTED_REPORTS'
        assert not packet['source_rows']
        assert all(p['resolved_status']=='UNKNOWN' and p['secondary_rotation_policy']=='NONE' for p in packet['players'])
        assert any(s['status']==status and s['http_status']==code for s in packet['source_status'])
        assert agent.collect_euro_participation(ctx).get('source')!=report['source']


# Only the opt-in real-data acceptance tests use this persistent directory.
# Ordinary offline unit tests remain isolated.
import pytest


@pytest.fixture
def euro_live_acceptance(request):
    import os,time,json,fcntl
    from pathlib import Path
    from zipfile import ZipFile
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from core.team_identity import digest
    from hybrid_engine.europe_injury_public_sources import _official_team_key
    from hybrid_engine.europe_native_roster_source import endpoint
    from verified_history import checked_fetch
    flag=('ZEYNAL_LIVE_BOX_ROTATION' if request.node.name=='test_euro_real_box_rotation_acceptance'
          else 'ZEYNAL_LIVE_PARTICIPATION')
    if os.getenv(flag)!='1':pytest.skip('Explicit actual-source acceptance disabled')
    configured=os.getenv('ZEYNAL_LIVE_ACCEPTANCE_ROOT')
    assert configured,'LIVE_PERSISTENT_ACCEPTANCE_ROOT_REQUIRED'
    root=Path(configured).expanduser().absolute()
    assert root.resolve()==root and root!=Path.home(),'LIVE_ACCEPTANCE_PATH_REFUSED'
    agent=LiveDataAgent(root)
    # A single process may spend this root's cycle budget. Keep the clock
    # across test invocations and restarts; never reset it by deleting files.
    fd=os.open(root/'.acceptance-cycle.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'r+') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:pytest.fail('LIVE_ACCEPTANCE_ROOT_IN_USE')
        agent._disk()
        assert not agent.storage_limited,'LIVE_ACCEPTANCE_STORAGE_LIMIT'
        seed=os.getenv('ZEYNAL_LIVE_ACCEPTANCE_SEED')
        if seed:
            # Restore only exact, immutable news receipts, not generated
            # predictions or reconstructed data with refreshed timestamps.
            with ZipFile(Path(seed).expanduser()) as z:
                assert z.testzip() is None
                for member in z.infolist():
                    n=member.filename
                    if not n.startswith('news-candidate-'):continue
                    assert Path(n).name==n and member.file_size<=2*1024*1024
                    obj=json.loads(z.read(member))
                    assert n=='news-candidate-'+digest(obj)+'.json'
                    assert agent._save(agent.raw,'news-candidate',obj) is not None
        agent._restore_news_backoff()
        agent._index_archive()
        now=int(time.time());last=lock.read().strip()
        assert not last or (last.isdigit() and 0<int(last)<=now-300), 'LIVE_SHARED_CYCLE_COOLDOWN_OR_CLOCK_INVALID'
        lock.seek(0);lock.truncate();lock.write(str(now));lock.flush();os.fsync(lock.fileno())
        day=os.getenv('ZEYNAL_LIVE_FIXTURE_DAY','2026-12-03')
        home=os.getenv('ZEYNAL_LIVE_HOME','Anadolu Efes Istanbul')
        away=os.getenv('ZEYNAL_LIVE_AWAY','Valencia Basket')
        local=datetime.fromisoformat(day);year=local.year if local.month>=7 else local.year-1
        cat=agent._catalog('EUROLEAGUE_LIVE',f'https://api-live.euroleague.net/v2/competitions/E/seasons/E{year}/games',year,'E')
        native={x['identifier']:x for x in cat['payload']['raw']['data']}
        keys=(_official_team_key('EUROLEAGUE',home),_official_team_key('EUROLEAGUE',away))
        assert all(keys),'LIVE_TARGET_TEAM_IDENTITY_UNKNOWN'
        matches=[]
        for g in cat['payload']['fixtures']:
            if datetime.fromtimestamp(g['start_ts_utc'],ZoneInfo('Europe/Istanbul')).date().isoformat()!=day:continue
            x=native[g['provider_fixture_ids'][0]]
            names=[x[k]['club']['name'] for k in ('local','road')]
            if tuple(_official_team_key('EUROLEAGUE',n) for n in names)==keys:matches.append((g,x,names))
        assert len(matches)==1,'LIVE_EXACT_FIXTURE_NOT_FOUND'
        g,x,names=matches[0]
        assert not g['completed'] and int(time.time())<g['start_ts_utc'],'LIVE_PREMATCH_WINDOW_CLOSED'
        target=dict(league=g['league'],season=f'{year}/{year+1}',fixture_id=g['canonical_id'],
            fixture_start_utc=g['start_ts_utc'],home_team_id=g['home_team_id'],away_team_id=g['away_team_id'])
        ctx=dict(target,league='EUROLEAGUE',home=dict(official_name=names[0]),away=dict(official_name=names[1]))
        if type(x.get('round')) is int:ctx['native_round']=x['round']
        for side in ('home','away'):
            checked_fetch(agent.fetch,'EUROLEAGUE_LIVE',endpoint('EUROLEAGUE',target['season'],target[side+'_team_id']))
        reg=agent.archived_euro_registration(target,int(time.time()))
        assert reg is not None,'LIVE_NATIVE_ROSTER_UNAVAILABLE'
        try:yield agent,cat,g,target,ctx,reg
        finally:
            print('ACTUAL_CYCLE_REQUESTS:',agent.calls,'/',PER_CYCLE)
            assert agent.calls<=PER_CYCLE,'LIVE_SHARED_CYCLE_BUDGET_EXCEEDED'


def test_euro_participation_live_acceptance(euro_live_acceptance):
    """Strict actual source checks; a cooldown is not a successful access."""
    import time,json
    from hybrid_engine.europe_injury_public_sources import participation_sources
    agent,cat,g,target,ctx,reg=euro_live_acceptance
    specs=participation_sources(ctx)
    required={'OFFICIAL_LEAGUE','BASKETNEWS','BASKETBALL_SPHERE'}
    assert required<={s['name'] for s in specs},'LIVE_REQUIRED_SOURCE_MISSING'
    reports=[]
    # All attempts, including robots and nested reads, share one 16-call
    # budget; official sources first, then mandatory editorial sources.
    # Never reset calls inside this loop.
    for _ in specs:
        report=agent.collect_euro_participation(ctx,required_first=required)
        reports.append(report)
        if not report.get('source'):break
    packet=agent.archived_euro_participation(ctx,reg,int(time.time()))
    schedule=agent.euro_participation_schedule(ctx,required_first=required)
    observed={r['source']:r for r in reports if r.get('source')}
    deferred={r['source']:r for r in schedule if r['source'] not in observed}
    source_gates={}
    for name in sorted(required):
        r=observed.get(name)
        if r is None:
            row=deferred.get(name,dict(status='SOURCE_NOT_SCHEDULED'))
            source_gates[name]=dict(passed=False,actual_http_attempted=False,
                status=row['status'],next_attempt_utc=row.get('next_attempt_utc'),
                host_retry_after_utc=row.get('host_retry_after_utc'))
        else:
            ok=(r.get('stored') is True and r.get('http_status')==200
                and r.get('status')=='SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY')
            source_gates[name]=dict(passed=ok,actual_http_attempted=r.get('actual_request_count',0)>0,
                status=r['status'],http_status=r.get('http_status'),next_attempt_utc=r.get('next_attempt_utc'))
    bound={r['source'] for r in packet['source_rows']}
    editorial_binding={'BASKETNEWS','BASKETBALL_SPHERE'}<=bound
    official_binding='OFFICIAL_LEAGUE' in bound or any(s['name'] in bound for s in specs if s['kind']=='OFFICIAL_CLUB_INDEX')
    precise_official=packet['official_report_verified_count']>0
    print(json.dumps(dict(fixture=target,attempts=reports,source_status=packet['source_status'],
        deferred_sources=list(deferred.values()),mandatory_source_gates=source_gates,
        editorial_binding=editorial_binding,official_binding=official_binding,precise_official=precise_official,
        bound_rows=len(packet['source_rows']),official_report_verified_count=packet['official_report_verified_count'],
        publisher_backoff=agent.news_host_next),ensure_ascii=False,indent=2))
    assert packet['actual_participation_verified'] is False and packet['availability_probability'] is None
    for row in packet['source_rows']:
        assert row['fixture_id']==target['fixture_id']
        assert row['player_id'] in reg['teams'][row['side']]['players']
        assert row['actual_participation_verified'] is False and row['availability_probability'] is None
    failures=[f'LIVE_SOURCE_NOT_VERIFIED: {name}: {r}' for name,r in source_gates.items() if not r['passed']]
    if not editorial_binding:failures.append('LIVE_EDITORIAL_PLAYER_BINDING_NOT_VERIFIED')
    if not official_binding:failures.append('LIVE_OFFICIAL_PLAYER_BINDING_NOT_VERIFIED')
    if not precise_official:failures.append('LIVE_PRECISE_OFFICIAL_REPORT_NOT_VERIFIED')
    assert not failures,'; '.join(failures)


def test_euro_official_budget_reservation(tmp_path,monkeypatch):
    """New scheduling regression only, no native or publisher HTTP traffic."""
    from hybrid_engine import europe_injury_public_sources as src
    now=1796232552
    ctx=dict(league='EUROLEAGUE',fixture_id='schedule-test',fixture_start_utc=now+86400,
        home=dict(official_name='Anadolu Efes Istanbul'),away=dict(official_name='Valencia Basket'))
    specs=src.participation_sources(ctx)
    calls=[]
    def fake_request(url,**kwargs):
        calls.append(url)
        if 'euroleaguebasketball.net' in url:
            return dict(status='SOURCE_RATE_LIMITED',http_status=429,retry_after='3600')
        if url.endswith('/robots.txt'):
            return dict(status='RECEIVED',http_status=200,body=b'User-agent: *\nAllow: /')
        return dict(status='RECEIVED',http_status=200,body=b'<html><body>Target fixture</body></html>')
    def links(body,spec,context):
        if spec['kind']=='OFFICIAL_CLUB_INDEX':
            return [dict(url=spec['url'].rstrip('/')+'/test-article',title='Test article')]
        return []
    monkeypatch.setattr(src,'request',fake_request)
    monkeypatch.setattr(src,'_article_links_for_fixture',links)
    a=LiveDataAgent(tmp_path/'new-priority',clock=lambda:now)
    a.calls=10
    # Previous real-world 403 policy is represented only by a mock
    # cooldown in this isolated unit test, never a live evidence receipt.
    a.news_host_next['basketnews.com']=now+21600
    required={'OFFICIAL_LEAGUE','BASKETNEWS','BASKETBALL_SPHERE'}
    reports=[a.collect_euro_participation(ctx,required_first=required) for _ in range(3)]
    assert reports[0]['source']=='OFFICIAL_LEAGUE'
    assert reports[0]['host_retry_after_utc']==now+3600
    assert {r['source'] for r in reports[1:]}=={s['name'] for s in specs if s['kind']=='OFFICIAL_CLUB_INDEX'}
    assert all(r['actual_request_count']==2 and r['article_fetch_status']=='ARTICLE_DEFERRED_CYCLE_BUDGET' for r in reports[1:])
    assert a.calls==15 and len(calls)==5
    assert not any('basketnews.com' in url or 'basketballsphere.com' in url for url in calls)
    schedule={r['source']:r for r in a.euro_participation_schedule(ctx,required_first=required)}
    assert schedule['BASKETNEWS']['status']=='PUBLISHER_COOLDOWN_NO_REQUEST'
    assert schedule['OFFICIAL_LEAGUE']['status']=='PUBLISHER_COOLDOWN_NO_REQUEST'
    assert schedule['BASKETBALL_SPHERE']['status']=='AGENT_CYCLE_BUDGET'
    assert not schedule['BASKETNEWS']['actual_http_attempted']
    # The deferred child was not fabricated into the archived witness.
    for obs in a._participation_receipts(ctx,now):
        if obs['kind']=='OFFICIAL_CLUB_INDEX':
            assert obs['participation_articles']==[]
            assert obs['fixture_article_links']


def test_euro_real_box_rotation_acceptance(euro_live_acceptance):
    """New actual native box-score check; no editorial HTTP or synthetic data.
    S0/S1 can be verified independently; a positive S2 requires actual OUT.
    """
    import os,time,json,math
    from historical_research import historical_rows
    from hybrid_engine.boxes import url_for,normalize_box
    from verified_history import checked_fetch
    from verified_analysis import project_live_scores
    from core.team_identity import digest
    agent,cat,g,target,ctx,reg=euro_live_acceptance
    now=int(time.time())
    rows=[v[-1] for v in historical_rows([(cat,cat['sha256'])])]
    by_side={}
    for side in ('home','away'):
        club=target[side+'_team_id']
        by_side[side]=sorted((r for r in rows
            if r['league']==target['league'] and r['season']==target['season']
            and r['fixture_start_utc']<now and r.get('periods') is not None
            and all(len(r['periods'][s])==4 for s in ('home','away'))
            and club in (r['home_team_id'],r['away_team_id'])),
            key=lambda r:r['fixture_start_utc'],reverse=True)[:10]
    order={}
    for pair in zip(by_side['home']+[None]*10,by_side['away']+[None]*10):
        for row in pair:
            if row is not None:order.setdefault(row['fixture_id'],row)
    cached={r['source_url'] for r in agent.archived_euro_boxes(cat,target,now)}
    rejected=[]
    for row in order.values():
        if agent.calls>=PER_CYCLE:break
        url=url_for(row)
        if url in cached:continue
        try:
            receipt=checked_fetch(agent.fetch,'EUROLEAGUE_LIVE',url)
            box=normalize_box(row,receipt)
            if not box['regulation_eligible'] or agent._save(agent.raw,'box',box) is None:
                rejected.append(dict(fixture_id=row['fixture_id'],reason='REGULATION_OR_STORAGE_REFUSED'))
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,AttributeError) as exc:
            rejected.append(dict(fixture_id=row['fixture_id'],reason=str(exc)[:120]))
    cutoff=int(time.time())
    assert cutoff<target['fixture_start_utc'],'LIVE_PREMATCH_WINDOW_CLOSED'
    receipts=agent.archived_euro_boxes(cat,target,cutoff)
    packet=agent.archived_euro_participation(ctx,reg,cutoff)
    require_out=os.getenv('ZEYNAL_LIVE_REQUIRE_OUT')=='1'
    games=[x for x in cat['payload']['fixtures'] if x['completed'] and x['periods'] is not None and x['start_ts_utc']<cutoff]
    prediction,_=project_live_scores(games,target['home_team_id'],target['away_team_id'],[cat],target,cutoff,
        box_receipts=receipts,euro_registration=reg,euro_participation=packet,
        euro_participation_context=ctx,euro_official_out_enabled=require_out)
    ep=prediction['components'].get('europe_player_shadow') or {}
    summary=dict(fixture=target,cutoff_utc=cutoff,catalog_sha256=cat['sha256'],
        receipt_count=len(receipts),box_rejected=rejected,
        receipt_pins=[dict(url=r['source_url'],sha256=r['document_sha256'],receipt_sha256=digest(r),
                           observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc']) for r in receipts],
        status=ep.get('status'),reason=ep.get('reason'),history_games=ep.get('history_games'),
        registered_minute_coverage=ep.get('registered_minute_coverage'),training_sha256=ep.get('training_sha256'),
        history_fixture_ids=ep.get('history_fixture_ids'),training_box_pins=ep.get('training_box_pins'),
        historical_expected_minutes=ep.get('historical_expected_minutes'),expected_minutes=ep.get('expected_minutes'),
        paired_score_models=ep.get('paired_score_models'),paired_qmc_scores=ep.get('paired_qmc_scores'),
        official_out_status=ep.get('official_out_status'),participation_changes_primary=ep.get('participation_changes_primary'),
        official_reports=packet.get('official_report_verified_count'),primary_score={k:prediction[k] for k in ('home','away','total')})
    print(json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False))
    assert ep.get('active_for_primary_score') is True,'REAL_BOX_MODEL_NOT_ACTIVE'
    assert ep.get('calibration_status')=='NOT_CALIBRATED'
    assert ep.get('paired_same_seed') is True and ep.get('training_sha256')
    receipt_by_url={r['source_url']:r for r in receipts}
    observed_box_pins={}
    for row in order.values():
        r=receipt_by_url.get(url_for(row))
        if r is not None:
            box=normalize_box(row,r)
            if box['regulation_eligible']:observed_box_pins[row['fixture_id']]=box['source_digest']
    assert len(ep['training_box_pins'])==ep['training_games']
    assert all(observed_box_pins.get(x['fixture_id'])==x['source_sha256'] for x in ep['training_box_pins'])
    for side in ('home','away'):
        assert len(ep['history_fixture_ids'][side])==ep['history_games'][side]
        assert set(ep['history_fixture_ids'][side])<=set(observed_box_pins)
        assert ep['history_games'][side]>=6,'REAL_HISTORY_LESS_THAN_SIX'
        assert ep['registered_minute_coverage'][side]>=.85
        for rotations in (ep['historical_expected_minutes'],ep['expected_minutes']):
            values=rotations[side]
            assert set(values)<=set(reg['teams'][side]['players'])
            assert sum(v>0 for v in values.values())>=6
            assert all(math.isfinite(v) and 0<=v<=40+1e-8 for v in values.values())
            assert abs(sum(values.values())-200)<=1e-7
        assert math.isclose(sum(prediction['quarters'][side]),prediction[side],abs_tol=1e-7)
        assert math.isclose(sum(prediction['halves'][side]),prediction[side],abs_tol=1e-7)
        for i in (0,1):
            assert math.isclose(sum(prediction['quarters'][side][2*i:2*i+2]),prediction['halves'][side][i],abs_tol=1e-7)
    paired=ep['paired_qmc_scores']
    assert paired['seed']==prediction['qmc']['seed']
    assert math.isclose(prediction['home']+prediction['away'],prediction['total'],abs_tol=1e-7)
    for k in ('home','away','total'):
        assert math.isclose(paired['S1_historical_rotation'][k]-paired['S0_team_control'][k],paired['delta_historical'][k],abs_tol=1e-7)
    if require_out:
        assert packet['official_report_verified_count']>0,'NO_REAL_OFFICIAL_REPORT'
        assert ep.get('participation_changes_primary') is True,'REAL_OFFICIAL_OUT_NOT_APPLIED'
        joint=ep['official_out_joint']
        assert any(joint['excluded_player_ids'].values())
        for side,ids in joint['excluded_player_ids'].items():
            for pid in ids:
                assert ep['historical_expected_minutes'][side].get(pid,0)>0
                assert ep['expected_minutes'][side].get(pid,0)==0
        for k in ('home','away','total'):
            assert math.isclose(paired['S2_official_out_rotation'][k],prediction[k],abs_tol=1e-7)
            assert math.isclose(paired['S2_official_out_rotation'][k]-paired['S1_historical_rotation'][k],paired['delta_injury'][k],abs_tol=1e-7)
            assert math.isclose(paired['delta_total'][k],paired['delta_historical'][k]+paired['delta_injury'][k],abs_tol=1e-7)
    else:
        assert ep.get('participation_changes_primary') is False
        assert paired['S2_official_out_rotation'] is None
        for k in ('home','away','total'):
            assert math.isclose(paired['S1_historical_rotation'][k],prediction[k],abs_tol=1e-7)
    print('REAL_BOX_S0_S1_S2_PASS' if require_out else 'REAL_BOX_S0_S1_PASS_S2_NOT_REQUESTED')


def test_euro_resilience_retry_after_survives_restart(tmp_path,monkeypatch):
    import time
    from hybrid_engine import europe_injury_public_sources as src
    now=int(time.time());calls=[]
    ctx=dict(league='EUROLEAGUE',fixture_id='target',fixture_start_utc=now+10000,
        home=dict(official_name='Anadolu Efes Istanbul'),away=dict(official_name='Valencia Basket'))
    def requester(url,**kwargs):
        calls.append(url)
        if 'euroleaguebasketball.net' in url:
            return dict(status='SOURCE_RATE_LIMITED',http_status=429,retry_after='7200')
        if url.endswith('/robots.txt'):
            return dict(status='RECEIVED',body=b'User-agent: *\nAllow: /',http_status=200)
        return dict(status='RECEIVED',body=b'<html><body>No reports</body></html>',http_status=200)
    monkeypatch.setattr(src,'request',requester)
    a=LiveDataAgent(tmp_path/'backoff',clock=lambda:now)
    first=a.collect_euro_participation(ctx)
    assert first['source']=='OFFICIAL_LEAGUE' and first['http_status']==429
    assert first['host_retry_after_utc']==now+7200
    assert first['next_attempt_utc']==now+7200
    assert len(calls)==1 and calls[0].endswith('/robots.txt')
    b=LiveDataAgent(a.root,clock=lambda:now+301)
    next_report=b.collect_euro_participation(ctx)
    assert next_report['source']!='OFFICIAL_LEAGUE'
    assert not any('euroleaguebasketball.net' in u for u in calls[1:])
    assert next_report['next_attempt_utc']==now+301+900


def test_euro_resilience_card_and_match_article_binding():
    import base64,hashlib,time
    from datetime import datetime,timezone
    from hybrid_engine import europe_injury_public_sources as src
    now=int(time.time())
    ctx=dict(league='EUROLEAGUE',season='2026/2027',fixture_id='new-test',
        fixture_start_utc=now+3600,home_team_id='IST',away_team_id='PAM',
        home=dict(official_name='Anadolu Efes Istanbul'),away=dict(official_name='Valencia Basket'),native_round=15)
    reg=dict(league='EuroLeague',season=ctx['season'],fixture_id=ctx['fixture_id'],teams={
        'home':dict(team_id='IST',players=['P1'],player_names={'P1':'Bruno Fernando'},observed_at_utc=now-2,ingested_at_utc=now-1),
        'away':dict(team_id='PAM',players=['P2'],player_names={'P2':'Nate Reuvers'},observed_at_utc=now-2,ingested_at_utc=now-1)})
    specs={x['name']:x for x in src.participation_sources(ctx)}
    def receipt(spec,raw):
        return dict(source=spec['name'],kind=spec['kind'],url=spec['url'],status='SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY',
            http_status=200,observed_at_utc=now-2,ingested_at_utc=now-1,incomplete_html=False,
            document_sha256=hashlib.sha256(raw).hexdigest(),participation_body_b64=base64.b64encode(raw).decode())
    cards=b'<div><span>EUROLEAGUE</span><span>Oynamayacak</span><span>BF</span><span>Bruno Fernando</span><span>Anadolu Efes</span><span>SAKATLIK / BILGI</span></div>'
    b=receipt(specs['BASKETLOGY'],cards)
    packet=src.bind_participation(ctx,reg,[b],now)
    assert len(packet['source_rows'])==1 and packet['source_rows'][0]['player_id']=='P1'
    assert not packet['players'][0]['official_match_out_candidate']
    spec=specs['euroleague_anadolu_efes_istanbul']
    from urllib.parse import urlsplit
    root='https://'+urlsplit(spec['url']).hostname
    url=root+'/tr/news/test-round-15-valencia'
    raw=f'<a href="{url}">Valencia Basket Round 15</a>'.encode()
    index=receipt(spec,raw)
    pub=datetime.fromtimestamp(now-60,timezone.utc).isoformat()
    article=f'<html><head><meta property="article:published_time" content="{pub}"></head><body><article><h1>Round 15 preview</h1><p>Bruno Fernando will not play against Valencia Basket.</p></article></body></html>'.encode()
    nested=receipt(dict(spec,url=url),article)
    index.update(article_fixture_id=ctx['fixture_id'],participation_articles=[nested])
    result=src.bind_participation(ctx,reg,[b,index],now)
    assert any(r['source_scope']=='OFFICIAL_CLUB_MATCH_OUT_REPORTED' for r in result['source_rows'])
    assert next(p for p in result['players'] if p['player_id']=='P1')['official_match_out_candidate']
    # Copied reports or stale/incorrect fixture scope cannot activate a primary.
    index['article_fixture_id']='wrong'
    refused=src.bind_participation(ctx,reg,[b,index],now)
    assert not any(p['official_match_out_candidate'] for p in refused['players'])


def test_euro_resilience_joint_official_out_opt_in():
    from types import SimpleNamespace
    from copy import deepcopy
    import numpy as np
    from core.team_identity import digest
    from hybrid_engine.boxes import checked_stats
    from hybrid_engine.europe_player_shadow import candidate
    from tests.test_hybrid_models import synthetic_cohort
    rows=[v[0] for v in synthetic_cohort(8)]
    now=rows[-1]['fixture_start_utc']+86400
    target=dict(league='EuroLeague',season='SYNTHETIC',fixture_id='target',
        home_team_id='A',away_team_id='B',fixture_start_utc=now+3600)
    for i,row in enumerate(rows):
        row['league']='EuroLeague';box=row['box'];box['players']=[]
        for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id'):box[k]=row[k]
        box['source_digest']=digest(box['source'])
        for side,stats in box['teams'].items():
            box['teams'][side]=checked_stats(stats);points=stats['points']
            row['periods'][side]=[points//4]*3+[points-3*(points//4)]
            team=row[side+'_team_id']
            for j,m in enumerate([35+i%3,32-i%3,30,28,25,20,17,13]):
                box['players'].append(dict(side=side,team_id=team,player_id=team+str(j),
                    seconds_played=m*60,data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP'))
    registration=dict(league=target['league'],season=target['season'],fixture_id=target['fixture_id'],
        scope='SEASON_REGISTRATION_NOT_MATCH_AVAILABILITY',
        teams={s:dict(team_id=target[s+'_team_id'],players=[target[s+'_team_id']+str(j) for j in range(8)],
            observed_at_utc=now-2,ingested_at_utc=now-1) for s in ('home','away')})
    cut=SimpleNamespace(target=target,cutoff_utc=now,history=rows)
    packet=dict(target,asof_utc=now,native_round=15,actual_participation_verified=False,availability_probability=None,
        model_input='CONDITIONAL_SENSITIVITY_ONLY',status='REPORTS_BOUND_CONDITIONAL_ONLY',source_rows=[],players=[])
    for pid in ('A0','A1'):
        row=dict(target,side='home',team_id='A',player_id=pid,source='OFFICIAL_LEAGUE',priority=0,
            source_kind='OFFICIAL_LEAGUE',source_http_status=200,
            source_url='https://www.euroleaguebasketball.net/en/euroleague/injury-report/',
            source_round=15,source_scope='ROUND_REPORT_MATCHED_NOT_LINEUP',source_published_at_utc=now-60,
            source_document_sha256='b'*64,reported_status='OUT',observed_at_utc=now-2,ingested_at_utc=now-1,
            actual_participation_verified=False,availability_probability=None)
        packet['source_rows'].append(row)
        packet['players'].append(dict(side='home',team_id='A',player_id=pid,player_name=pid,
            resolved_status='OUT',reported_absence_candidate=True,official_match_out_candidate=True,
            actual_participation_verified=False,availability_probability=None,evidence_sha256=digest([row])))
    baseline=candidate(cut,registration)
    shadow=candidate(cut,registration,packet)
    assert shadow['official_out_status']=='OFFICIAL_OUT_JOINT_SHADOW_READY'
    assert not shadow['participation_changes_primary'] and shadow['player_model']==baseline['player_model']
    selected=candidate(cut,registration,packet,allow_official_out=True)
    assert selected['participation_changes_primary']
    assert selected['official_out_joint']['excluded_player_ids']['home']==['A0','A1']
    # Zero-minute identities remain present for the OUT audit; they must not
    # consume any of the 200 regulation minutes.
    assert all(selected['expected_minutes']['home'][pid]==0. for pid in ('A0','A1'))
    assert all(abs(sum(x.values())-200)<1e-7 and max(x.values())<=40+1e-8 for x in selected['expected_minutes'].values())
    for side in ('home','away'):
        assert np.isclose(selected['player_delta'][side],
            selected['player_model'][side]-selected['team_control'][side])
    assert selected['official_out_joint']['valid_until_utc']==now-2+1800
    tampered=deepcopy(packet)
    tampered['source_rows'][0]['source_http_status']=403
    tampered['players'][0]['evidence_sha256']=digest([tampered['source_rows'][0]])
    held=candidate(cut,registration,tampered,allow_official_out=True)
    assert held['expected_minutes']['home']['A0']>0.
