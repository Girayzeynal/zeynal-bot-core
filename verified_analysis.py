"""Shared NBA/EuroLeague score analysis from current, pinned native sources."""
import asyncio
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict,replace
from datetime import datetime,timedelta,timezone
import hashlib
import html
import json
import math
import os
import platform
import re
import sqlite3
from pathlib import Path
from statistics import mean,pstdev
import time
from zoneinfo import ZoneInfo

from core.team_identity import digest
from core.league_identity import resolve_league
from live_analysis_ledger import LiveAnalysisLedger
from prematch_monte_carlo import PrematchMonteCarloEngine,PrematchSimulationInput
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog
from universal_analysis import UniversalAnalyzeService,render_preflight,require_fresh_source
from verified_history import checked_fetch,nba_history
from providers.season_participants import ParticipantSourceError


IST=ZoneInfo('Europe/Istanbul')
MODEL_VERSION='INTEGRATED_SCORE_BAYES_TEMPO_PLAYER_MC_RQMC_V5'
MODEL_DIGEST=digest({f:hashlib.sha256(Path(__file__).with_name(f).read_bytes()).hexdigest()
    for f in ('verified_analysis.py','verified_history.py','prematch_monte_carlo.py','historical_research.py')})
MODEL_DIGEST=digest({'core':MODEL_DIGEST,**{f:hashlib.sha256((Path(__file__).parent/f).read_bytes()).hexdigest() for f in ('hybrid_engine/models.py','hybrid_engine/data.py','hybrid_engine/distributions.py','hybrid_engine/intervals.py','hybrid_engine/observed_markets.py','hybrid_engine/production_markets.py','hybrid_engine/production_calibration.py','hybrid_engine/causal_probability_trial.py','hybrid_engine/adaptive_learning.py','hybrid_engine/overtime_rate.py','hybrid_engine/availability_status_prior.py','hybrid_engine/integrated_possession.py','hybrid_engine/integrated_player.py','hybrid_engine/europe_player_shadow.py','hybrid_engine/europe_injury_public_sources.py','hybrid_engine/data_agent_live.py','hybrid_engine/player_minutes.py','hybrid_engine/player_inputs.py','hybrid_engine/rotation_efficiency.py','hybrid_engine/conditional_rotation.py','hybrid_engine/player_box_pilot.py','hybrid_engine/current_roster.py','hybrid_engine/possession.py','hybrid_engine/boxes.py','projection_integrity.py')}})
_receipts=ContextVar('analysis_receipts',default=None)


def source_key(pin):
    return (pin.get('source_url',pin.get('url')),pin.get('document_sha256'),pin.get('observed_at_utc'),pin.get('ingested_at_utc'))


def unique_pins(pins):
    return sorted({digest(p):p for p in pins}.values(),key=digest)


