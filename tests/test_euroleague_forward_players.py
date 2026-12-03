import time
from unittest.mock import patch
import numpy as np
import pytest
from hybrid_engine.euroleague_forward_players import (fit_bias,score_candidates,paired_metrics,summary,
    EuroLeagueForwardPlayers,policy_pin)
from tests.test_data_agent_live import test_euro_participation_rotation_condition_and_fail_closed_fallback
from tests.test_data_agent_live import test_euro_resilience_joint_official_out_opt_in


def base():
    return summary(np.full((4,2),20.))


def player():
    return dict(paired_score_models=dict(S0_team_control=dict(home=80.,away=80.),
        S1_historical_rotation=dict(home=82.,away=79.),S2_official_out_rotation=None))


def test_s1_signed_delta_once_original_immutable_and_s2_gate():
    q=base();p=player()
    result=score_candidates(q,p)
    assert result['S1']['home']==82. and result['S1']['away']==79.
    assert q['home']==80. and set(result)=={'S0','S1'}
    p['paired_score_models']['S2_official_out_rotation']=dict(home=78.,away=81.)
    with pytest.raises(ValueError,match='S2_GATE'):score_candidates(q,p)
    p.update(official_out_status='OFFICIAL_OUT_JOINT_SHADOW_READY',verified_report_gate_required=True,
        participation_changes_primary=False,official_out_joint=dict(evidence=[{'synthetic':True}]))
    result=score_candidates(q,p)
    assert result['S2']['home']==78. and result['S2']['away']==81.
    assert result['S1']['home']==82.


def test_bias_uses_only_available_past_labels_and_caps():
    cutoff=2_000_000
    rows=[dict(fixture_id=str(i),prediction_utc=cutoff-(i+1)*86400-30,
        tipoff_utc=cutoff-(i+1)*86400,label_available_utc=cutoff-(i+1)*86400+10,
        prediction=[70,90],actual=[100,60]) for i in range(6)]
    rows.append(dict(rows[0],fixture_id='future-label',label_available_utc=cutoff+1))
    rows.append(dict(rows[1],fixture_id='target'))
    r=fit_bias(rows,cutoff,'target')
    assert r['n']==6 and r['applied'] and r['correction']==[2.,-2.]
    assert 'future-label' not in r['fit_ids'] and 'target' not in r['fit_ids']
    assert fit_bias(rows[:5],cutoff,'target')['applied'] is False


def test_metrics_same_matched_fixture_no_empty_success():
    row=dict(score_candidates(base(),player()),actual_quarters=np.tile([21.,19.],(4,1)).tolist())
    r=paired_metrics([row],('S0','S1'))
    assert r['S0']['team']['mae']==4. and r['S1']['team']['mae']==2.5
    assert r['S0']['n']==r['S1']['n']==1
    assert paired_metrics([],('S0','S1'))=={'S0':{'n':0},'S1':{'n':0}}


def test_no_original_no_source_or_paid_request(tmp_path):
    from hybrid_engine.europe_prematch import AutomaticEuropeanService
    def forbidden(*args):pytest.fail('unexpected native or market access')
    s=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',forbidden)
    w=EuroLeagueForwardPlayers(s,tmp_path/'forward')
    with patch.object(w.agent,'fetch',side_effect=forbidden):
        r=w.tick()
    assert r['status']=='NO_ELIGIBLE_ORIGINAL' and r['native_requests']==r['market_api_requests']==0
    assert not list(w.records.glob('*.json'))
    assert w.report()['original_settled']==0


def test_candidate_record_is_append_only_and_after_window_rejected(tmp_path):
    from hybrid_engine.europe_prematch import AutomaticEuropeanService
    s=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',lambda *x:None)
    w=EuroLeagueForwardPlayers(s,tmp_path/'forward')
    now=int(time.time());t=dict(fixture_id='a'*64,fixture_start_utc=now+3600)
    original=dict(version='model',prediction='protected')
    assert w._store('S1',t,original,now,score_candidates(base(),player()),player(),{},dict(raw='synthetic'))
    path=w.records/('S1-'+t['fixture_id']+'.json');before=path.read_bytes()
    assert not w._store('S1',t,original,now,{},player(),{},dict(raw='changed'))
    assert w._read(path)['original_sha256']
    assert path.read_bytes()==before
    with pytest.raises(ValueError,match='WINDOW_CLOSED'):
        w._store('S1',dict(t,fixture_id='b'*64,fixture_start_utc=now+300),original,now,{},player(),{},dict(raw='synthetic'))



