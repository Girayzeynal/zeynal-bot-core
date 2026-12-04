"""Read-only V3 down-revision shrinkage development experiment.

No fit, network, prospective forecast publication, P0 modification, or promotion.
The single fixed policy is a hypothesis motivated by the observed 11-game
development cohort, not a preregistered out-of-sample success claim.
"""
import argparse
import hashlib
import json
import math
from datetime import datetime,timezone
from pathlib import Path
import time

import numpy as np

from core.team_identity import digest
from hybrid_engine import nba_dynamic
from hybrid_engine.current_assessment import POLICY as CURRENT_POLICY
from hybrid_engine.issue90_research import pins as current_pins
from hybrid_engine.adaptive_research import read_wrapper
from hybrid_engine.paired_archive_audit import ReadOnlyAssessments
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from hybrid_engine.data import local_path

VERSION='V3_DOWNWARD_REVISION_SHRINK_2H_HIGH_PACE_RESEARCH_V1'
POLICY=dict(version=VERSION,downward_shrink_fraction=.5,
    high_pace_quantile=.75,pace_threshold_method='HISTORICAL_FIT_EMPIRICAL_QUANTILE',
    first_half='ONLY_HIGH_PREMATCH_ESTIMATED_PACE',
    second_half='ALL_MATCHUPS',
    cap='NEVER_RESTORE_MORE_THAN_HALF_NEGATIVE_TEAM_TOTAL_REVISION',
    target='TOTAL_MAE',no_label_input=True,automatic_promotion=False,
    point_scores_only=True)
DEVELOPMENT_ASOF=int(datetime.fromisoformat('2026-12-03T10:39:40+03:00').timestamp())
EXPECTED=dict(n=11,v1_mae=13.74,v3_mae=15.29,v1_bias=1.77,v3_bias=-1.50,
    v1_team_mae=8.70,v3_team_mae=9.09,v1_quarter_mae=[6.66,7.32,4.56,5.58],
    v3_quarter_mae=[6.25,7.46,5.33,6.19])
CRITICAL=('48f9635a2b4d59c20ba7aa29133090eebad1af33dae6b15d09e633db2c3fdfbf',
          '1fd54fa952d7ed6fdcc0320c671a68da69e3626488087d8deeeda06272228889',
          'b666fdafe8e1ca2a5b834be4aeeccfdda1c45f6246cc70a26a61eab363a2a505')


def quarter_array(value,score):
    q=np.asarray(value,dtype=float)
    if q.shape!=(4,2) or not np.isfinite(q).all() or np.any(q<0) or not np.allclose(q.sum(axis=0),score,atol=.025,rtol=0):
        raise ValueError('SHRINK_QUARTER_SCORE_BINDING')
    return q


