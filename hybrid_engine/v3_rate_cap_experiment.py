"""V3-RATE-CAP-V2: separate point-score development experiment.

Read only the already validated 11 paired publications from V3-SHRINK-2H.
No fit, network, historical forecast writing, production promotion or P0 changes.
The fixed caps are hypotheses, not estimated optimal values or probabilities.
"""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from core.team_identity import digest
from hybrid_engine import v3_shrink_experiment as prior
from hybrid_engine.paired_archive_audit import ReadOnlyAssessments
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from hybrid_engine.data import local_path

VERSION='V3-RATE-CAP-V2'
POLICY=dict(version=VERSION,individual_negative_rate_floor=-3.,
    combined_negative_rate_floor=-5.,maximum_negative_recovery_fraction=.5,
    maximum_rate_points_per_team=4.,second_half_remaining_gap_fraction=.5,
    maximum_total_points_per_team=6.,pace_gate=False,
    target='TOTAL_MAE',point_scores_only=True,automatic_promotion=False,
    prospective_validation_required=True)


def adjust(original,base,terms):
    """Only prematch point forecasts and fitted rate terms; never final scores."""
    a=np.asarray(original,dtype=float);b=np.asarray(base,dtype=float)
    if (a.shape!=(4,2) or b.shape!=(4,2) or not np.isfinite(a).all()
            or not np.isfinite(b).all() or np.any(a<0) or np.any(b<0)
            or np.any(b.sum(axis=0)<=0)):
        raise ValueError('RATE_CAP_QUARTER_INPUT')
    pace=float(terms['pace']);rates=terms['rate_contributions']
    if not 50<pace<160 or len(rates)!=2:
        raise ValueError('RATE_CAP_PACE_OR_RATE_INPUT')
    output=b.copy();audit=[]
    for side,label in enumerate(('home','away')):
        row=rates[side];own=float(row['own_rate']);opp=float(row['opponent_rate'])
        if row['side']!=label or not np.isfinite([own,opp]).all():
            raise ValueError('RATE_CAP_RATE_IDENTITY')
        # Negative mass only. A positive own/rival rate is never clipped.
        negative=np.minimum([own,opp],0.)
        after=np.maximum(negative,POLICY['individual_negative_rate_floor'])
        capped=max(float(after.sum()),POLICY['combined_negative_rate_floor'])
        restore=min(capped-float(negative.sum()),-float(negative.sum())*POLICY['maximum_negative_recovery_fraction'])
        # Convert per-100-possession coefficient change to points exactly once.
        rate_points=min(restore*pace/100,POLICY['maximum_rate_points_per_team'])
        output[:,side]+=rate_points*b[:,side]/b[:,side].sum()
        # No P75 gate; only remaining negative 3Q/4Q revisions. Count the
        # rate uplift against the same full-game revision budget first.
        full_gap=max(0.,float((a-b)[:,side].sum()))
        remaining_budget=max(0.,min(POLICY['maximum_total_points_per_team'],
            full_gap*POLICY['second_half_remaining_gap_fraction'])-rate_points)
        second=np.maximum(a[2:,side]-output[2:,side],0.)*POLICY['second_half_remaining_gap_fraction']
        wanted=float(second.sum())
        if wanted>remaining_budget:second*=remaining_budget/wanted
        output[2:,side]+=second
        audit.append(dict(side=label,negative_rate_mass=float(negative.sum()),
            individual_capped_negative_mass=float(after.sum()),combined_capped_negative_mass=capped,
            restored_rate_per_100=restore,rate_points=rate_points,
            additional_second_half_points=float(second.sum()),total_added_points=float((output-b)[:,side].sum()),
            original_downward_gap=full_gap))
    if not np.isfinite(output).all() or np.any(output<b-1e-10) or np.any((output-b).sum(axis=0)>POLICY['maximum_total_points_per_team']+1e-9):
        raise ValueError('RATE_CAP_SCORE_INVARIANT')
    return output,audit


