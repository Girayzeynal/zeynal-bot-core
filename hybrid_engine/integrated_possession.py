"""Same possession law, two integration methods. No LLM or fixed score multiplier."""
import math
import time
import numpy as np
from hybrid_engine.data import Abstain
from hybrid_engine.distributions import Budget, Forecast, quarter_weights
from hybrid_engine.possession import PossessionLaw, _aggregate, _quarter_rate


def uniforms(n, seed, method):
    rng=np.random.default_rng(seed)
    if method=='MC':
        return rng.random((n,12))
    if method!='RQMC_HALTON':
        raise ValueError('UNKNOWN_SIMULATION_METHOD')
    out=np.zeros((n,12))
    for j,base in enumerate((2,3,5,7,11,13,17,19,23,29,31,37)):
        index=np.arange(1,n+1,dtype=np.int64)
        factor=1.
        while np.any(index):
            factor/=base
            out[:,j]+=factor*(index%base)
            index//=base
        out[:,j]=(out[:,j]+rng.random())%1
    return out


def inverse(cdf, u):
    return np.minimum(np.searchsorted(cdf,u,side='right'),len(cdf)-1)


def samples_for(law,rates,*,method,budget=Budget()):
    budget.validate();began=time.perf_counter()
    u=uniforms(budget.scenarios,budget.seed,method)
    paths=np.zeros((budget.scenarios,4,2),dtype=np.int32)
    for q in range(4):
        counts=inverse(np.cumsum(law.count_pmf),u[:,3*q])
        for s in range(2):
            kernel=rates[q][s].reward()
            power=np.array([1.])
            for n in range(int(counts.max())+1):
                mask=counts==n
                if np.any(mask):
                    cdf=np.cumsum(np.maximum(power,0))
                    cdf/=cdf[-1]
                    paths[mask,q,s]=inverse(cdf,u[mask,3*q+s+1])
                power=np.convolve(power,kernel)
        budget.check(began,(u,paths,counts))
    return paths