def decompose(model,target,origin,q):
    """Exact deterministic mean reconstruction; coefficient units per 100 possessions.

    Recency enters the historical weighting, not an independent additive
    coefficient. These contributions are arithmetic, not causal attribution.
    """
    p=model['payload']
    if (model['sha256']!=digest(p) or p['format']!=nba_dynamic.VERSION or p['policy']!=nba_dynamic.POLICY
        or p['production_enabled'] is not False or p['league']!='NBA' or target['league']!='NBA'
        or p['season']!=target['season'] or target['fixture_id'] in p['training_ids']
        or not 0<p['training_available_max']<=p['cutoff_utc']<=p['prepared_at_utc']<=origin
        or origin>=target['fixture_start_utc']-CURRENT_POLICY['minimum_lead_seconds']):
        raise ValueError('SHRINK_ARCHIVED_MODEL_OR_CLOCK')
    history=p['training'];teams=p['teams'];coef=np.asarray(p['coefficients'],dtype=float)
    if (not 30<=len(history)<=nba_dynamic.POLICY['maximum_history_games']
        or len(teams)!=len(set(teams)) or not 1<=len(teams)<=30 or coef.shape!=(2+2*len(teams),)
        or not np.isfinite(coef).all() or sorted(r['fixture_id'] for r in history)!=p['training_ids']
        or len(set(p['training_ids']))!=len(history)
        or any(not 0<r['start']<r['available']<=p['cutoff_utc'] or not 50<float(r['pace'])<160 for r in history)):
        raise ValueError('SHRINK_MODEL_TRAINING_BINDING')
    profiles=[];unweighted_profiles=[];recent={};rows=[]
    for side,other in (('home','away'),('away','home')):
        tid=target[side+'_team_id'];opp=target[other+'_team_id']
        entries=[r for r in history if tid in (r['home'],r['away'])]
        if len(entries)<6 or origin-max(r['start'] for r in entries)>14*86400:
            raise ValueError('SHRINK_TEAM_HISTORY')
        entries=sorted(entries,key=lambda r:r['start'])[-10:]
        recent.update((r['fixture_id'],r) for r in entries)
        weights=[2**(-(origin-r['start'])/(14*86400)) for r in entries]
        values=np.array([np.asarray(r['quarters'])[:,0 if tid==r['home'] else 1] for r in entries])
        profile=np.average(values,axis=0,weights=weights)
        profiles.append(profile/profile.sum())
        unweighted=np.mean(values,axis=0);unweighted_profiles.append(unweighted/unweighted.sum())
        x=nba_dynamic._vector(teams,tid,opp,side=='home')
        rows.append(dict(side=side,neutral_rate=float(coef[0]),home_rate=float(coef[1] if side=='home' else 0),
            own_rate=float(coef[2+teams.index(tid)]),opponent_rate=float(coef[2+len(teams)+teams.index(opp)]),
            full_rate=float(x@coef)))
    weights=[2**(-(origin-r['start'])/(14*86400)) for r in recent.values()]
    pace=float(np.average([r['pace'] for r in recent.values()],weights=weights))
    threshold=float(np.quantile([r['pace'] for r in history],POLICY['high_pace_quantile']))
    if not math.isclose(pace,q['metadata']['box_pace'],rel_tol=0,abs_tol=1e-8):
        raise ValueError('SHRINK_PACE_REPLAY_CONFLICT')
    replay=np.asarray(profiles).T*np.array([r['full_rate']*pace/100 for r in rows])
    archived=quarter_array(q['quarters'],[q['home'],q['away']])
    if not np.allclose(replay,archived,atol=1e-7,rtol=0):
        raise ValueError('SHRINK_V3_MEAN_REPLAY_CONFLICT')
    unweighted_pace=float(np.mean([r['pace'] for r in recent.values()]))
    for j,row in enumerate(rows):
        row.update(own_score_effect=row['own_rate']*pace/100,
            opponent_score_effect=row['opponent_rate']*pace/100,
            home_score_effect=row['home_rate']*pace/100,
            second_half_share=float(np.sum(profiles[j][2:])),
            recent_unweighted_pace=unweighted_pace,
            recency_pace_score_contrast=(pace-unweighted_pace)*row['full_rate']/100,
            recency_profile_second_half_contrast=float((np.sum(profiles[j][2:])-np.sum(unweighted_profiles[j][2:]))*replay[:,j].sum()),
            expected_score=float(replay[:,j].sum()))
    return dict(pace=pace,high_pace_threshold=threshold,high_pace=pace>=threshold,
        rate_contributions=rows,causal_attribution=False)


def shrink(original,base,*,high_pace):
    """Point-only score hypothesis; never receives results or labels."""
    a=np.asarray(original,dtype=float);b=np.asarray(base,dtype=float)
    if a.shape!=(4,2) or b.shape!=(4,2) or not np.isfinite(a).all() or not np.isfinite(b).all() or np.any(a<0) or np.any(b<0) or type(high_pace) is not bool:
        raise ValueError('SHRINK_INPUT_CONTRACT')
    # Keep first-half V3 except on high predicted pace. Only reverse negative
    # revisions, and only when that team's entire game was revised downward.
    delta=np.maximum(a-b,0)*POLICY['downward_shrink_fraction']
    if not high_pace:delta[:2]=0
    for side in range(2):
        limit=POLICY['downward_shrink_fraction']*max(0.,float((a-b)[:,side].sum()))
        proposed=float(delta[:,side].sum())
        if proposed>limit:delta[:,side]*=limit/proposed
    return b+delta