def evaluate(folder,ledger):
    folder=local_path(folder)
    # Reuse the unchanged earlier experiment's exact timeline, source pin,
    # first publication and metric fingerprint validator. No subset selection.
    base=prior.experiment(folder,ledger)
    if not base['expected_11_matched'] or base['status']!='DEVELOPMENT_COHORT_MATCHED':
        raise ValueError('RATE_CAP_EXACT_11_REQUIRED')
    if len(base['rows'])!=11 or len({r['fixture_id'] for r in base['rows']})!=11:
        raise ValueError('RATE_CAP_EXACT_11_REQUIRED')
    registry=ReadOnlyAssessments(folder/'records')
    wanted={r['v3_sha256'] for r in base['rows']}
    candidates={}
    for entry in registry.records():
        p=entry['payload'];pin=digest(p)
        if pin in wanted:
            if pin in candidates:raise ValueError('RATE_CAP_DUPLICATE_PUBLICATION')
            candidates[pin]=p
    if set(candidates)!=wanted:raise ValueError('RATE_CAP_PUBLICATION_MISSING')
    report=RuntimeLedgerReports(ledger).read('NBA',archived_by=base['development_asof_utc'],settled_only=True,summarize=False)
    if report['status']!='VERIFIED_LIVE_REPORT':raise ValueError('RATE_CAP_ARCHIVE_UNVERIFIED')
    originals={}
    for r in report['forecasts']:
        key=(r['fixture_id'],r['snapshot_sha256'])
        if key in originals:raise ValueError('RATE_CAP_ORIGINAL_DUPLICATE')
        originals[key]=r
    pairs=[];rows=[]
    for old in base['rows']:
        r=originals[(old['fixture_id'],old['original_sha256'])]
        p=candidates[old['v3_sha256']];q=p['candidate'];t=p['fixture']
        if (t['fixture_id']!=r['fixture_id'] or p['original_snapshot_sha256']!=r['snapshot_sha256']
                or r['label_available_utc']>base['development_asof_utc']
                or p['protocol_sha256']!=base['protocol_sha256']):
            raise ValueError('RATE_CAP_ORIGINAL_OR_PROTOCOL_CONFLICT')
        v1=prior.quarter_array(r['predicted_quarters'],r['prediction'])
        v3=prior.quarter_array(q['quarters'],[q['home'],q['away']])
        v1_scores=np.asarray(r['prediction'],dtype=float);v3_scores=np.asarray([q['home'],q['away']],dtype=float)
        if np.any(v1.sum(axis=0)<=0) or np.any(v3.sum(axis=0)<=0):raise ValueError('RATE_CAP_EMPTY_PROFILE')
        a=v1*v1_scores/v1.sum(axis=0);b=v3*v3_scores/v3.sum(axis=0)
        # All candidate computation uses the authenticated prematch terms.
        # Actuals are read only after both alternatives have been calculated.
        shrink=prior.shrink(a,b,high_pace=old['terms']['high_pace'])
        candidate,trace=adjust(a,b,old['terms'])
        if (not np.allclose(shrink.sum(axis=0),old['candidate_team_scores'],atol=1e-9,rtol=0)
                or not np.allclose(shrink.sum(axis=1),old['candidate_quarter_totals'],atol=1e-9,rtol=0)):
            raise ValueError('RATE_CAP_PREVIOUS_EXPERIMENT_REPLAY_CONFLICT')
        actual=prior.quarter_array(np.asarray([r['actual_periods'][s][:4] for s in ('home','away')]).T,r['actual'])
        if (not np.array_equal(actual.sum(axis=0),old['actual_team_scores'])
                or not np.array_equal(actual.sum(axis=1),old['actual_quarter_totals'])
                or not np.allclose(v1_scores,old['v1_team_scores'],atol=1e-9,rtol=0)
                or not np.allclose(v3_scores,old['v3_team_scores'],atol=1e-9,rtol=0)):
            raise ValueError('RATE_CAP_SOURCE_REPLAY_CONFLICT')
        pairs.append(dict(v1=v1,v3=v3,candidate=candidate,v1_scores=v1_scores,
            v3_scores=v3_scores,candidate_scores=candidate.sum(axis=0),actual_quarters=actual))
        rows.append(dict(fixture_id=old['fixture_id'],home=old['home'],away=old['away'],
            actual_total=old['actual_total'],v1_total=old['v1_total'],v3_total=old['v3_total'],
            shrink_total=old['candidate_total'],rate_cap_total=float(candidate.sum()),
            rate_cap_error=float(candidate.sum()-actual.sum()),trace=trace,
            rate_cap_quarter_totals=candidate.sum(axis=1).tolist(),actual_quarter_totals=old['actual_quarter_totals']))
    metrics=prior.measures(pairs)
    for key in ('v1','v3'):
        if digest(metrics[key])!=digest(base['metrics'][key]):
            raise ValueError('RATE_CAP_BASE_METRIC_CONFLICT')
    metrics['shrink_2h']=base['metrics']['candidate'];metrics['rate_cap_v2']=metrics.pop('candidate')
    new=metrics['rate_cap_v2']
    return dict(format=VERSION,status='DEVELOPMENT_COHORT_MATCHED',metrics=metrics,rows=rows,
        protocol_sha256=base['protocol_sha256'],cohort_sha256=base['cohort_sha256'],
        prior_policy_sha256=base['policy_sha256'],policy=POLICY,policy_sha256=digest(POLICY),
        implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        development_asof_utc=base['development_asof_utc'],
        beats_v1=new['total_mae']<metrics['v1']['total_mae'],
        beats_v3=new['total_mae']<metrics['v3']['total_mae'],
        beats_shrink=new['total_mae']<metrics['shrink_2h']['total_mae'],
        prospective_validation=False,forecast_written=False,production_changed=False,
        automatic_promotion=False,api_requests=0)