# V5-only archived source admission. Keep verified_history.py byte-for-byte
# unchanged because the original prepared Bayesian model pins that file.
def _validated_summary(r,e,team_id,year):
    pid=e['id']
    h=deepcopy(r['document']['header']);c=h['competitions'][0]
    if h['id']!=pid or c['id']!=pid or c['date']!=e['date']:
        raise ParticipantSourceError('NBA_HISTORY_SUMMARY_FIXTURE_CONFLICT')
    # Native summary linescores may contain displayValue without value.
    # Bind every derived integer to the original pinned receipt.
    for t in c['competitors']:
        for part in t.get('linescores',[]):
            text=part.get('displayValue')
            if 'value' not in part:
                if type(text) is not str or not text.isascii() or not text.isdigit():
                    raise ParticipantSourceError('NBA_HISTORY_PERIOD_INVALID')
                part['value']=int(text)
    h['date']=c['date']
    b=archive_catalog({'events':[h]},provider='ESPN',season_start_year=year,
        observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'])
    g=b['payload']['fixtures'][0]
    if not g['completed'] or g['periods'] is None:raise ParticipantSourceError('NBA_HISTORY_PERIODS_OR_FINAL_MISSING')
    if team_id not in (g['home_team_id'],g['away_team_id']):raise ParticipantSourceError('NBA_HISTORY_TEAM_CONFLICT')
    # Summary and schedule must agree on teams and final scores.
    for side in ('home','away'):
        st=[t for t in e['competitions'][0]['competitors'] if t['homeAway']==side]
        if len(st)!=1 or st[0]['team']['id']!=g[side+'_team_id']:
            raise ParticipantSourceError('NBA_HISTORY_SUMMARY_TEAM_CONFLICT')
        score=st[0]['score'];value=score.get('value',score.get('displayValue')) if type(score) is dict else score
        if float(value)!=g['final_scores'][0 if side=='home' else 1]:raise ParticipantSourceError('NBA_HISTORY_SUMMARY_SCORE_CONFLICT')
    return g,b


def nba_history_with_archive(fetcher,team_id,year,cutoff,*,result_sink=None,historical_loader=None,historical_sink=None):
    url=f'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/schedule?season={year+1}&seasontype=2'
    schedule=checked_fetch(fetcher,'ESPN',url);d=schedule['document']
    if d['team']['id']!=team_id or d['season']['year']!=year+1 or d['season']['type']!=2:
        raise ParticipantSourceError('NBA_HISTORY_TEAM_OR_SEASON_CONFLICT')
    candidates=[]
    from datetime import datetime
    for e in d['events']:
        if e['season']['year']!=year+1 or e['seasonType']['type']!=2:raise ParticipantSourceError('NBA_HISTORY_SEASON_CONFLICT')
        c=e['competitions'][0];status=c['status']['type']
        if status.get('completed') is not True:continue
        start=datetime.fromisoformat(e['date'].replace('Z','+00:00'))
        if start.tzinfo is None:raise ParticipantSourceError('NBA_HISTORY_UTC_REQUIRED')
        if start.timestamp()<cutoff:candidates.append(e)
    rows=[];pins=[{k:v for k,v in schedule.items() if k!='document'}]
    seen={}
    for e in sorted(candidates,key=lambda e:e['date'],reverse=True):
        if len(rows)>=10:break
        pid=e['id']
        if type(pid) is not str or not pid.isascii() or not pid.isdigit():raise ParticipantSourceError('NBA_HISTORY_ID_INVALID')
        u='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event='+pid
        r=None;archived=False
        if historical_loader is not None and historical_sink is not None:
            try:
                old=historical_loader(u,int(time.time()))
                if old is not None:
                    now=int(time.time())
                    if (old.get('status')!='DOCUMENT_RECEIVED' or old.get('http_status')!=200
                        or old.get('provider')!='ESPN' or old.get('source_url')!=u or old.get('transport_fallback')
                        or digest(old['document'])!=old.get('document_sha256')
                        or any(type(old.get(k)) is not int for k in ('observed_at_utc','ingested_at_utc'))
                        or not 0<old['observed_at_utc']<=old['ingested_at_utc']<=now
                        or now-old['observed_at_utc']>7*86400):
                        raise ParticipantSourceError('ARCHIVED_SUMMARY_PIN_OR_CLOCK')
                    g,b=_validated_summary(old,e,team_id,year)
                    if g['start_ts_utc']>=old['observed_at_utc']:
                        raise ParticipantSourceError('ARCHIVED_SUMMARY_NOT_POSTGAME')
                    r=old;archived=True
            except (ValueError,KeyError,TypeError,OSError,RuntimeError,AttributeError):r=None
        if r is None:
            r=checked_fetch(fetcher,'ESPN',u);g,b=_validated_summary(r,e,team_id,year)
        slot=(team_id,g['start_ts_utc'])
        identity={k:v for k,v in g.items() if k not in ('canonical_id','provider_fixture_ids')}
        if slot in seen:
            if seen[slot]!=identity:raise ParticipantSourceError('NBA_HISTORY_TEAM_START_CONFLICT')
            continue
        seen[slot]=identity;rows.append(g)
        if archived:
            historical_sink(r,b)
        else:
            pins.append({k:v for k,v in r.items() if k!='document'})
            if result_sink is not None:result_sink(b)
    return rows,pins


def project_scores(history,home_id,away_id,*,simulate=True):
    """Original FAZ13 formula retained for historical replay compatibility."""
    series={}
    for side,tid in [('home',home_id),('away',away_id)]:
        games=[g for g in history if tid in (g['home_team_id'],g['away_team_id'])]
        games=sorted(games,key=lambda g:(g['start_ts_utc'],g['canonical_id']))[-10:]
        if len(games)<6:raise ValueError('INSUFFICIENT_VERIFIED_HISTORY')
        pf=[g['periods']['home' if g['home_team_id']==tid else 'away'][:4] for g in games]
        pa=[g['periods']['away' if g['home_team_id']==tid else 'home'][:4] for g in games]
        series[side]=dict(n_games=len(games),game_ids=[g['canonical_id'] for g in games],
            provider_game_ids=[g['provider_fixture_ids'] for g in games],
            points_for=mean(sum(p) for p in pf),points_against=mean(sum(p) for p in pa),
            points_for_std=pstdev(sum(p) for p in pf),
            quarters_for=[mean(p[q] for p in pf) for q in range(4)],
            quarters_against=[mean(p[q] for p in pa) for q in range(4)])
    h=(series['home']['points_for']+series['away']['points_against'])/2
    a=(series['away']['points_for']+series['home']['points_against'])/2
    quarters={s:[(series[s]['quarters_for'][q]+series['away' if s=='home' else 'home']['quarters_against'][q])/2
        for q in range(4)] for s in ('home','away')}
    halves={s:[sum(quarters[s][:2]),sum(quarters[s][2:])] for s in ('home','away')}
    simulation=None
    if simulate and min(series[s]['points_for_std'] for s in series)>0:
        simulation=asdict(PrematchMonteCarloEngine().simulate(PrematchSimulationInput(
            home_mean=h,away_mean=a,home_std=series['home']['points_for_std'],away_std=series['away']['points_for_std'],
            score_correlation=0.0,shared_pace_std=0.0,simulations=10000,seed=20261108)))
    return dict(home=h,away=a,total=h+a,margin=h-a,home_handicap=-h+a,quarters=quarters,halves=halves,
        simulation=simulation,home_win_probability=None if simulation is None else simulation['home_regulation_win_probability']),series


def compare_observed_quotes(quotes, target, forecast, cutoff, full_scores=None):
    """One verified fixture, one set of joint paths; no quote changes score means."""
    from hybrid_engine.production_markets import compare_quotes
    return compare_quotes(quotes,target,forecast,cutoff,full_scores)


# Old reference stays callable with the original signature and sampler.
faz13_replay=project_scores


def joint_period_paths(means,history,*,posterior=None,budget=None):
    """Retrospective chronological reference residuals, not claimed live calibration.
    Draw the complete eight-dimensional score residual together to retain
    home/away and cross-period dependence; both methods sample the same law.
    """
    import numpy as np
    from hybrid_engine.distributions import Budget,Forecast
    from hybrid_engine.integrated_possession import uniforms
    budget=budget or Budget(seconds=5)
    budget.validate()
    rows=sorted(history,key=lambda g:(g['start_ts_utc'],g['canonical_id']))
    past=[];errors=[];observations=[]
    for g in rows:
        actual=np.asarray([g['periods'][k][:4] for k in ('home','away')],dtype=float).T
        if actual.shape!=(4,2) or not np.isfinite(actual).all() or (actual<0).any():continue
        observations.append(actual)
        try:
            prev,_=faz13_replay(past,g['home_team_id'],g['away_team_id'],simulate=False)
            errors.append(actual-np.asarray([prev['quarters'][k] for k in ('home','away')]).T)
        except ValueError:
            pass
        past.append(g)
    # A cold-start sample is an explicit transferred history law, not a
    # fixed tiny SD estimated from the final fitted score alone.
    use_errors=len(errors)>=2
    pool=np.asarray(errors if use_errors else observations,dtype=float)
    if len(pool)<2:raise ValueError('INSUFFICIENT_JOINT_PERIOD_HISTORY')
    pool=pool-pool.mean(axis=0)
    q=np.asarray(means,dtype=float)
    if q.shape!=(4,2) or not np.isfinite(q).all() or (q<0).any():raise ValueError('INVALID_JOINT_PERIOD_MEANS')
    # Regularise the empirical eight-dimensional covariance towards a
    # structured prior derived from the existing score posterior. This is
    # a convex covariance blend, not a second variance addition.
    from statistics import NormalDist
    empirical=np.cov(pool.reshape(len(pool),8),rowvar=False,ddof=1)
    if posterior is not None:
        team_cov=np.cov(posterior.samples.sum(axis=1),rowvar=False,ddof=1)
    else:
        team_cov=np.cov(pool.sum(axis=1),rowvar=False,ddof=1)
    prior=np.kron(np.eye(4),team_cov/4)
    weight=(len(pool)-1)/(len(pool)-1+8.)
    cov=weight*empirical+(1-weight)*prior
    eig,vec=np.linalg.eigh((cov+cov.T)/2)
    factor=vec@np.diag(np.sqrt(np.maximum(eig,0.)))
    result=[]
    normal=NormalDist()
    for method in ('MC','RQMC_HALTON'):
        u=np.clip(uniforms(budget.scenarios,budget.seed,method)[:,:8],1e-15,1-1e-15)
        z=np.fromiter((normal.inv_cdf(float(x)) for x in u.flat),dtype=float).reshape(u.shape)
        paths=np.rint(np.maximum(q+(z@factor.T).reshape(-1,4,2),0)).astype(np.int32)
        f=Forecast('INTEGRATED_JOINT_PERIOD_V3',paths.mean(axis=0),samples=paths,
            metadata=dict(method=method,seed=budget.seed,scenarios=len(paths),
                residual_games=len(pool),chronological_reference_errors=use_errors,
                distribution='REGULARIZED_JOINT_PERIOD_GAUSSIAN',covariance_weight=weight,
                correlation_assumption=float(np.corrcoef(paths.sum(axis=1).T)[0,1]) if np.all(paths.sum(axis=1).std(axis=0)>0) else None,
                uncertainty_scope='TRANSFERRED_RETROSPECTIVE_REFERENCE_NOT_CALIBRATED',
                calibration_status='NOT_CALIBRATED'))
        result.append(f)
    return tuple(result)


def overtime_paths(forecast,history,league):
    """Only tied regulation scenarios can enter OT. Empirical observed OT
    increments are used when available, never actual target scores.
    No OT probability is fabricated when no terminating historical law exists.
    """
    import numpy as np
    from hybrid_engine.integrated_possession import uniforms
    pool=[]
    for row in history:
        h,a=(row['periods'][s] for s in ('home','away'))
        if len(h)==len(a)>4 and sum(h[:4])==sum(a[:4]):
            pool.extend(zip(h[4:],a[4:]))
    if not pool or not any(h!=a for h,a in pool):
        # Structural fallback: 5-minute point-count model conditioned on
        # predicted regulation rates. It is not an empirically fitted OT law.
        from hybrid_engine.overtime_rate import rate_paths
        return rate_paths(forecast,history,league,observed_periods=len(pool))
    pool=np.asarray(pool,dtype=np.int32)
    scores=forecast.samples.sum(axis=1).copy()
    tied=scores[:,0]==scores[:,1]
    initial=int(tied.sum())
    # Each repetition uses the same empirical transition law in MC and RQMC,
    # with an independent seed per round. Never convert an unresolved tie
    # into a forced winner.
    for round_index in range(32):
        if not tied.any():break
        u=uniforms(len(scores),forecast.metadata['seed']+round_index+100,forecast.metadata['method'])[:,8+round_index%4]
        scores[tied]+=pool[np.minimum((u[tied]*len(pool)).astype(int),len(pool)-1)]
        tied=scores[:,0]==scores[:,1]
    if tied.any():return None,dict(status='OT_UNRESOLVED_PATHS',unresolved=int(tied.sum()))
    return scores,dict(status='EMPIRICAL_OT_NOT_CALIBRATED',observed_periods=len(pool),
        entered_overtime=initial,home_win_probability=float(np.mean(scores[:,0]>scores[:,1])),
        away_win_probability=float(np.mean(scores[:,0]<scores[:,1])),
        home=float(scores[:,0].mean()),away=float(scores[:,1].mean()),total=float(scores.sum(axis=1).mean()))


def adaptive_period_bias(records,target,cutoff,model_digest):
    from hybrid_engine.production_calibration import bias_review
    return bias_review(records,target,cutoff,model_digest)


def replay_euro_participation(packet,ctx,target,registration,cutoff):
    """Re-derive semantic rows and receipt hashes from archived raw bytes.
    A flag or hash-shaped string alone never authorizes the primary model.
    The raw receipts remain in the agent archive; only pins/rows reach the ledger.
    """
    from hybrid_engine.europe_injury_public_sources import bind_participation
    if not isinstance(packet,dict) or not isinstance(ctx,dict) or not registration:
        raise ValueError('EURO_PARTICIPATION_WITNESS_MISSING')
    if (str(ctx.get('league','')).upper()!=str(target.get('league','')).upper()
        or any(ctx.get(k)!=target[k] for k in ('season','fixture_id','fixture_start_utc','home_team_id','away_team_id'))
        or not 0<cutoff<target['fixture_start_utc']):
        raise ValueError('EURO_PARTICIPATION_CONTEXT_REFUSED')
    raw=packet.get('raw_receipts')
    pins=packet.get('archive_receipt_pins')
    if not isinstance(raw,list) or not isinstance(pins,list) or any(not isinstance(r,dict) for r in raw):
        raise ValueError('EURO_PARTICIPATION_WITNESS_MISSING')
    if sorted({digest(r) for r in raw})!=pins:
        raise ValueError('EURO_PARTICIPATION_RECEIPT_SHA_MISMATCH')
    rebuilt=bind_participation(ctx,registration,raw,cutoff)
    claimed={k:v for k,v in packet.items() if k!='raw_receipts'}
    if digest(rebuilt)!=digest(claimed):
        raise ValueError('EURO_PARTICIPATION_REPLAY_MISMATCH')
    return rebuilt


def euro_out_evidence_unchanged(applied,latest):
    """All admitted OUT reports must still match, not merely be unexpired."""
    if not isinstance(latest,dict):return False
    joint=applied.get('official_out_joint') or {}
    if not joint.get('evidence'):return False
    players={(p.get('side'),p.get('player_id')):p for p in latest.get('players',[]) if isinstance(p,dict)}
    for evidence in joint['evidence']:
        item=players.get((evidence['side'],evidence['player_id']))
        if (not item or item.get('resolved_status')!='OUT' or item.get('official_report_verified') is not True
            or item.get('official_match_out_candidate') is not True
            or item.get('evidence_sha256')!=evidence['evidence_sha256']):
            return False
    # A newly admitted absence of another player also invalidates the old
    # joint rotation. Recompute only on a new cut, not this frozen forecast.
    old_ids={(e['side'],e['player_id']) for e in joint['evidence']}
    old_candidates={(p['side'],p['player_id']) for p in (applied.get('participation') or {}).get('players',[])
        if p.get('resolved_status')=='OUT' and p.get('official_report_verified') is True and p.get('official_match_out_candidate') is True}
    new_candidates={(p['side'],p['player_id']) for p in players.values()
        if p.get('resolved_status')=='OUT' and p.get('official_report_verified') is True and p.get('official_match_out_candidate') is True}
    return old_ids<=new_candidates and new_candidates==old_candidates


def project_live_scores(history,home_id,away_id,catalogs,target,cutoff,quotes=(),box_receipts=(),player_directory=None,historical_records=(),rotation_inputs=None,euro_registration=None,euro_participation=None,euro_official_out_enabled=False,euro_participation_context=None):
    """One live score path: verified team posterior, then shared MC/RQMC.
    No external LLM, arbitrary tempo multiplier or unsigned player boost.
    """
    from historical_research import historical_rows
    from hybrid_engine.data import STRICT,Abstain,available_at,feature_cut
    from hybrid_engine.models import HierarchicalStrength
    from hybrid_engine.intervals import prediction_intervals
    from hybrid_engine.integrated_possession import hierarchical_pace_scores
    from hybrid_engine.boxes import normalize_box,url_for
    from projection_integrity import assert_projection
    import numpy as np

    # Reject later and target rows even on the point-only fallback path.
    history=[g for g in history if g['start_ts_utc']<cutoff and g['canonical_id']!=target['fixture_id']]
    baseline,series=project_scores(history,home_id,away_id,simulate=False)
    missing=['pace','injuries','lineups','rotation','player_impact','overtime','coach','live_state','adaptive_bias']
    components=dict(baseline={k:baseline[k] for k in ('home','away','total')},
        team_model='FAZ13_POINT_FALLBACK',player_effect='NOT_APPLIED',tempo_effect='NOT_APPLIED')
    prediction=baseline
    nba_scenarios=None
    try:
        cohort=historical_rows([(c,c['sha256']) for c in catalogs])
        # Collect only records actually received before this prediction, not future labels.
        cohort=[[row for row in versions if available_at(row,STRICT)<=cutoff and
            row['fixture_start_utc']<cutoff and row['fixture_id']!=target['fixture_id']]
            for versions in cohort]
        cohort=[versions for versions in cohort if versions]
        box_sources={r['source_url']:r for r in box_receipts if r.get('status')=='DOCUMENT_RECEIVED' and r.get('ingested_at_utc',cutoff+1)<=cutoff}
        accepted_boxes=0;rejected_boxes=0
        for versions in cohort:
            for row in versions:
                if not row.get('periods') or any(len(row['periods'][s])!=4 for s in ('home','away')):continue
                try:
                    receipt=box_sources.get(url_for(row))
                    if receipt is None:continue
                    row['box']=normalize_box(row,receipt);accepted_boxes+=1
                except (ValueError,KeyError,TypeError,AttributeError):rejected_boxes+=1
        components.update(box_rows_accepted=accepted_boxes,box_rows_rejected=rejected_boxes)
        cut=replace(feature_cut(cohort,target,mode=STRICT),cutoff_utc=cutoff)
        # Mathematical minimum, not an arbitrary live activation threshold.
        model=HierarchicalStrength(minimum_games=2).fit(list(cut.history),cutoff_utc=cutoff,mode=STRICT)
        qref=model.predict(cut,method='RQMC_HALTON',bounded_workspace=True)
        components['hierarchical_reference']=qref.summary()
        means=qref.quarter_means.copy()
        # A verified possession law supplies pace and efficiency as a single
        # alternative parameterization, not a multiplier on historical points.
        try:
            means,pace_info=hierarchical_pace_scores(cut)
            components['possession']=dict(prediction=dict(home=float(means[:,0].sum()),away=float(means[:,1].sum()),
                total=float(means.sum()),metadata=pace_info),active_for_primary_score=True,
                status='HIERARCHICAL_PACE_EFFICIENCY_SCORE_LOCATION_NOT_CALIBRATED')
            components['tempo_effect']='APPLIED_ONCE_AS_PACE_EFFICIENCY'
            missing.remove('pace')
        except (Abstain,ValueError,KeyError,TypeError) as exc:
            components['possession_reason']=str(exc) if isinstance(exc,Abstain) else 'INVALID_POSSESSION_INPUT'
        if (rotation_inputs is not None or player_directory) and (target['league']=='NBA' or euro_registration is None):
            try:
                from hybrid_engine.integrated_player import paired_player,rotation_score_delta
                player=None
                if rotation_inputs is not None:
                    try:
                        player=rotation_score_delta(cut,cohort,rotation_inputs)
                    except (Abstain,ValueError,KeyError,TypeError,OSError,np.linalg.LinAlgError) as exc:
                        components['native_rotation_fit_reason']=str(exc) if isinstance(exc,Abstain) else 'NATIVE_ROTATION_FIT_INVALID'
                        raise
                if player is None:
                    if target['league']=='NBA':raise Abstain('LEGACY_ARCHIVED_MINUTES_NO_P0_SAFETY_GATE')
                    player=paired_player(cut,cohort,Path(player_directory))
                    player['rotation_input_kind']='ARCHIVED_MINUTE_PRIOR'
                delta=np.asarray([player['player_delta'][k] for k in ('home','away')])
                # The two models were fitted on identical historical exposures;
                # apply their signed difference only once, not both forecasts.
                before=means.copy()
                if target['league']=='NBA':
                    if not player.get('participation_gate'):raise Abstain('NBA_PARTICIPATION_GATE_REQUIRED')
                    historic=np.asarray([player['historical_player_delta'][k] for k in ('home','away')])
                    conditional=np.asarray([player['conditional_delta'][k] for k in ('home','away')])
                    weights=before/before.sum(axis=0)
                    candidates={'S0':before.copy(),'S1':before+weights*historic,'S2':before+weights*conditional}
                    primary=player['primary_scenario']
                    if any(not np.isfinite(v).all() or (v<0).any() for v in candidates.values()):
                        raise Abstain('NBA_PAIRED_SCENARIO_INVALID')
                    if not np.allclose(candidates[primary],before+weights*delta,rtol=0,atol=1e-8):
                        raise ValueError('NBA_PAIRED_DELTA_DOUBLE_COUNT')
                    nba_scenarios=candidates
                means=means+means/means.sum(axis=0)*delta
                if (means<0).any() or not np.isfinite(means).all():
                    means=before;raise ValueError('PLAYER_ADJUSTED_SCORE_INVALID')
                components['player']=dict(player,active_for_primary_score=True,
                    primary_before=dict(zip(('home','away'),map(float,before.sum(axis=0)))),
                    primary_after=dict(zip(('home','away'),map(float,means.sum(axis=0)))),
                    status='PAIRED_SIGNED_DELTA_APPLIED_ONCE_UNCALIBRATED')
                components['player_effect']='APPLIED_PAIRED_SIGNED_DELTA'
                missing.remove('player_impact');missing.remove('rotation')
                if player.get('rotation_input_kind')=='VALIDATED_MINUTE_PRIOR' and not player.get('unresolved_player_ids'):
                    missing.remove('injuries')
                if player.get('rotation_input_kind') in ('CONDITIONAL_HISTORICAL_ANCHOR','HISTORICAL_STATUS_WEIGHTED_MINUTE_PRIOR'):
                    missing.append('unconditional_player_minutes')
            except (Abstain,ValueError,KeyError,TypeError,OSError,np.linalg.LinAlgError) as exc:
                components['player_reason']=str(exc) if isinstance(exc,Abstain) else 'PLAYER_WITNESS_OR_FIT_UNAVAILABLE'
        else:components['player_reason']='PLAYER_INPUT_DIRECTORY_NOT_CONFIGURED'
        # A season-registration/minute estimate is conditional, not a
        # confirmed lineup. When the isolated agent provides its evidence,
        # apply the paired player delta once BEFORE all score simulations.
        # Retain the unadjusted control on exactly the same random law.
        euro_player=None;control_means=None;injury_reference_means=None
        if euro_registration is not None and target['league'] in ('EuroLeague','EuroCup'):
            try:
                from hybrid_engine.europe_player_shadow import candidate
                replayed=None;replay_status='NO_PARTICIPATION_WITNESS'
                if euro_participation is not None:
                    try:
                        replayed=replay_euro_participation(euro_participation,euro_participation_context,target,euro_registration,cutoff)
                        replay_status='RAW_RECEIPTS_REPLAY_MATCHED' if replayed.get('archive_receipt_pins') else 'NO_FRESH_RAW_RECEIPTS'
                    except (ValueError,KeyError,TypeError,OSError,AttributeError,OverflowError):
                        replay_status='PARTICIPATION_RAW_REPLAY_REFUSED'
                out_opt_in=euro_official_out_enabled is True and bool(replayed and replayed.get('archive_receipt_pins'))
                candidate_player=candidate(cut,euro_registration,replayed,
                    allow_official_out=out_opt_in,require_verified_reports=True)
                candidate_player['participation_replay_status']=replay_status
                candidate_player['participation_archive_pins']=replayed.get('archive_receipt_pins',[]) if replayed else []
                delta=np.asarray([candidate_player['player_delta'][k] for k in ('home','away')],dtype=float)
                adjusted=means+means/means.sum(axis=0)*delta
                if not np.isfinite(adjusted).all() or np.any(adjusted<0):raise ValueError('EURO_PLAYER_ADJUSTED_SCORE_INVALID')
                if candidate_player.get('participation_changes_primary'):
                    historic_delta=np.asarray([candidate_player['historical_player_model'][k]-
                        candidate_player['team_control'][k] for k in ('home','away')],dtype=float)
                    injury_reference_means=means+means/means.sum(axis=0)*historic_delta
                    if not np.isfinite(injury_reference_means).all() or np.any(injury_reference_means<0):
                        # Neither select an invalid reference nor apply an uncheckable change.
                        injury_reference_means=None
                        raise ValueError('EURO_OUT_HISTORICAL_REFERENCE_INVALID')
                control_means=means.copy();means=adjusted
                euro_player=candidate_player
                components['player']=dict(euro_player,active_for_primary_score=True,
                    status='EURO_CONDITIONAL_MINUTE_PRIOR_APPLIED_NOT_CALIBRATED',
                    prediction=dict(euro_player['player_model']),
                    primary_before=dict(zip(('home','away'),map(float,control_means.sum(axis=0)))),
                    primary_after=dict(zip(('home','away'),map(float,means.sum(axis=0)))))
                components['player_effect']=('APPLIED_OFFICIAL_OUT_JOINT_EURO_PAIRED_DELTA'
                    if euro_player.get('participation_changes_primary') else 'APPLIED_CONDITIONAL_EURO_PAIRED_DELTA')
                missing=[x for x in missing if x not in ('player_impact','rotation')]
                missing.append('unconditional_player_minutes')
            except (Abstain,ValueError,KeyError,TypeError,ZeroDivisionError,np.linalg.LinAlgError) as exc:
                components['europe_player_shadow']=dict(status='UNAVAILABLE',reason=str(exc) if isinstance(exc,Abstain) else 'EURO_PLAYER_INPUT_OR_FIT_INVALID',active_for_primary_score=False)
        components['uncorrected_quarters']=means.tolist()
        from hybrid_engine.adaptive_learning import learn
        correction,cal=learn(historical_records,target,cutoff,MODEL_DIGEST)
        components['adaptive_bias']=cal
        if (cal['guard_passed'] and np.all(means+correction>=0) and (control_means is None or np.all(control_means+correction>=0))
            and (injury_reference_means is None or np.all(injury_reference_means+correction>=0))
            and (nba_scenarios is None or all(np.all(v+correction>=0) for v in nba_scenarios.values()))):
            means+=correction;missing.remove('adaptive_bias');cal['applied']=True
            if control_means is not None:control_means+=correction
            if injury_reference_means is not None:injury_reference_means+=correction
            if nba_scenarios is not None:nba_scenarios={k:v+correction for k,v in nba_scenarios.items()}
        elif cal['guard_passed']:
            cal['status']='BIAS_HELD_INVALID_TARGET_SCORE'
        mc,qmc=joint_period_paths(means,history,posterior=qref)
        components['period_dynamics']='JOINT_STOCHASTIC_QUARTER_PATHS'
        full_scores,ot=overtime_paths(qmc,history,target['league'])
        _,ot_mc=overtime_paths(mc,history,target['league'])
        if full_scores is not None:missing.remove('overtime')
        components['overtime']=ot
        components['overtime_mc']=ot_mc
        sm=qmc.summary(); mp=mc.probabilities(); qp=qmc.probabilities()
        bands=prediction_intervals(qmc)
        mc_bands=prediction_intervals(mc)
        h,a=sm['home'],sm['away']
        prediction=dict(home=h,away=a,total=h+a,margin=h-a,home_handicap=a-h,
            quarters={side:[q[i] for q in sm['quarters']] for i,side in enumerate(('home','away'))},
            halves={side:[q[i] for q in sm['halves']] for i,side in enumerate(('home','away'))},
            simulation=dict(simulations=len(mc.samples),seed=mc.metadata['seed'],
                home_regulation_win_probability=mp[0],regulation_tie_probability=mp[1],
                away_regulation_win_probability=mp[2],total_quantiles=mc_bands['markets']['TOTAL']),
            qmc=dict(simulations=len(qmc.samples),seed=qmc.metadata['seed'],
                home_regulation_win_probability=qp[0],regulation_tie_probability=qp[1],
                away_regulation_win_probability=qp[2]),
            home_win_probability=qp[0],winner=qp,intervals=bands,overtime=ot)
        from hybrid_engine.causal_probability_trial import forecast_candidate
        prediction['probability_candidate']=forecast_candidate(historical_records,target,cutoff,MODEL_VERSION,MODEL_DIGEST,qp)
        components.update(team_model='HIERARCHICAL_RIDGE_PACE_AND_RATING' if components.get('possession') else 'BAYES_TEAM_ATTACK_DEFENSE_V1',score_distribution=sm['model'],training_games=len(cut.history),
            training_scope='AVAILABLE_MATCH_HISTORY_NOT_NECESSARILY_FULL_LEAGUE',
            training_digest=model.training_digest,posterior_digest=model.artifact_digest,
            margin_sd=float(np.std(qmc.samples.sum(axis=1)[:,0]-qmc.samples.sum(axis=1)[:,1])),
            score_correlation=qmc.metadata['correlation_assumption'],
            mc_qmc_home_gap=abs(mp[0]-qp[0]))
        if nba_scenarios is not None:
            pp=components['player']; primary=pp['primary_scenario']
            scenarios={}
            for label,location in nba_scenarios.items():
                cm,cq=(mc,qmc) if label==primary else joint_period_paths(location,history,posterior=qref)
                if cm.metadata['seed']!=mc.metadata['seed'] or cq.metadata['seed']!=qmc.metadata['seed']:
                    raise ValueError('NBA_SCENARIO_SEED_MISMATCH')
                def summary(f):
                    z=f.summary()
                    return dict(home=z['home'],away=z['away'],total=z['home']+z['away'],
                        quarters={side:[v[i] for v in z['quarters']] for i,side in enumerate(('home','away'))},
                        halves={side:[v[i] for v in z['halves']] for i,side in enumerate(('home','away'))})
                scenarios[label]=dict(mc=summary(cm),qmc=summary(cq),
                    score_location=location.tolist(),seed=cq.metadata['seed'])
            s0,s1,s2=(scenarios[k]['qmc'] for k in ('S0','S1','S2'))
            components['nba_p0_scenarios']=dict(scenarios=scenarios,primary=primary,
                s2_conditional=not pp['participation_gate']['eligible'],gate=pp['participation_gate'],
                delta_historical={k:s1[k]-s0[k] for k in ('home','away','total')},
                delta_injury={k:s2[k]-s1[k] for k in ('home','away','total')},
                delta_total={k:s2[k]-s0[k] for k in ('home','away','total')},
                paired_same_seed=True,calibration_status='NOT_CALIBRATED',
                pdf_sha256=pp['source_review'].get('official_pdf_sha256'),
                extraction_sha256=pp['source_review'].get('official_extraction_receipt_sha256'),
                source_review_sha256=pp['source_review_sha256'],training_sha256=pp['training_sha256'],
                source_valid_until_utc=pp['source_valid_until_utc'])
        if euro_player is not None:
            _,control=joint_period_paths(control_means,history,posterior=qref)
            cs=control.summary()
            components['europe_player_shadow']=dict(euro_player,
                status='EURO_CONDITIONAL_PLAYER_SIMULATED_PRIMARY_NOT_CALIBRATED',
                active_for_primary_score=True,primary_unchanged=False,
                control_score=dict(home=cs['home'],away=cs['away'],total=cs['home']+cs['away']),
                control_quarters={s:[q[i] for q in cs['quarters']] for i,s in enumerate(('home','away'))},
                selected_score={k:prediction[k] for k in ('home','away','total')},
                selected_quarters=deepcopy(prediction['quarters']),
                paired_same_seed=True,automatic_production_promotion=False)
            ep=components['europe_player_shadow']
            s0=ep['control_score'];s1=ep['selected_score'];s2=None
            if control.metadata.get('seed')!=qmc.metadata.get('seed'):
                raise ValueError('EURO_QMC_CONTROL_SEED_MISMATCH')
            if injury_reference_means is not None:
                _,injury_reference=joint_period_paths(injury_reference_means,history,posterior=qref)
                if injury_reference.metadata.get('seed')!=qmc.metadata.get('seed'):
                    raise ValueError('EURO_QMC_INJURY_SEED_MISMATCH')
                ir=injury_reference.summary()
                before=dict(home=ir['home'],away=ir['away'],total=ir['home']+ir['away'])
                s1=before;s2=ep['selected_score']
                ep['injury_reference_score']=before
                ep['injury_qmc_delta']={k:prediction[k]-before[k] for k in before}
            ep['paired_qmc_scores']=dict(S0_team_control=s0,S1_historical_rotation=s1,S2_official_out_rotation=s2,
                delta_historical={k:s1[k]-s0[k] for k in s0},
                delta_injury={k:s2[k]-s1[k] for k in s0} if s2 is not None else None,
                delta_total={k:s2[k]-s0[k] for k in s0} if s2 is not None else None,
                seed=qmc.metadata.get('seed'))
        try:
            prediction['market']=compare_observed_quotes(quotes,target,qmc,cutoff,full_scores)
        except (ValueError,KeyError,TypeError):
            missing.append('market_quote_invalid')
    except (Abstain,np.linalg.LinAlgError) as exc:
        components['fallback_reason']=str(exc)
        missing.append('posterior_distribution')
    if not prediction.get('market'):
        missing.append('market')
    if not prediction.get('simulation'):missing.append('independent_period_dynamics')
    prediction['components']=components
    prediction['missing_data']=sorted(set(missing))
    assert_projection(prediction)
    return prediction,series


class VerifiedAnalyzeService:
    def __init__(self,ledger,fetcher=fetch_document,*,release_sha='UNKNOWN',ledger_factory=None,configuration_error=None,roster_reviewer=None,market_collector=None):
        self.ledger=ledger;self.transport=fetcher;self.release_sha=release_sha;self.cache={}
        self.calibration_archives=()
        self.euro_box_archive=None
        self.nba_summary_archive=None
        self.euro_registration_archive=None
        self.euro_participation_archive=None
        self.evidence_dir=None
        self.evidence_refs={}
        self.ledger_factory=ledger_factory
        self.configuration_error=configuration_error
        self.cache_sizes={}
        self.roster_reviewer=roster_reviewer
        self.market_collector=market_collector
        self.native_market_enabled=fetcher is fetch_document or market_collector is not None
        self.native_roster_enabled=fetcher is fetch_document or roster_reviewer is not None
        self.identity=UniversalAnalyzeService(fetcher=self.fetch)

    def fetch(self,provider,url):
        now=int(time.time())
        for key,value in list(self.cache.items()):
            if not 0<=now-value['observed_at_utc']<240:
                self.cache.pop(key,None);self.cache_sizes.pop(key,None)
        cached=self.cache.get((provider,url))
        if cached and 0<=now-cached['observed_at_utc']<240:r=deepcopy(cached)
        else:
            r=self.transport(provider,url)
            if r.get('status')=='DOCUMENT_RECEIVED':
                size=len(json.dumps(r['document']).encode())
                while self.cache and (len(self.cache)>=32 or sum(self.cache_sizes.values())+size>16*1024*1024):
                    oldest=min(self.cache,key=lambda k:self.cache[k]['observed_at_utc'])
                    self.cache.pop(oldest);self.cache_sizes.pop(oldest,None)
                if size<=16*1024*1024:
                    self.cache[(provider,url)]=deepcopy(r);self.cache_sizes[(provider,url)]=size
        receipts=_receipts.get()
        if receipts is not None and r.get('status')=='DOCUMENT_RECEIVED':
            receipts.append({k:v for k,v in r.items() if k!='document'})
            self._capture_source(r)
        return r

    def _capture_source(self,r):
        # Only the explicitly configured isolated evidence directory. Existing
        # ledgers and original documents are never rewritten. Evidence failure
        # remains visible as missing coverage, not a fabricated receipt.
        if self.evidence_dir is None:return
        try:
            from hybrid_engine.boxes import publish_json
            from hybrid_engine.data import local_path
            if (r.get('status')!='DOCUMENT_RECEIVED' or r.get('http_status')!=200
                or r.get('provider') not in ('ESPN','EUROLEAGUE_LIVE')
                or digest(r['document'])!=r.get('document_sha256')):return
            key=source_key(r);pin=digest(r);ref=dict(file='source-'+pin+'.json',sha256=pin)
            root=local_path(self.evidence_dir)
            root.mkdir(mode=0o700,parents=True,exist_ok=True)
            path=root/ref['file']
            if len((json.dumps(r,sort_keys=True,allow_nan=False)+'\n').encode())>4*1024*1024:return
            if not path.exists():publish_json(path,r)
            from hybrid_engine.prediction_audit import Assets
            if digest(Assets(root).read(ref))!=pin:return
            self.evidence_refs[key]=ref
            while len(self.evidence_refs)>512:self.evidence_refs.pop(next(iter(self.evidence_refs)))
            return ref
        except (ValueError,KeyError,TypeError,OSError,RuntimeError):return

    def _source_evidence(self,pins,history):
        refs={};historical={}
        for p in pins:
            key=source_key(p);ref=self.evidence_refs.get(key)
            if ref:refs[key]=ref
        for r in history:
            ref=self._capture_source(r)
            if ref:historical[source_key(r)]=ref
        return (list({x['sha256']:x for x in refs.values()}.values()),
                list({x['sha256']:x for x in historical.values()}.values()),
                sum(source_key(p) in refs for p in pins))

    def fresh_euro_registration(self,target):
        from hybrid_engine.europe_native_roster_source import endpoint,parse_native
        league=resolve_league(target['league']).code;season=target['season']
        teams={}
        for side in ('home','away'):
            club=target[side+'_team_id']
            url=endpoint(league,season,club)
            r=checked_fetch(self.fetch,'EUROLEAGUE_LIVE',url)
            body=json.dumps(r['document'],sort_keys=True,allow_nan=False).encode()
            parsed=parse_native(dict(status='RECEIVED',body=body,observed_at_utc=r['observed_at_utc']),
                                league,season,club,now=int(time.time()))
            if parsed['status']!='OFFICIAL_SEASON_REGISTRATION_OBSERVED' or parsed['mapped_player_ids']!=parsed['named_players']:
                raise ValueError('EURO_REGISTRATION_ID_COVERAGE')
            teams[side]=dict(team_id=club,players=sorted(p['player_id'] for p in parsed['registered_players']),
                player_names={p['player_id']:p['name'] for p in parsed['registered_players']},
                observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'],
                document_sha256=r['document_sha256'],receipt_sha256=digest(r),source_url=url)
        return dict(league=target['league'],season=season,fixture_id=target['fixture_id'],
                    teams=teams,scope='SEASON_REGISTRATION_NOT_MATCH_AVAILABILITY')

    async def list_nba_games(self,day):
        from nba_command import parse_espn_scoreboard,utc_dates_for_turkey_day
        games={}
        for date in utc_dates_for_turkey_day(day):
            u='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+date.replace('-','')+'&limit=1000'
            r=await asyncio.to_thread(checked_fetch,self.fetch,'ESPN',u)
            statuses={e['id']:e.get('status',{}).get('type',{}) for e in r['document']['events']}
            for g in parse_espn_scoreboard(r['document'],day):
                status=statuses[g['id']]
                g['status']=('Tamamlandı' if status.get('completed') is True else 'Canlı' if status.get('state')=='in' else
                    'Başlamadı' if status.get('name')=='STATUS_SCHEDULED' else 'Ertelendi / durum doğrulanmalı')
                games[g['id']]=g
        return sorted(games.values(),key=lambda g:g['start'])

    async def analyze(self,league,day,home,away):
        token=_receipts.set([])
        try:
            if self.configuration_error:return dict(status='ABSTAIN',html=html.escape(self.configuration_error))
            if resolve_league(league).code not in ('NBA','EUROLEAGUE','EUROCUP'):
                return dict(status='ABSTAIN',html='Bu lig için doğrulanmış analiz motoru henüz bağlı değil. LEAGUE_MODEL_NOT_CONFIGURED')
            report=await self.identity.preflight(league,day,home,away)
            ready=(report['status']=='VERIFIED_NBA_FIXTURE' or report.get('reason')=='VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED')
            if not ready:return dict(status='ABSTAIN',html=html.escape(render_preflight(report)),preflight=report)
            if self.ledger is None and self.ledger_factory is not None:self.ledger=await asyncio.to_thread(self.ledger_factory)
            if self.ledger is None:return dict(status='ABSTAIN',html='Kalıcı tahmin arşivi kullanılamıyor; tahmin kaydedilmedi. ARCHIVE_UNAVAILABLE')
            g=report['fixture'];code=report['league'];year=int(report['season_id'].split('/')[0])
            old=await asyncio.to_thread(self.ledger.get,code,g['canonical_id'],MODEL_DIGEST)
            if old:
                if int(time.time())>=g['start_ts_utc']:raise ValueError('TIPOFF_BEFORE_CACHED_RESPONSE')
                return analysis_response(old,False)
            market_receipts=[deepcopy(v) for (provider,url),v in list(self.cache.items()) if provider=='ESPN' and '/scoreboard?' in url]
            catalogs=[];box_receipts={};euro_archive_pins=[];euro_archive_status='NOT_APPLICABLE';nba_archive_receipts={}
            def history_fetch(provider,url):
                receipt=self.fetch(provider,url)
                if receipt.get('status')=='DOCUMENT_RECEIVED' and '/summary?event=' in url:
                    box_receipts[url]=receipt
                return receipt
            def collect_catalog(b):
                self.ledger.reconcile(b,trusted_sha256=b['sha256']);catalogs.append(b)
            def collect_archived(r,b):
                # Do not write a historical receipt as a newly learned result.
                # A separate result worker retains settlement authority.
                catalogs.append(b);box_receipts[r['source_url']]=r;nba_archive_receipts[r['source_url']]=r
            snapshot=await asyncio.to_thread(self.identity.participants.load,code,year)
            inputs=list(snapshot['payload']['source_pins'].values())
            if code=='NBA':
                games=[]
                for team in (report['home'],report['away']):
                    if self.nba_summary_archive is None:
                        rows,pins=await asyncio.to_thread(nba_history,history_fetch,team['provider_id'],year,int(time.time()),
                            result_sink=collect_catalog)
                    else:
                        rows,pins=await asyncio.to_thread(nba_history_with_archive,history_fetch,team['provider_id'],year,int(time.time()),
                            result_sink=collect_catalog,historical_loader=self.nba_summary_archive,
                            historical_sink=collect_archived)
                    games.extend(rows);inputs.extend(pins)
                unique={}
                for row in games:
                    cid=row['canonical_id']
                    if cid in unique and unique[cid]!=row:raise ValueError('CONFLICTING_TEAM_HISTORY_SOURCES')
                    unique[cid]=row
                games=list(unique.values())
            else:
                competition=resolve_league(code).competition_code
                url=f'https://api-live.euroleague.net/v2/competitions/{competition}/seasons/{competition}{year}/games'
                r=await asyncio.to_thread(checked_fetch,self.fetch,'EUROLEAGUE_LIVE',url)
                cat=archive_catalog(r['document'],provider='EUROLEAGUE_LIVE',season_start_year=year,
                    competition_code=competition,observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'])
                await asyncio.to_thread(self.ledger.reconcile,cat,trusted_sha256=cat['sha256'])
                catalogs.append(cat)
                games=[v for v in cat['payload']['fixtures'] if v['completed'] and v['periods'] is not None and v['start_ts_utc']<int(time.time())]
                euro_archive_status='AGENT_HISTORY_NOT_CONFIGURED'
                if self.euro_box_archive is not None:
                    try:
                        at=int(time.time())
                        box_target=dict(league=g['league'],season=report['season_id'],fixture_id=g['canonical_id'],
                            fixture_start_utc=g['start_ts_utc'],home_team_id=g['home_team_id'],away_team_id=g['away_team_id'])
                        receipts=await asyncio.to_thread(self.euro_box_archive,cat,box_target,at)
                        box_receipts.update({r['source_url']:r for r in receipts})
                        euro_archive_pins=[dict(receipt_sha256=digest(r),source={k:v for k,v in r.items() if k!='document'})
                                           for r in receipts]
                        euro_archive_status='HISTORICAL_BOX_EVIDENCE_ADMITTED' if receipts else 'NO_MATCHED_HISTORICAL_BOX_EVIDENCE'
                    except (ValueError,KeyError,TypeError,OSError,RuntimeError):
                        euro_archive_status='AGENT_HISTORY_UNAVAILABLE'
            rotation_inputs=None;rotation_reason=None
            if code=='NBA' and box_receipts and self.native_roster_enabled:
                try:
                    from hybrid_engine.current_roster import CurrentRosterReview
                    from hybrid_engine.integrated_player import observed_rotation_inputs
                    if self.roster_reviewer is None:
                        from tempfile import mkdtemp
                        self.roster_reviewer=CurrentRosterReview(Path(mkdtemp(prefix='zeynal-native-roster-')),
                            bounded_public_pdf_fallback=True)
                    rotation_inputs=await asyncio.to_thread(observed_rotation_inputs,report,catalogs,list(box_receipts.values()),self.roster_reviewer)
                except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                    rotation_reason=str(exc) if isinstance(exc,ValueError) and str(exc).isupper() else type(exc).__name__
            target=dict(league=g['league'],season=report['season_id'],fixture_id=g['canonical_id'],
                fixture_start_utc=g['start_ts_utc'],home_team_id=g['home_team_id'],away_team_id=g['away_team_id'])
            euro_kwargs={};registration_status='NOT_APPLICABLE'
            if code!='NBA' and box_receipts:
                registration=None
                if self.euro_registration_archive is not None:
                    try:
                        registration=await asyncio.to_thread(self.euro_registration_archive,target,int(time.time()))
                    except (ValueError,KeyError,TypeError,OSError,RuntimeError):pass
                registration_status='AGENT_REGISTRATION_OBSERVED' if registration is not None else 'REGISTRATION_UNAVAILABLE'
                if registration is None and self.native_roster_enabled:
                    try:
                        registration=await asyncio.to_thread(self.fresh_euro_registration,target)
                        registration_status='NATIVE_REGISTRATION_OBSERVED'
                    except (ValueError,KeyError,TypeError,OSError,RuntimeError):
                        registration_status='NATIVE_REGISTRATION_UNAVAILABLE'
                if registration is not None:euro_kwargs['euro_registration']=registration
            quotes=[];market_status={};market_evidence={}
            if self.native_market_enabled:
                try:
                    from hybrid_engine.production_markets import ProductionMarkets
                    if self.market_collector is None:
                        self.market_collector=ProductionMarkets(os.getenv('ZEYNAL_PRODUCTION_MARKET_DIR'))
                    # Request context, not an already generated forecast; sources are read before cutoff.
                    ctx=dict(target,home=report['home'],away=report['away'],model_version=MODEL_VERSION,
                        model_digest=MODEL_DIGEST,prediction_generated_at_utc=int(time.time()),input_clocks=list(inputs),
                        context_kind='PREFORECAST_MARKET_REQUEST')
                    if code!='NBA':
                        # Reuse the same fresh official season participant
                        # receipts already requested during fixture preflight.
                        from providers.season_participants import participant_urls,parse_participants
                        docs={}
                        try:
                            for name,url in participant_urls(code,year).items():
                                r=await asyncio.to_thread(checked_fetch,self.fetch,'EUROLEAGUE_LIVE',url)
                                docs[name]=r
                            current=parse_participants(code,year,docs)
                            by_id={p['provider_id'] for p in current['payload']['participants']}
                            if {target['home_team_id'],target['away_team_id']}<=by_id:
                                ctx['european_team_catalog']=dict(documents=docs,sha256=digest(docs))
                        except (ValueError,KeyError,TypeError,OSError,RuntimeError):
                            pass
                    quotes,market_status,market_evidence=await asyncio.to_thread(self.market_collector.collect,ctx,target)
                except (ValueError,KeyError,TypeError,OSError,RuntimeError):
                    market_status={'PROVIDER_BRIDGE':'INITIALIZATION_OR_COLLECTION_UNAVAILABLE'}
            cutoff=int(time.time())
            participation_status='NOT_APPLICABLE' if code=='NBA' else 'REGISTRATION_OR_AGENT_UNAVAILABLE'
            if code!='NBA' and self.euro_participation_archive is not None and euro_kwargs.get('euro_registration'):
                try:
                    pc=dict(target,league=code,home=report['home'],away=report['away'])
                    native_rows=[x for x in cat['payload']['raw']['data'] if x.get('identifier') in g['provider_fixture_ids']]
                    if len(native_rows)==1:
                        native_round=native_rows[0].get('round')
                        if type(native_round) is int and 1<=native_round<=99:pc['native_round']=native_round
                    packet=await asyncio.to_thread(self.euro_participation_archive,pc,euro_kwargs['euro_registration'],cutoff)
                    euro_kwargs['euro_participation']=packet
                    euro_kwargs['euro_participation_context']=pc
                    euro_kwargs['euro_official_out_enabled']=os.getenv('ZEYNAL_EURO_OFFICIAL_OUT_PRIMARY')=='1'
                    participation_status=packet.get('status','SOURCE_PACKET_STATUS_MISSING') if isinstance(packet,dict) else 'SOURCE_PACKET_MISSING_OR_INVALID'
                except (ValueError,KeyError,TypeError,OSError,RuntimeError,AttributeError,OverflowError):
                    participation_status='AGENT_PARTICIPATION_READ_FAILED'
            if code=='NBA':
                from hybrid_engine.observed_markets import observe_espn
                n_before=len(quotes)
                for receipt in market_receipts:
                    try: quotes.extend(q for q in observe_espn(receipt,now_utc=cutoff)['quotes'] if q['payload']['fixture_id']==target['fixture_id'])
                    except (ValueError,KeyError,TypeError): continue
                market_status['ESPN']='OBSERVED' if len(quotes)>n_before else 'NO_SUPPORTED_QUOTES'
            historical_records=[]
            try:
                from hybrid_engine.runtime_reports import RuntimeLedgerReports
                from hybrid_engine.adaptive_learning import read_memory
                historical_records=await asyncio.to_thread(read_memory,self.ledger.path,self.calibration_archives,code,cutoff)
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):pass
            prediction,series=await asyncio.to_thread(project_live_scores,games,report['home']['provider_id'],
                report['away']['provider_id'],catalogs,target,cutoff,quotes,list(box_receipts.values()),os.getenv('ZEYNAL_PLAYER_INPUT_DIR'),historical_records,rotation_inputs,**euro_kwargs)
            if rotation_reason:prediction['components']['native_rotation_reason']=rotation_reason
            # Freeze model-input clocks BEFORE the publication-only recheck.
            feature_pins=unique_pins([*inputs,*_receipts.get()])
            if any(not 0<p['observed_at_utc']<=p['ingested_at_utc']<=cutoff for p in feature_pins):
                raise ValueError('FEATURE_INPUT_AFTER_MODEL_CUTOFF')
            before_recheck=len(_receipts.get())
            # Fresh authoritative fixture recheck before the short SQLite transaction.
            for key in list(self.cache):
                if '/scoreboard?' in key[1] or key[1].endswith('/games'):
                    self.cache.pop(key,None);self.cache_sizes.pop(key,None)
            checked=await self.identity.preflight(code,day,home,away)
            if checked.get('fixture')!=g or checked.get('reason') not in (None,'VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED'):
                raise ValueError('FIXTURE_CHANGED_DURING_ANALYSIS')
            publication_pins=unique_pins(_receipts.get()[before_recheck:])
            inputs.extend(_receipts.get())
            if rotation_inputs is not None and int(time.time())>=rotation_inputs['valid_until_utc']:
                prediction,series=await asyncio.to_thread(project_live_scores,games,report['home']['provider_id'],
                    report['away']['provider_id'],catalogs,target,cutoff,quotes,list(box_receipts.values()),None,historical_records,None)
                prediction['components']['native_rotation_reason']='ROSTER_INPUT_EXPIRED_BEFORE_PUBLICATION'
            if code!='NBA':
                applied_out=prediction['components'].get('europe_player_shadow') or {}
                if applied_out.get('participation_changes_primary'):
                    deadline=(applied_out.get('official_out_joint') or {}).get('valid_until_utc')
                    held=None
                    checked_at=int(time.time())
                    if type(deadline) is not int or checked_at>=deadline:
                        held='OUT_HELD_EXPIRED_BEFORE_PUBLICATION'
                    else:
                        try:
                            latest=await asyncio.to_thread(self.euro_participation_archive,pc,euro_kwargs['euro_registration'],checked_at)
                            latest=replay_euro_participation(latest,pc,target,euro_kwargs['euro_registration'],checked_at)
                            if not euro_out_evidence_unchanged(applied_out,latest):
                                held='OUT_HELD_CHANGED_OR_CONFLICTING_EVIDENCE'
                        except (ValueError,KeyError,TypeError,OSError,RuntimeError,AttributeError,OverflowError):
                            held='OUT_HELD_PUBLICATION_REPLAY_UNAVAILABLE'
                    if held:
                        euro_kwargs['euro_official_out_enabled']=False
                        prediction,series=await asyncio.to_thread(project_live_scores,games,report['home']['provider_id'],
                            report['away']['provider_id'],catalogs,target,cutoff,quotes,list(box_receipts.values()),
                            os.getenv('ZEYNAL_PLAYER_INPUT_DIR'),historical_records,rotation_inputs,**euro_kwargs)
                        prediction['components']['europe_official_out_publication_status']=held
                    else:
                        prediction['components']['europe_official_out_publication_status']='OUT_EVIDENCE_FRESH_AND_UNCHANGED_AT_PUBLICATION_RECHECK'
            if code=='NBA':
                prediction['components']['agent_nba_archived_summary_count']=len(nba_archive_receipts)
                prediction['components']['agent_nba_archived_summary_sources']=[dict(receipt_sha256=digest(r),source={k:x for k,x in r.items() if k!='document'}) for r in nba_archive_receipts.values()]
            if code!='NBA':
                prediction['components']['agent_europe_box_status']=euro_archive_status
                # Historical final boxes are not current-fixture source pins.
                # Keep their original acquisition clocks separate; no refresh.
                prediction['components']['agent_europe_box_sources']=euro_archive_pins
            if code!='NBA':
                prediction['components']['europe_registration_status']=registration_status
                admitted=(prediction['components'].get('player') or {}).get('participation')
                prediction['components']['europe_participation_status']=(admitted or {}).get('status',participation_status)
                prediction['components']['europe_primary_rotation_policy']=(
                    (prediction['components']['europe_player_shadow'].get('primary_rotation_policy','HISTORICAL_MINUTE_REFERENCE'))
                    if (prediction['components'].get('europe_player_shadow') or {}).get('active_for_primary_score')
                    else 'TEAM_MODEL_WITHOUT_EURO_PLAYER_ROTATION')
            prediction['market_sources']=market_status
            prediction['market_evidence']=market_evidence
            # Preserve admitted quote payloads inside the immutable snapshot; no mutable lookup on replay.
            admitted={r['quote_sha256'] for r in prediction.get('market',[])}
            prediction['market_quote_evidence']=[q for q in {q['sha256']:q for q in quotes if q.get('sha256') in admitted}.values()]
            pins=unique_pins(inputs)
            for pin in pins:require_fresh_source(pin)
            historic=[r for r in box_receipts.values() if source_key(r) not in {source_key(p) for p in pins}]
            if any(not 0<r['observed_at_utc']<=r['ingested_at_utc']<=cutoff for r in historic):
                raise ValueError('HISTORICAL_SOURCE_AFTER_MODEL_CUTOFF')
            source_assets,historical_assets,matched=await asyncio.to_thread(self._source_evidence,pins,historic)
            # Guard the last publication boundary as well. If evidence changes
            # after the fallback/recheck above, refuse rather than archive a
            # stale OUT-adjusted score. Never mutate a previously frozen record.
            final_out=prediction['components'].get('europe_player_shadow') or {}
            if final_out.get('participation_changes_primary'):
                checked_at=int(time.time())
                if checked_at>=(final_out.get('official_out_joint') or {}).get('valid_until_utc',0):
                    raise ValueError('EURO_OUT_EXPIRED_AT_COMMIT_NO_NEW_FORECAST')
                try:
                    latest=await asyncio.to_thread(self.euro_participation_archive,pc,euro_kwargs['euro_registration'],checked_at)
                    latest=replay_euro_participation(latest,pc,target,euro_kwargs['euro_registration'],checked_at)
                except (ValueError,KeyError,TypeError,OSError,RuntimeError,AttributeError,OverflowError) as exc:
                    raise ValueError('EURO_OUT_COMMIT_REPLAY_REFUSED_NO_NEW_FORECAST') from exc
                if not euro_out_evidence_unchanged(final_out,latest) or int(time.time())>=final_out['official_out_joint']['valid_until_utc']:
                    raise ValueError('EURO_OUT_CHANGED_AT_COMMIT_NO_NEW_FORECAST')
            nba_gate=prediction['components'].get('nba_p0_scenarios') or {}
            if nba_gate.get('primary')=='S2':
                from hybrid_engine.player_minutes import nba_participation_gate
                current=prediction['components']['player']['source_review']
                if not nba_participation_gate(current,int(time.time()))['eligible']:
                    raise ValueError('NBA_S2_EVIDENCE_EXPIRED_OR_UNVERIFIED_AT_COMMIT')
            payload=dict(record_type='LIVE_PREMATCH_PREDICTION',evaluation_class='LIVE_RECORDED',actual=None,
                league=code,season=report['season_id'],fixture_id=g['canonical_id'],provider_fixture_ids=g['provider_fixture_ids'],
                fixture_start_utc=g['start_ts_utc'],home=report['home'],away=report['away'],scope='REGULATION_ONLY',
                record_deadline_utc=g['start_ts_utc'],
                model_version=MODEL_VERSION,model_digest=MODEL_DIGEST,release_sha=self.release_sha,
                runtime_python=platform.python_version(),
                prediction=prediction,history=series,prediction_generated_at_utc=cutoff,intervals=prediction.get('intervals'),input_clocks=pins,source_digest=digest(pins),provider=report['provider'],
                feature_input_clocks=feature_pins,publication_input_clocks=publication_pins,
                feature_source_digest=digest(feature_pins),publication_source_digest=digest(publication_pins),
                source_assets=source_assets,historical_source_assets=historical_assets,
                source_evidence=dict(status='COMPLETE_PIN_COVERAGE' if matched==len(pins) and pins else 'PARTIAL_OR_UNAVAILABLE',
                    matched_pins=matched,total_pins=len(pins),historical_receipts=len(historic),historical_assets=len(historical_assets)),
                euro_participation_evidence=dict(status=final_out.get('participation_replay_status','NOT_APPLICABLE_OR_UNAVAILABLE'),
                    receipt_sha256=final_out.get('participation_archive_pins',[]),
                    evidence_location='LIVE_AGENT_RAW_ARCHIVE_NOT_NATIVE_SOURCE_ASSET'),
                missing_data=prediction['missing_data'],calibration_status='NOT_CALIBRATED')
            saved,created=await asyncio.to_thread(self.ledger.commit,payload)
            return analysis_response(saved,created)
        except (ValueError,KeyError,TypeError,OSError) as exc:
            return dict(status='ABSTAIN',html='Analiz kaydedilmedi: '+html.escape(str(exc) if isinstance(exc,ValueError) else 'SOURCE_OR_ARCHIVE_ERROR'))
        except sqlite3.Error:
            return dict(status='ABSTAIN',html='Analiz kaydedilmedi: ARCHIVE_LOCKED_OR_UNAVAILABLE')
        finally:_receipts.reset(token)


def render_analysis(p):
    esc=html.escape;x=p['prediction'];h=esc(p['home']['official_name']);a=esc(p['away']['official_name'])
    start=datetime.fromtimestamp(p['fixture_start_utc'],IST);created=datetime.fromtimestamp(p['created_at_utc'],IST)
    lines=[f"<b>🏀 {esc(p['league'])} | MAÇ ÖNCESİ ANALİZ</b>",f'{h} – {a}',
        f"Başlangıç: {start:%d.%m.%Y %H:%M} TSİ | Normal süre: {'48' if p['league']=='NBA' else '40'} dk",
        f"<b>Skor: {x['home']:.2f} – {x['away']:.2f} | Toplam: {x['total']:.2f}</b>",
        f"Ev sahibi farkı: {x['margin']:+.2f} | Model handikabı (ev): {x['home_handicap']:+.2f}",
        f"1H: {x['halves']['home'][0]:.2f} – {x['halves']['away'][0]:.2f}",
        f"2H: {x['halves']['home'][1]:.2f} – {x['halves']['away'][1]:.2f}"]
    lines.extend(f"{q+1}Q: {x['quarters']['home'][q]:.2f} – {x['quarters']['away'][q]:.2f}" for q in range(4))
    sim=x.get('simulation')
    if sim:
        lines.extend([f"Monte Carlo: {sim['simulations']:,} senaryo | seed {sim['seed']}",
            f"Normal süre: Ev %{100*sim['home_regulation_win_probability']:.1f} | Dep %{100*sim['away_regulation_win_probability']:.1f} | Eşitlik %{100*sim['regulation_tie_probability']:.1f}",
            f"Toplam P05–P95: {sim['total_quantiles']['p05']:.1f}–{sim['total_quantiles']['p95']:.1f}"])
    else:lines.append('Olasılık dağılımı hesaplanamadı; nokta tahmini gösteriliyor.')
    qmc=x.get('qmc')
    if qmc:
        lines.append(f"RQMC: {qmc['simulations']:,} senaryo | Ev %{100*qmc['home_regulation_win_probability']:.1f} | Dep %{100*qmc['away_regulation_win_probability']:.1f} | Eşitlik %{100*qmc['regulation_tie_probability']:.1f}")
    c=x.get('components') or {}
    if c:lines.append(f"Aktif skor modeli: {esc(c['team_model'])} | Eğitim maçı: {c.get('training_games',0)} | Fark SS: {c.get('margin_sd',0):.2f}")
    pace=c.get('possession')
    if pace:
        pscore=pace['prediction'];meta=pscore['metadata']
        lines.append(f"Tempo/verimlilik (ana skorda): {pscore['home']:.2f} – {pscore['away']:.2f} | toplam {pscore['total']:.2f} | tahmini pozisyon {meta['pace_mean']:.2f} | {meta['box_games']} box")
        lines.append('Tempo ve verimlilik tek skor konumu olarak kullanıldı; performans kalibre edilmedi.')
    player=c.get('player')
    if player:
        pscore=player['prediction'];delta=player['player_delta']
        lines.append(f"Oyuncu/rotasyon (ana skorda): {pscore['home']:.2f} – {pscore['away']:.2f} | aynı eğitim kümesine göre fark {delta['home']:+.2f} / {delta['away']:+.2f}")
        lines.append('İşaretli oyuncu farkı bir kez uygulandı; dakika paketi tahmindir, kadro teyidi değildir.')
        if player.get('primary_after'):
            before,after=player['primary_before'],player['primary_after']
            lines.append(f"Ana skor (simülasyon öncesi): {before['home']:.2f} / {before['away']:.2f} → {after['home']:.2f} / {after['away']:.2f}")
        if player.get('rotation_input_kind')=='CONDITIONAL_REGISTERED_HISTORICAL_MINUTE_PRIOR':
            lines.append('Avrupa: 200 dk/takım, sezon kaydı ve geçmiş dakika önseli; katılım ve ilk beş teyitsiz. Ana simülasyon koşullu.')
        if player.get('rotation_input_kind')=='CONDITIONAL_HISTORICAL_ANCHOR':
            lines.append('KOŞULLU tarihsel rotasyon; belirsiz oyuncuların katılım olasılığı bilinmiyor.')
        if 'pace_selected' in player:
            lines.append(f"Eşleşmiş tempo: {player['pace_control']:.2f} → {player['pace_selected']:.2f} pozisyon; oyuncu tempo ve verimlilik farkı tek kez uygulandı.")
            d=player['rotation_delta'];lines.append(f"Rotasyon değişimi: {d['home']:+.2f} / {d['away']:+.2f} sayı.")
        participation=player.get('participation') or {}
        if participation:
            lines.append(f"Avrupa katılım bildirimi: {esc(participation['status'])} | {len(participation.get('source_rows',[]))} kaynak satırı. Kesin katılım değil.")
            for case in player.get('participation_scenarios',[])[:12]:
                name=esc(str(case.get('player_name') or case['player_id']))
                if case['status']=='CONDITIONAL_ONLY':
                    d=case['score_delta_from_selected']
                    lines.append(f"{name} ({esc(case['reported_status'])}) yoksa: {d['home']:+.2f} / {d['away']:+.2f}; olasılık atanmadı.")
                else:lines.append(f"{name}: {esc(case['status'])}")
        for case in player.get('conditional_sensitivity',[])[:6]:
            d=case['score_delta_from_selected']
            lines.append(f"Belirsiz oyuncu {esc(case['player_id'])} yoksa: ek fark {d[0]:+.2f} / {d[1]:+.2f}; katılım olasılığı bilinmiyor.")
    ot=x.get('overtime') or {}
    if ot.get('status') in ('EMPIRICAL_OT_NOT_CALIBRATED','RATE_OT_NOT_CALIBRATED'):
        lines.append(f"Uzatma dahil: {ot['home']:.2f} – {ot['away']:.2f} | Ev %{100*ot['home_win_probability']:.1f} | Dep %{100*ot['away_win_probability']:.1f}")
        if ot['status']=='RATE_OT_NOT_CALIBRATED':lines.append('Uzatma modeli: normal süre sayı hızından 5 dakika Poisson önseli; ampirik uzatma kalibrasyonu yok.')
    cal=c.get('adaptive_bias') or {}
    if cal.get('status'):lines.append(f"Adaptif hata düzeltmesi: {esc(cal['status'])} | n={cal.get('n',0)} | eşleşmiş={cal.get('paired',0)}")
    quotes=x.get('market') or []
    lines.append(f'Piyasa: {len(quotes)} gözlemlenmiş barem; ayrıntılar ayrı sayfalarda.' if quotes else 'Piyasa: Hedef maça ait karşılaştırılabilir barem yok.')
    lines.append('Güven endeksi: hesaplanmadı (kalibrasyon doğrulanmadı).')
    lines.extend([f"Geçmiş maç: Ev {p['history']['home']['n_games']} | Dep {p['history']['away']['n_games']}",
        f"Kaynak: {esc(p['provider'])} | Tempo, kadro ve diğer ana model eksikleri: {esc(', '.join(p.get('missing_data') or []))}",
        'Olasılıklar kalibre edilmedi; normal süre. Piyasa kapsamı bilinmiyorsa koşullu karşılaştırmadır.',
        f"Kayıt: {created:%d.%m.%Y %H:%M:%S} TSİ | LIVE_PREMATCH_PREDICTION",
        f"Model: {esc(p['model_version'])} | SHA {p['model_digest'][:12]}",
        f"Kaynak SHA: {p['source_digest'][:12]} | Kayıt SHA: {digest(p)[:12]}"])
    return '\n'.join(lines)


def analysis_response(snapshot,created):
    from hybrid_engine.production_markets import render_pages
    from hybrid_engine.elite_render import split_blocks
    score=render_analysis(snapshot)
    eu=(snapshot.get('prediction',{}).get('components',{}).get('europe_player_shadow') or {})
    if eu.get('official_out_status'):
        joint=eu.get('official_out_joint')
        lines=['<b>AVRUPA | RESMİ OUT ROTASYON KANITI</b>',
               html.escape(str(eu['official_out_status'])),
               'Ana skora katılım etkisi: '+('UYGULANDI (kalibre edilmedi)' if eu.get('participation_changes_primary') else 'UYGULANMADI')]
        lines.append('Ham belge yeniden doğrulama: '+html.escape(str(eu.get('participation_replay_status','YOK'))))
        packet=eu.get('participation') or {}
        lines.append('Resmî maç öncesi bildirim adedi: '+str(packet.get('official_report_verified_count',0)))
        held=packet.get('held_article_statements') or []
        for statement in held:
            if not isinstance(statement,dict):continue
            lines.append('SADECE GÖZLEM • '+html.escape(str(statement.get('player_name')))+
                ' | '+html.escape(str(statement.get('reported_status')))+
                ' | yayın günü '+html.escape(str(statement.get('source_publication_date')))+
                ' | kesin yayın saati yok • ANA SKORA ALINMADI')
        for item in packet.get('players',[]):
            if isinstance(item,dict) and item.get('primary_blocked_by_unverified_report') is True:
                lines.append('Çelişki güvenlik kapısı: '+html.escape(str(item.get('player_name')))+
                    ' | doğrulanmamış karşı bildirim • tarihsel rotasyon')
        if joint:
            for evidence in joint['evidence']:
                side=evidence['side'];pid=evidence['player_id']
                old=(eu.get('historical_expected_minutes') or {}).get(side,{}).get(pid)
                lines.append(html.escape(str(evidence.get('player_name') or pid))+
                    ' | ID '+html.escape(pid)+' | '+html.escape(side)+' | '+(f'{old:.2f} → 0 dk' if isinstance(old,(float,int)) else '0 dk varsayımı')+' | '+html.escape(evidence['evidence_sha256'][:16]))
                for row in evidence.get('source_rows',[]):
                    pub=datetime.fromtimestamp(row['source_published_at_utc'],IST)
                    obs=datetime.fromtimestamp(row['observed_at_utc'],IST)
                    lines.append('Kaynak: '+html.escape(str(row['source_url']))+' | '+pub.strftime('%d.%m.%Y %H:%M:%S')+' TSİ | Gözlem '+obs.strftime('%H:%M:%S')+' TSİ | SHA '+html.escape(row['source_document_sha256'][:16]))
            delta=joint['score_delta']
            lines.append('Öğrenilmiş model farkı (ev/deplasman): '+f"{delta['home']:+.2f} / {delta['away']:+.2f}")
        training=eu.get('training_sha256')
        if training:
            lines.append('Geçmiş gerçek box score eğitim SHA: '+html.escape(str(training)))
        for side,label in (('home','Ev'),('away','Dep')):
            mins=(eu.get('expected_minutes') or {}).get(side,{})
            historic=(eu.get('historical_expected_minutes') or {}).get(side,{})
            count=(eu.get('history_games') or {}).get(side)
            coverage=(eu.get('registered_minute_coverage') or {}).get(side)
            if mins and historic and isinstance(coverage,(int,float)):
                lines.append(f'{label} | Geçmiş maç {count} | Native dakika kapsamı %{coverage*100:.2f} | S1 {sum(historic.values()):.2f} dk | Seçili {sum(mins.values()):.2f} dk')
                lines.append(label+' dakika (oyuncu ID: S1 → seçili): '+html.escape(', '.join(
                    f"{pid}: {historic.get(pid,0):.2f}→{mins.get(pid,0):.2f}" for pid in sorted(set(mins)|set(historic)))))
        paired=eu.get('paired_qmc_scores') or {}
        if paired and paired.get('S2_official_out_rotation') is None:
            lines.append('S2 QMC: YOK — ana skorda resmî OUT uygulanmadı.')
        if paired.get('seed') is not None:
            lines.append('Ortak QMC seed: '+html.escape(str(paired['seed'])))
        lines.append('Kalibrasyon: '+html.escape(str(eu.get('calibration_status','NOT_VERIFIED'))))
        for key in ('S0_team_control','S1_historical_rotation','S2_official_out_rotation'):
            row=paired.get(key)
            if row:lines.append(key.split('_')[0]+' QMC: '+f"{row['home']:.2f} / {row['away']:.2f} / {row['total']:.2f}")
        before=eu.get('injury_reference_score');after=eu.get('selected_score')
        if before and after:
            lines.append('OUT öncesi QMC (ev/deplasman/toplam): '+f"{before['home']:.2f} / {before['away']:.2f} / {before['total']:.2f}")
            lines.append('OUT sonrası QMC (ev/deplasman/toplam): '+f"{after['home']:.2f} / {after['away']:.2f} / {after['total']:.2f}")
        status=snapshot['prediction']['components'].get('europe_official_out_publication_status')
        if status:lines.append('Yayın kapısı: '+html.escape(str(status)))
        for source in (eu.get('participation') or {}).get('source_status',[]):
            if not isinstance(source,dict):continue
            counts=source.get('rejection_counts') or {}
            if counts:
                lines.append(html.escape(str(source.get('source'))+' | '+', '.join(f'{k}:{n}' for k,n in sorted(counts.items()))))
        lines.append('Gerçek maç katılımı doğrulanmadı; katılım olasılığı üretilmedi.')
        score+='\n\n'+'\n'.join(lines)
    parts=[score] if len(score.encode('utf-16-le'))//2<=3200 else split_blocks(score.splitlines(),limit=3200)
    if snapshot['prediction'].get('market') or snapshot['prediction'].get('market_sources'):
        parts.extend(render_pages(snapshot['prediction'],generated_at=snapshot.get('prediction_generated_at_utc')))
    return dict(status='ANALYSIS_OK',snapshot=snapshot,new_record=created,html=parts[0],html_parts=parts)


def production_service():
    path=os.getenv('PREDICTION_LEDGER_DB','/data/prediction_ledger.sqlite')
    p=Path(path).absolute()
    sha=os.getenv('ZEYNAL_RELEASE_SHA','UNKNOWN')
    if re.fullmatch('[0-9a-f]{40}',sha) is None:
        return VerifiedAnalyzeService(None,release_sha=sha,configuration_error='RELEASE_SHA_NOT_CONFIGURED')
    def existing_ledger():
        if os.path.ismount('/data') and Path('/data') in p.parents and p.resolve()==p and p.is_file():
            return LiveAnalysisLedger(p,require_legacy=True)
        return None
    # /nba and startup stay available during a transient database lock; analysis
    # retries this factory and still refuses to send an unarchived prediction.
    return VerifiedAnalyzeService(None,release_sha=sha,ledger_factory=existing_ledger)