def measures(pairs):
    # identical paired set, no missing row deletion and no mixing of probabilities.
    y=np.stack([r['actual_quarters'] for r in pairs])
    out={}
    for key in ('v1','v3','candidate'):
        e=np.stack([r[key] for r in pairs])-y
        # The original card may round quarters independently; full-game
        # metrics use the exact archived team scores, like live_metrics.
        team=np.stack([np.asarray(r.get(key+'_scores',r[key].sum(axis=0)),dtype=float)-r['actual_quarters'].sum(axis=0) for r in pairs])
        total=team.sum(axis=1)
        out[key]=dict(n=len(pairs),total_mae=float(np.mean(abs(total))),
            total_bias=float(np.mean(total)),total_rmse=float(np.sqrt(np.mean(total**2))),
            team_mae=float(np.mean(abs(team))),
            quarter_mae=np.mean(abs(e.sum(axis=2)),axis=0).tolist(),
            half_mae=np.mean(abs(e.reshape(len(e),2,2,2).sum(axis=(2,3))),axis=0).tolist())
    return out


def validate_fixed_protocol(folder,*,asof=DEVELOPMENT_ASOF):
    """Read only the policy; refuse before scanning archive or ledger inputs."""
    folder=local_path(folder);now=int(time.time())
    if not 0<asof<=now:raise ValueError('SHRINK_DEVELOPMENT_CLOCK')
    plan=read_wrapper(folder/'policy.json');pp=plan['payload']
    # Preserve the original fail-closed checks and their short-circuit order.
    # Distinguish the failed predicate without exposing policy content or paths.
    if pp['policy']!=CURRENT_POLICY:
        raise ValueError('SHRINK_ACTIVE_PROTOCOL_PIN_POLICY')
    if pp['source_pins']!=current_pins():
        raise ValueError('SHRINK_ACTIVE_PROTOCOL_PIN_SOURCE')
    if not 0<pp['registered_at_utc']<=asof:
        raise ValueError('SHRINK_ACTIVE_PROTOCOL_PIN_CLOCK')
    return plan