def render(r):
    lines=['ZEYNAL | V3-RATE-CAP-V2 · AYRI GELİŞTİRME DENEYİ',
        r['status']+' · 11 maç · normal süre',
        'Kohort SHA: '+r['cohort_sha256'],'Protokol SHA: '+r['protocol_sha256'],
        'Politika SHA: '+r['policy_sha256'],
        'Oran tavanı: negatif tekil −3 / birleşik −5 (100 pozisyon başına); %50 geri alma, takım başına en fazla 4 sayı.',
        '2Y: kalan negatif revizyonun %50’si; tempo eşiği yok; toplam artış en fazla 6 sayı/takım.']
    names={'v1':'V1','v3':'V3','shrink_2h':'V3-SHRINK-2H','rate_cap_v2':VERSION}
    for key,name in names.items():
        m=r['metrics'][key]
        lines.append(f"{name} · n={m['n']} · toplam MAE {m['total_mae']:.2f} · bias {m['total_bias']:+.2f} · RMSE {m['total_rmse']:.2f} · takım MAE {m['team_mae']:.2f}")
        lines.append('1–4Ç MAE: '+' / '.join(f'{x:.2f}' for x in m['quarter_mae'])+' · 1/2Y: '+' / '.join(f'{x:.2f}' for x in m['half_mae']))
    lines.append('Geliştirme hedefi · V1 '+str(r['beats_v1'])+' · V3 '+str(r['beats_v3'])+' · SHRINK '+str(r['beats_shrink']))
    for row in r['rows']:
        lines.append(f"{row['home']} – {row['away']} · {row['fixture_id'][:12]} · gerçek {row['actual_total']:.0f} | V1 {row['v1_total']:.2f} | V3 {row['v3_total']:.2f} | SHRINK {row['shrink_total']:.2f} | RATE-CAP {row['rate_cap_total']:.2f}")
        if row['fixture_id'] in prior.CRITICAL:
            for t in row['trace']:
                lines.append(f"{t['side']} · negatif oran {t['negative_rate_mass']:+.2f} · geri alınan oran {t['restored_rate_per_100']:+.2f} · oran katkısı +{t['rate_points']:.2f} · ek 2Y +{t['additional_second_half_points']:.2f} · toplam +{t['total_added_points']:.2f}")
    lines.append('Yalnız geliştirme ölçümü. İleriye dönük kabul yok; güven endeksi yok. Arşiv, P0, üretim ve API kotası değiştirilmedi.')
    return '\n'.join(lines)


def main():
    a=argparse.ArgumentParser(description=__doc__);a.add_argument('--protocol',type=Path,required=True)
    a.add_argument('--ledger',type=Path,required=True);a.add_argument('--json',action='store_true')
    args=a.parse_args();r=evaluate(args.protocol,args.ledger)
    print(json.dumps(r,ensure_ascii=False,allow_nan=False) if args.json else render(r))


if __name__=='__main__':main()