def paired_possession(cut,*,budget=Budget(seconds=5)):
    """Use observed complete regulation box scores, shared estimated possessions,
    opponent scoring rates, smoothed transition kernels and real quarter profiles.
    Do not multiply an already pace-dependent team score by another pace factor.
    """
    data={s:cut.features[s]['boxes'] for s in ('home','away')}
    if min(map(len,data.values()))<6:
        raise Abstain('INSUFFICIENT_REGULATION_BOX_HISTORY')
    counts={}
    entries={}
    for side,items in data.items():
        entries[side]=[]
        for r,b,own,other in items:
            if not b['regulation_eligible'] or any(len(r['periods'][s])!=4 for s in ('home','away')):
                raise ValueError('OVERTIME_BOX_IN_REGULATION_MODEL')
            if any(b[k]!=r[k] for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id')):
                raise ValueError('BOX_FIXTURE_BINDING')
            from hybrid_engine.boxes import checked_stats
            if any(checked_stats(b['teams'][s])!=b['teams'][s] or b['teams'][s]['points']!=sum(r['periods'][s]) for s in ('home','away')):
                raise ValueError('BOX_SCORE_CONFLICT')
            entries[side].append((b,own,other))
            counts[r['fixture_id']]=float(np.mean([b['teams'][s]['possessions_estimate'] for s in ('home','away')]))
    home=_aggregate(entries['home']+[(b,other,own) for b,own,other in entries['away']])
    away=_aggregate(entries['away']+[(b,other,own) for b,own,other in entries['home']])
    weights=quarter_weights(cut)
    ratios=4*weights/weights.sum(axis=0)
    rates=[[_quarter_rate(rate,ratios[q,s]) for s,rate in enumerate((home,away))] for q in range(4)]
    pace=float(np.mean(list(counts.values())))
    sd=float(np.std(list(counts.values()),ddof=1))
    law=PossessionLaw(rates,pace,sd,budget)
    result=[]
    for method in ('MC','RQMC_HALTON'):
        paths=samples_for(law,rates,method=method,budget=budget)
        # Both samplers estimate the same explicit law; analytic means preserve
        # exact score arithmetic. Do not attach law as Forecast.law, since that
        # would hide sampler discrepancies behind identical analytic probabilities.
        result.append(Forecast('INTEGRATED_POSSESSION_REWARD_V1',law.means,samples=paths,
            metadata=dict(method=method,seed=budget.seed,scenarios=len(paths),
                pace_mean=pace,pace_std=sd,box_games=len(counts),
                box_fixture_ids=sorted(counts),score_correlation=float(np.corrcoef(paths.sum(axis=1).T)[0,1]),
                pace_definition='BOX_ESTIMATE_NOT_MEASURED_PBP',
                quarter_dynamics='SHARED_PACE_WITHIN_QUARTER_INDEPENDENT_QUARTERS',
                analytic_winner=law.winner(),player_effect='NOT_APPLIED',
                parameter_uncertainty='NOT_INTEGRATED',calibration_status='NOT_CALIBRATED')))
    return tuple(result)

def hierarchical_pace_scores(cut):
    """One pace × hierarchical efficiency equation on verified box pairs.
    Existing ridge posterior uses team priors; historical point-level posterior
    is NOT multiplied into these rates. No fixed 220/160 score anchors.
    """
    from hybrid_engine.boxes import checked_stats
    from hybrid_engine.rotation_efficiency import ridge, POLICY
    from hybrid_engine.availability import effective_box_time
    from core.team_identity import digest
    boxes={}
    coverage={s:set() for s in ('home','away')}
    for side in coverage:
        for row,box,own,other in cut.features[side]['boxes']:
            if not box['regulation_eligible'] or effective_box_time(box)>cut.cutoff_utc:
                continue
            if any(box[k]!=row[k] for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id')):
                raise ValueError('PACE_BOX_FIXTURE_BINDING')
            if digest(box['source'])!=box['source_digest']:
                raise ValueError('PACE_BOX_SOURCE_PIN')
            for team_side in ('home','away'):
                stats=checked_stats(box['teams'][team_side])
                if stats!=box['teams'][team_side] or stats['points']!=sum(row['periods'][team_side][:4]):
                    raise ValueError('PACE_BOX_SCORE_CONFLICT')
            boxes[row['fixture_id']]=box
            coverage[side].add(row['fixture_id'])
    if min(map(len,coverage.values()))<2:
        raise Abstain('INSUFFICIENT_PAIRED_PACE_EFFICIENCY_HISTORY')
    teams=sorted({b[s+'_team_id'] for b in boxes.values() for s in ('home','away')})
    ix={t:i for i,t in enumerate(teams)};n=len(teams)
    def vector(own,other,home):
        x=np.zeros(1+2*n);x[0]=int(home)
        x[1+ix[own]]=1;x[1+n+ix[other]]=1
        return x
    px=[];py=[];rx=[];ry=[]
    for b in boxes.values():
        pace=float(np.mean([b['teams'][s]['possessions_estimate'] for s in ('home','away')]))
        if pace<=0:raise ValueError('NONPOSITIVE_PACE')
        h,a=(b[s+'_team_id'] for s in ('home','away'))
        v,w=vector(h,a,True),vector(a,h,False)
        px.append((v+w)/2);py.append(pace)
        rx.extend((v,w));ry.extend([100*b['teams'][s]['points']/pace for s in ('home','away')])
    if cut.target['home_team_id'] not in ix or cut.target['away_team_id'] not in ix:
        raise Abstain('PACE_TARGET_TEAM_NOT_IN_HISTORY')
    pfit=ridge(np.asarray(px),np.asarray(py),np.r_[1.,np.full(2*n,POLICY['pace_prior_team'])])
    rfit=ridge(np.asarray(rx),np.asarray(ry),np.r_[3.,np.full(2*n,POLICY['rating_prior_team'])])
    h,a=(cut.target[s+'_team_id'] for s in ('home','away'))
    v,w=vector(h,a,True),vector(a,h,False)
    pace=float(pfit['center']+np.dot((v+w)/2,pfit['coefficients']))
    ratings=np.array([rfit['center']+np.dot(x,rfit['coefficients']) for x in (v,w)])
    scores=pace*ratings/100
    if not np.isfinite(scores).all() or np.any(scores<=0) or pace<=0:
        raise Abstain('PACE_EFFICIENCY_PREDICTION_INVALID')
    weights=quarter_weights(cut)
    means=weights/weights.sum(axis=0)*scores
    return means,dict(pace_mean=pace,ratings=ratings.tolist(),box_games=len(boxes),
        box_fixture_ids=sorted(boxes),box_source_pins=sorted(b['source_digest'] for b in boxes.values()),
        pace_definition='BOX_ESTIMATE_NOT_MEASURED_PBP',model='HIERARCHICAL_RIDGE_PACE_AND_RATING',
        prior_scales={'pace_team':POLICY['pace_prior_team'],'rating_team':POLICY['rating_prior_team']},
        parameter_uncertainty='SCORE_LAW_SHRUNK_TO_SCORE_HIERARCHY_POSTERIOR',
        calibration_status='NOT_CALIBRATED')