def _experiment_with_inputs(folder,ledger,*,asof=DEVELOPMENT_ASOF):
    folder=local_path(folder)
    plan=validate_fixed_protocol(folder,asof=asof);pp=plan['payload']
    registry=ReadOnlyAssessments(folder/'records')
    report=RuntimeLedgerReports(ledger).read('NBA',archived_by=asof,settled_only=True,summarize=False)
    if report['status']!='VERIFIED_LIVE_REPORT':raise ValueError('SHRINK_VERIFIED_LEDGER_REQUIRED')
    labels={}
    for r in report['forecasts']:
        if not r.get('actual') or not r['fixture_start_utc']<r['label_available_utc']<=asof:continue
        key=(r['fixture_id'],r['snapshot_sha256'])
        if key in labels:raise ValueError('SHRINK_DUPLICATE_LABEL')
        labels[key]=r
    first={}
    publications=registry.records()
    for entry in publications:
        p=entry['payload'];t=p['fixture'];q=p['candidate'];pub=entry['publication']['first_archived_at_utc']
        if t['league']!='NBA' or q['model']!=nba_dynamic.VERSION or pub>asof:continue
        key=(t['season'],t['fixture_id']);rank=(pub,p['prediction_generated_at_utc'])
        if key not in first or rank<first[key][0]:first[key]=(rank,p)
        elif rank==first[key][0] and digest(p)!=digest(first[key][1]):raise ValueError('SHRINK_AMBIGUOUS_FIRST')
    pairs=[]
    for _,(rank,p) in sorted(first.items()):
        t=p['fixture'];fid=t['fixture_id'];q=p['candidate']
        r=labels.get((fid,p['original_snapshot_sha256']))
        if r is None:continue
        if (p['protocol_sha256']!=plan['sha256'] or not p['version'].startswith(plan['sha256']+':')
            or p['production_enabled'] is not False or p['actual'] is not None
            or p['runtime_implementation_sha256']!=hashlib.sha256((Path(__file__).parent/'current_assessment.py').read_bytes()).hexdigest()
            or r['model_digest']!=p['original_model_digest'] or r['season']!=t['season']
            or r['fixture_start_utc']!=t['fixture_start_utc'] or r['provider_fixture_ids']!=t['provider_fixture_ids']
            or not 0<r['prediction_generated_at_utc']<=r['first_archived_at_utc']<=p['prediction_generated_at_utc']<=rank[0]<t['fixture_start_utc']-CURRENT_POLICY['minimum_lead_seconds']
            or not pp['registered_at_utc']<=p['prediction_generated_at_utc']
            or not p['parameter_fit_cutoff_utc']<=p['feature_cutoff_utc']<=p['prediction_generated_at_utc']):
            raise ValueError('SHRINK_PAIRED_IDENTITY_OR_TIMELINE')
        registry.validate_assets(p)
        refs=[a for a in p['assets'] if a['file'].startswith('model-')]
        if len(refs)!=1:raise ValueError('SHRINK_MODEL_ASSET_REQUIRED')
        model=registry.read_asset(refs[0])
        if (model['sha256']!=q['metadata']['model_sha256'] or model['payload']['cutoff_utc']!=p['parameter_fit_cutoff_utc']
            or q['scope']!='REGULATION_ONLY'):
            raise ValueError('SHRINK_MODEL_REFERENCE_BINDING')
        terms=decompose(model,t,p['feature_cutoff_utc'],q)
        v1=quarter_array(r['predicted_quarters'],r['prediction'])
        v3=quarter_array(q['quarters'],[q['home'],q['away']])
        # Preserve native V1 quarter errors for the benchmark; reconcile
        # rounding only in the candidate's input. Its team/period sums agree.
        v1_scores=np.asarray(r['prediction'],dtype=float)
        v3_scores=np.asarray([q['home'],q['away']],dtype=float)
        if np.any(v1.sum(axis=0)<=0) or np.any(v3.sum(axis=0)<=0):raise ValueError('SHRINK_ZERO_TEAM_PROFILE')
        candidate=shrink(v1*v1_scores/v1.sum(axis=0),v3*v3_scores/v3.sum(axis=0),high_pace=terms['high_pace'])
        # Outcome is consulted only after candidate point estimates are fixed.
        actual=quarter_array(np.asarray([r['actual_periods'][s][:4] for s in ('home','away')]).T,r['actual'])
        pairs.append(dict(fixture_id=fid,home=r['home'],away=r['away'],original_sha256=r['snapshot_sha256'],
            v3_sha256=digest(p),model_sha256=model['sha256'],v1=v1,v3=v3,candidate=candidate,
            v1_scores=v1_scores,v3_scores=v3_scores,candidate_scores=candidate.sum(axis=0),
            actual_quarters=actual,terms=terms))
    if not pairs:raise ValueError('SHRINK_NO_PAIRED_DEVELOPMENT_ROWS')
    summary=measures(pairs)
    by_id={r['fixture_id']:r for r in pairs}
    critical_errors=((-15.32,-31.44),(-16.00,-25.98),(-21.89,-27.13))
    matches=(len(pairs)==EXPECTED['n'] and len(by_id)==len(pairs)
        and all(abs(summary[k]['total_'+metric]-EXPECTED[k+'_'+metric])<=.00501
            for k in ('v1','v3') for metric in ('mae','bias'))
        and all(abs(summary[k]['team_mae']-EXPECTED[k+'_team_mae'])<=.00501
            and np.allclose(summary[k]['quarter_mae'],EXPECTED[k+'_quarter_mae'],atol=.00501,rtol=0) for k in ('v1','v3'))
        and set(CRITICAL)<=set(by_id)
        and all(abs(float(by_id[fid][k+'_scores'].sum()-by_id[fid]['actual_quarters'].sum())-value)<=.00501
            for fid,errors in zip(CRITICAL,critical_errors) for k,value in zip(('v1','v3'),errors)))
    rows=[]
    for r in pairs:
        row={k:v for k,v in r.items() if k not in ('v1','v3','candidate','actual_quarters','v1_scores','v3_scores','candidate_scores')}
        actual=float(r['actual_quarters'].sum());row['actual_total']=actual
        for k in ('v1','v3','candidate'):
            row[k+'_total']=float(r[k+'_scores'].sum());row[k+'_error']=row[k+'_total']-actual
            row[k+'_team_scores']=r[k+'_scores'].tolist()
            row[k+'_quarter_totals']=r[k].sum(axis=1).tolist()
        row['actual_quarter_totals']=r['actual_quarters'].sum(axis=1).tolist()
        row['actual_team_scores']=r['actual_quarters'].sum(axis=0).tolist()
        rows.append(row)
    result=dict(format=VERSION,policy=POLICY,policy_sha256=digest(POLICY),protocol_sha256=plan['sha256'],
        evaluated_at_utc=now,development_asof_utc=asof,cohort_sha256=digest([(r['fixture_id'],r['original_sha256'],r['v3_sha256']) for r in rows]),
        status='DEVELOPMENT_COHORT_MATCHED' if matches else 'DEVELOPMENT_COHORT_MISMATCH',
        expected_11_matched=matches,metrics=summary,rows=rows,
        improvement_goal_met=bool(matches and summary['candidate']['total_mae']<summary['v1']['total_mae'] and summary['candidate']['total_mae']<summary['v3']['total_mae']),
        prospective_validation=False,forecast_written=False,production_changed=False,automatic_promotion=False)
    # Internal, request-local evidence. No persistent cache or new publication.
    return result,publications,report['forecasts']


