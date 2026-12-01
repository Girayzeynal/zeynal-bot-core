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
