"""Time-ordered three-class regulation outcome calibration experiment.

Fit only on labels available strictly before a decision. No odds settlement,
no post-result fitting on the evaluated fixture, no automatic promotion.
"""
import math
from collections import defaultdict


TEMPERATURES=(.7,.85,1.,1.15,1.3,1.5,2.)


def probabilities(p,t):
    if len(p)!=3 or any(not math.isfinite(v) or v<0 or v>1 for v in p) or abs(sum(p)-1)>1e-6:
        raise ValueError("INVALID_THREE_CLASS_PROBABILITY")
    w=[max(v,1e-12)**(1/t) for v in p]
    return [v/sum(w) for v in w]


def label(a):
    return 0 if a[0]>a[1] else 2 if a[0]<a[1] else 1


def loss(p,y):
    return -math.log(max(p[y],1e-12))


def fit(history):
    if not history:return 1.
    return min(TEMPERATURES,key=lambda t:(sum(loss(probabilities(p,t),y) for p,y in history)
        +5*math.log(t)**2,abs(t-1)))


def trial(rows):
    from hybrid_engine.auto_audit_bridge import series,pin
    cohorts=defaultdict(lambda:defaultdict(list))
    excluded=0
    for r in rows:
        if r.get("actual") is None:continue
        p,a=series(r.get("winner"),3),series(r.get("actual"),2)
        g,b,s,l=(r.get(k) for k in ("prediction_generated_at_utc","first_archived_at_utc","fixture_start_utc","label_available_utc"))
        fid,model=pin(r.get("fixture_id")),pin(r.get("model_digest"))
        if (p is None or a is None or not fid or not model or
            r.get("eligible_for_live_performance",True) is not True or
            any(type(t) is not int for t in (g,b,s,l)) or not 0<g<=b<s<l):
            excluded+=1;continue
        try:probabilities(p,1.)
        except ValueError:
            excluded+=1;continue
        cohorts[model][fid].append((g,l,p,label(a)))
    groups=[]
    for model,fixtures in sorted(cohorts.items()):
        clean=[v[0] for v in fixtures.values() if len(v)==1]
        sums=[0.]*4;trained=0
        for g,l,p,y in clean:
            history=[(pp,yy) for gg,ll,pp,yy in clean if ll<g]
            t=fit(history);q=probabilities(p,t);trained+=bool(history)
            sums[0]+=sum((v-(i==y))**2 for i,v in enumerate(p))
            sums[1]+=sum((v-(i==y))**2 for i,v in enumerate(q))
            sums[2]+=loss(p,y);sums[3]+=loss(q,y)
        n=len(clean)
        if n:
            groups.append(dict(model_digest=model,n=n,with_prior=trained,
                duplicate_rows_excluded=sum(len(v) for v in fixtures.values() if len(v)!=1),
                baseline_brier=sums[0]/n,candidate_brier=sums[1]/n,
                baseline_log_loss=sums[2]/n,candidate_log_loss=sums[3]/n))
    return dict(status="PREQUENTIAL_TEMPERATURE_TRIAL_NOT_PROMOTED",cohorts=groups,
                excluded_rows=excluded,scope="REGULATION_HOME_TIE_AWAY_ONLY",
                automatic_promotion=False,market_probability_calibrated=False)


def forecast_candidate(rows,target,cutoff,version,model,raw):
    """Freeze an exploratory temperature fit at decision time, never replace raw.
    Exact model, season, league and primary ledger only. No historical backfill.
    """
    from core.league_identity import resolve_league
    from core.team_identity import digest
    from hybrid_engine.production_calibration import first_rows
    from hybrid_engine.auto_audit_bridge import series,pin
    raw=list(map(float,raw))
    probabilities(raw,1.)
    code=resolve_league(target['league']).code
    selected=[r for r in rows if r.get('league')==code and r.get('season')==target['season']
        and r.get('model_version')==version and r.get('model_digest')==model
        and r.get('fixture_id')!=target['fixture_id'] and r.get('memory_origin','PRIMARY')=='PRIMARY']
    fit_rows=[]
    for r in first_rows(selected,cutoff):
        q=series(r.get('winner'),3);a=series(r.get('actual'),2)
        if q is None or a is None or not pin(r.get('snapshot_sha256')) or not pin(r.get('fixture_id')):continue
        try:probabilities(q,1.)
        except ValueError:continue
        fit_rows.append((r,q,label(a)))
    fit_rows.sort(key=lambda x:(x[0]['prediction_generated_at_utc'],x[0]['fixture_id']))
    n=len(fit_rows)
    temperature=fit([(q,y) for r,q,y in fit_rows])
    return dict(status='FROZEN_TEMPERATURE_CANDIDATE_NOT_CALIBRATED' if n else 'NO_SAME_MODEL_PRIOR_LABELS',
        scope='REGULATION_HOME_TIE_AWAY_ONLY',fit_count=n,fit_cutoff_utc=cutoff,temperature=temperature,
        fit_latest_label_utc=max((r['label_available_utc'] for r,q,y in fit_rows),default=None),
        fit_sha256=digest([r['snapshot_sha256'] for r,q,y in fit_rows]),
        raw=raw,candidate=probabilities(raw,temperature) if n else None,
        automatic_promotion=False,market_probability_calibrated=False)


def frozen_review(rows,now):
    """Score only candidates actually frozen before tipoff, not retrospective fits."""
    from hybrid_engine.production_calibration import first_rows
    from core.team_identity import digest
    clean=[]
    for r in first_rows(rows,now):
        x=r.get('probability_candidate') or {}
        try:
            if (x.get('status')!='FROZEN_TEMPERATURE_CANDIDATE_NOT_CALIBRATED'
                or x.get('automatic_promotion') is not False or x.get('scope')!='REGULATION_HOME_TIE_AWAY_ONLY'
                or type(x['fit_count']) is not int or x['fit_count']<=0
                or not 0<x['fit_latest_label_utc']<x['fit_cutoff_utc']==r['prediction_generated_at_utc']
                or x['temperature'] not in TEMPERATURES):continue
            raw=x['raw'];q=x['candidate'];probabilities(q,1.)
            if any(abs(a-b)>1e-8 for a,b in zip(probabilities(raw,x['temperature']),q)):continue
            if len(r['winner'])!=3 or any(abs(a-b)>1e-8 for a,b in zip(raw,r['winner'])):continue
            y=label(r['actual'])
            clean.append((r,sum((v-(i==y))**2 for i,v in enumerate(raw)),
                sum((v-(i==y))**2 for i,v in enumerate(q)),loss(raw,y),loss(q,y)))
        except (ValueError,KeyError,TypeError,OverflowError):continue
    n=len(clean)
    return dict(n=n,baseline_brier=sum(x[1] for x in clean)/n if n else None,
        candidate_brier=sum(x[2] for x in clean)/n if n else None,
        baseline_log_loss=sum(x[3] for x in clean)/n if n else None,
        candidate_log_loss=sum(x[4] for x in clean)/n if n else None,
        snapshot_sha256=digest([x[0]['snapshot_sha256'] for x in clean]),
        automatic_promotion=False)