def experiment(folder,ledger,*,asof=DEVELOPMENT_ASOF):
    return _experiment_with_inputs(folder,ledger,asof=asof)[0]


def render(report):
    lines=['ZEYNAL | V3 SHRINKAGE — GELİŞTİRME DENEYİ',report['status'],
        'Protokol: '+report['protocol_sha256']+' · Deney politika SHA: '+report['policy_sha256'],
        'Kohort SHA: '+report['cohort_sha256'], 'Sabit %50 aşağı revizyon sönümleme; yüksek tempo = eğitim geçmişi P75.',
        'Gerçek sonuçlar yalnız ölçümde; yeni geçmiş tahmini, kalibrasyon veya terfi yok.']
    for key in ('v1','v3','candidate'):
        m=report['metrics'][key];lines.append(f"{key.upper()} · n={m['n']} · toplam MAE {m['total_mae']:.2f} · bias {m['total_bias']:+.2f} · RMSE {m['total_rmse']:.2f} · takım MAE {m['team_mae']:.2f}")
        lines.append('Çeyrek MAE: '+' / '.join(f'{x:.2f}' for x in m['quarter_mae'])+' · Yarı MAE: '+' / '.join(f'{x:.2f}' for x in m['half_mae']))
    if not report['expected_11_matched']:lines.append('Uyarı: istenen 11 maçlık kohort doğrulanmadı; başarı iddiası yok.')
    lines.append('11 maç hedefi: '+('GEÇTİ — yalnız geliştirme örneği' if report['improvement_goal_met'] else 'GEÇMEDİ / DOĞRULANMADI'))
    for r in report['rows']:
        lines.append(f"{r['home']} – {r['away']} · {r['fixture_id'][:12]} · gerçek {r['actual_total']:.0f} | V1 {r['v1_total']:.2f} | V3 {r['v3_total']:.2f} | aday {r['candidate_total']:.2f}")
        if r['fixture_id'] in CRITICAL:
            t=r['terms']
            lines.append(f"Kritik: tempo {t['pace']:.2f}, P75 {t['high_pace_threshold']:.2f}, yüksek tempo {t['high_pace']}")
            lines.append('Gerçek takım skorları: '+'–'.join(f'{x:.0f}' for x in r['actual_team_scores'])+' · V3 '+'–'.join(f'{x:.2f}' for x in r['v3_team_scores']))
            for v in t['rate_contributions']:
                lines.append(f"{v['side']} · temel {v['neutral_rate']:.3f} · ev {v['home_rate']:+.3f} · kendi oran {v['own_rate']:+.3f} ({v['own_score_effect']:+.2f} sayı) · rakip oran {v['opponent_rate']:+.3f} ({v['opponent_score_effect']:+.2f} sayı) · 2Y pay {v['second_half_share']:.3f}")
                lines.append(f"Recency karşılaştırması (aynı geçmiş, eşit ağırlığa göre): tempo {v['recency_pace_score_contrast']:+.2f} sayı · 2Y profil {v['recency_profile_second_half_contrast']:+.2f} sayı; katsayı yeniden fit edilmedi.")
            lines.append('Gerçek 1–4Ç: '+' / '.join(f'{x:.0f}' for x in r['actual_quarter_totals'])+' · V3: '+' / '.join(f'{x:.2f}' for x in r['v3_quarter_totals']))
    lines.append('Terim katkıları aritmetik ayrıştırmadır; nedensellik kanıtı değildir. Bağımsız ileriye dönük doğrulama zorunlu.')
    return '\n'.join(lines)


def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('--protocol',required=True,type=Path);a.add_argument('--ledger',required=True,type=Path)
    a.add_argument('--json',action='store_true');args=a.parse_args()
    out=experiment(args.protocol,args.ledger)
    print(json.dumps(out,ensure_ascii=False,allow_nan=False) if args.json else render(out))


if __name__=='__main__':main()
