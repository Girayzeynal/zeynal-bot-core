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
    result=candidate(cut,registration,packet)
    assert result['expected_minutes']==baseline['expected_minutes']
    assert result['player_model']==baseline['player_model']
    case=result['participation_scenarios'][0]
    assert case['status']=='CONDITIONAL_ONLY' and case['expected_minutes']['A0']==0
    assert abs(sum(case['expected_minutes'].values())-200)<1e-7
    assert max(case['expected_minutes'].values())<=40+1e-8
    assert np.isfinite(list(case['score_delta_from_selected'].values())).all()
    assert case['availability_probability'] is None and not case['primary_changed']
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
