"""Explicit uncalibrated five-minute point-count fallback; not a fitted OT model."""
import math
import numpy as np
from hybrid_engine.integrated_possession import uniforms

def poisson_cdf(rate):
    if not math.isfinite(rate) or not 0<rate<=100:
        raise ValueError('OT_RATE_INVALID')
    p=math.exp(-rate);cdf=[p]
    for k in range(1,512):
        p*=rate/k;cdf.append(cdf[-1]+p)
        if cdf[-1]>=1-1e-14:break
    cdf[-1]=1.
    return np.array(cdf)

def rate_paths(forecast,history,league,*,observed_periods=0):
    minutes={'NBA':48,'EUROLEAGUE':40,'EUROCUP':40}.get(league)
    # A verified history and an actual integer regulation sample law are required.
    if minutes is None or not history:
        return None,dict(status='NO_OBSERVED_TERMINATING_OT_LAW',observed_periods=observed_periods)
    paths=np.asarray(forecast.samples)
    if paths.ndim!=3 or paths.shape[1:]!=(4,2) or len(paths)==0 or np.any(paths<0) or not np.issubdtype(paths.dtype,np.integer):
        raise ValueError('OT_REGULATION_PATH_INVALID')
    rates=np.asarray(forecast.quarter_means).sum(axis=0)*5/minutes
    try:cdfs=[poisson_cdf(float(r)) for r in rates]
    except ValueError:return None,dict(status='OT_RATE_INVALID',observed_periods=observed_periods)
    scores=paths.sum(axis=1).copy()
    tied=scores[:,0]==scores[:,1];initial=int(tied.sum())
    # Draw new five-minute segments only for tied paths; never force a winner.
    for rnd in range(64):
        if not tied.any():break
        u=uniforms(len(scores),forecast.metadata['seed']+10000+rnd,forecast.metadata['method'])
        inc=np.stack([np.searchsorted(cdf,u[:,j],side='right') for j,cdf in enumerate(cdfs)],axis=1)
        scores[tied]+=inc[tied]
        tied=scores[:,0]==scores[:,1]
    if tied.any():return None,dict(status='OT_UNRESOLVED_PATHS',unresolved=int(tied.sum()))
    return scores,dict(status='RATE_OT_NOT_CALIBRATED',observed_periods=observed_periods,
        entered_overtime=initial,method='INDEPENDENT_POISSON_POINT_COUNT_5_MINUTE_PRIOR',
        regulation_minutes=minutes,rate_per_ot=rates.tolist(),
        home_win_probability=float(np.mean(scores[:,0]>scores[:,1])),
        away_win_probability=float(np.mean(scores[:,0]<scores[:,1])),
        home=float(scores[:,0].mean()),away=float(scores[:,1].mean()),total=float(scores.sum(axis=1).mean()))