def test_real_worker_builds_rotation_from_native_synthetic_receipts(tmp_path):
    """Exercise full native -> pinned box -> fitted player -> separate record."""
    import asyncio
    from datetime import datetime,timezone
    from tests.test_europe_integration import Source
    from tests.test_season_archive_audit import NOW
    from tests.test_europe_prematch import START
    from hybrid_engine.europe_models import prepare,season_url
    from hybrid_engine.europe_prematch import AutomaticEuropeanService,candidates
    from hybrid_engine.data_agent_live import PER_CYCLE

    async def run():
        now=[NOW]
        with patch('time.time',side_effect=lambda:now[0]):
            source=Source('EUROLEAGUE',lambda:now[0])
            for g in source.raw['data']:
                if not g['played']:g['utcDate']=datetime.fromtimestamp(START,timezone.utc).isoformat()
            prepare(tmp_path/'models','EUROLEAGUE',2026,source('EUROLEAGUE_LIVE',season_url('EUROLEAGUE',2026)))
            s=AutomaticEuropeanService('EUROLEAGUE',tmp_path/'games',tmp_path/'models',source)
            now[0]=START-3600
            t=candidates(s,now[0])['selected'][0]
            r=await s.analyze('EUROLEAGUE',t['day'],t['home'],t['away'])
            assert r['status']=='EUROPE_HYBRID_OK',r
            old={p:p.read_bytes() for p in s.registry.root.glob('*.json')}
            worker=EuroLeagueForwardPlayers(s,tmp_path/'forward')
            def native(provider,url):
                assert provider=='EUROLEAGUE_LIVE'
                if url.endswith('/people'):
                    code=url.split('/')[-2]
                    doc=[dict(type='J',person=dict(code=code+str(j),name='Player '+str(j)),
                        club=dict(code=code),season=dict(code='E2026')) for j in range(8)]
                    return source.receipt(url,doc)
                if url.endswith('/stats'):
                    number=int(url.split('/')[-2])
                    g=next(g for g in source.raw['data'] if g['gameCode']==number)
                    doc={}
                    for side in ('local','road'):
                        code=g[side]['club']['code'];points=g[side]['score'];made=points//2;ft=points%2
                        doc[side]=dict(total=dict(fieldGoalsMade2=made,fieldGoalsAttempted2=made+10,
                            fieldGoalsMade3=0,fieldGoalsAttempted3=15,freeThrowsMade=ft,
                            freeThrowsAttempted=ft+2,offensiveRebounds=7,defensiveRebounds=20,
                            turnovers=10,foulsCommited=18,points=points),
                            players=[dict(player=dict(club=dict(code=code),season=dict(code='E2026'),
                                person=dict(code=code+str(j))),stats=dict(timePlayed=m*60,points=0))
                                for j,m in enumerate([35,32,30,28,25,20,17,13])])
                    return source.receipt(url,doc)
                return source(provider,url)
            worker.agent.fetcher=native;worker.agent.clock=lambda:now[0]
            with patch.object(worker.agent,'collect_euro_participation',return_value={'status':'SOURCE_ACCESS_DENIED','http_status':403}):
                first=worker.tick()
                assert first['status']=='ABSTAIN',first
                assert first['native_requests']<=PER_CYCLE and first['market_api_requests']==0
                assert not list(worker.records.glob('*.json'))
                now[0]+=301
                second=worker.tick()
                assert second['status']=='CANDIDATE_READY',second
                assert second['new_candidates']==['S1'],second
                assert second['native_requests']<=PER_CYCLE and second['market_api_requests']==0
                assert all(abs(x-200.)<1e-7 for x in second['rotation_minutes'].values())
                assert second['history_games']=={'home':6,'away':6}
                assert 'S2' not in second['scenarios']
                assert second['bias']['status']=='INSUFFICIENT_PAST_LABELS'
                assert all(p.read_bytes()==v for p,v in old.items())
                assert worker.report()['registered_candidates']==1
                assert worker.report()['paired']['historical']['S1']['n']==0
    asyncio.run(run())
