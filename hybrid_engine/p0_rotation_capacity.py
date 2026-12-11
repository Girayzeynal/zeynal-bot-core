"""Isolated research alternative: observed role capacities, not medical/lineup proof."""
import math


def bounded_minutes(base, maxima, excluded=()):
    """Proportional redistribution with observed same-team six-game maxima.

    The sample maximum is a conservative scenario bound, not a physiological
    or future hard limit. Never create history for an unseen player. If known
    capacity cannot cover 240, abstain instead of silently loosening bounds.
    """
    excluded=set(excluded)
    if (not isinstance(base,dict) or not isinstance(maxima,dict) or not excluded<=set(base)
            or any(not isinstance(p,str) or not p.isdigit() for p in base)
            or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=48+1e-8
                   for v in base.values())
            or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=48+1e-8
                   for v in maxima.values())
            or abs(sum(base.values())-240)>1e-6):
        raise ValueError('P0_CAPACITY_INPUT_INVALID')
    caps={p:min(48.,float(maxima.get(p,0))) if p not in excluded and base[p]>0 else 0.
          for p in sorted(base)}
    capacity=sum(caps.values())
    result=dict(policy='SIX_ADMITTED_SAME_TEAM_BOX_MAXIMUM_V1',
        capacity_minutes=capacity,excluded=sorted(excluded),caps=caps,
        selected_score_changed=False,calibration_status='NOT_CALIBRATED')
    if capacity<240-1e-8:
        return dict(result,status='INSUFFICIENT_OBSERVED_ROTATION_CAPACITY',
            missing_minutes=240-capacity,minutes=None)
    active={p for p,v in caps.items() if v>0};out=dict.fromkeys(caps,0.)
    remaining=240.
    while active and remaining>1e-9:
        ordered=sorted(active)
        weight=sum(base[p] for p in ordered)
        proposal={p:remaining*base[p]/weight for p in ordered}
        hit=[p for p in ordered if proposal[p]>caps[p]]
        if not hit:
            out.update(proposal);remaining=0.;break
        for p in hit:
            out[p]=caps[p];active.remove(p);remaining-=out[p]
    if (abs(sum(out.values())-240)>1e-6 or any(v<0 or v>caps[p]+1e-8 for p,v in out.items())
            or any(out[p]!=0 for p in excluded)):
        raise ValueError('P0_CAPACITY_CONSERVATION_FAILED')
    return dict(result,status='BOUNDED_HISTORICAL_SCENARIO_NOT_SCORE_INPUT',minutes=out)


