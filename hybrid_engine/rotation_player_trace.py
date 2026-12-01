import math
import numpy as np
from core.team_identity import digest
from hybrid_engine.rotation_efficiency import design, predict


def contribution_rows(model, pin, teams, rotations):
    """Exact additive decomposition of the existing pace × efficiency fit.

    The reference is the same fitted model with its player terms removed,
    not a refitted team-only model or a counterfactual player removal.
    Split each pace/rating interaction equally between both components.
    """
    forecast=predict(dict(payload=model,sha256=pin),*teams,rotations)
    n,m=len(model['teams']),len(model['players'])
    offset=1+2*n
    a=design(model['teams'],model['players'],*teams,*rotations,True)
    b=design(model['teams'],model['players'],teams[1],teams[0],rotations[1],rotations[0],False)
    pace=np.asarray(model['pace']['coefficients'],dtype=float)
    rating=np.asarray(model['rating']['coefficients'],dtype=float)
    xp=(a+b)/2
    p0=float(model['pace']['center']+xp[:offset]@pace[:offset])
    r0=np.array([model['rating']['center']+x[:offset]@rating[:offset] for x in (a,b)])
    dp=float(xp[offset:]@pace[offset:]); dr=np.array([x[offset:]@rating[offset:] for x in (a,b)])
    index={pid:i for i,pid in enumerate(model['players'])}
    rows=[]
    for side,rotation in enumerate(rotations):
        for pid,minutes in sorted(rotation.items(),key=lambda x:(-x[1],x[0])):
            i=index.get(pid)
            if i is None:
                pd=0.; rd=np.zeros(2)
            else:
                own,opp=offset+i,offset+m+i
                exposure=minutes/48
                pd=float(exposure*(pace[own]+pace[opp])/2)
                rd=np.array([rating[own],rating[opp]])*exposure
                if side==1:rd=rd[::-1]
            delta=(pd*(r0+dr/2)+rd*(p0+dp/2))/100
            rows.append(dict(side=side,player_id=pid,minutes=float(minutes),fitted=i is not None,
                             pace_term=pd,home_points=float(delta[0]),away_points=float(delta[1])))
    reference=p0*r0/100
    total=np.asarray([forecast['home'],forecast['away']])
    reconstructed=reference+np.array([[r['home_points'],r['away_points']] for r in rows]).sum(axis=0)
    if not np.isfinite(reconstructed).all() or not np.allclose(total,reconstructed,rtol=0,atol=1e-8):
        raise ValueError('ROTATION_PLAYER_TERM_DECOMPOSITION_MISMATCH')
    return reference.tolist(),rows


def player_trace(root,snapshot,receipt):
    """Read existing authenticated assets; no fitting or score mutation."""
    from pathlib import Path
    from hybrid_engine.rotation_periods import read
    from hybrid_engine.fixture_rotation_input import SOURCE,current_rotation
    from hybrid_engine.historical_five_score import rotation_from_summary
    p=receipt[3];root=Path(root)
    period=read(root,'period-score-',p['period_sha256'])
    factor=read(root,'factor-score-',period['factor_sha256'])
    if any(v['fixture_id']!=snapshot['fixture_id'] or v['original_snapshot_sha256']!=digest(snapshot) for v in (p,period,factor)):
        raise ValueError('ROTATION_PLAYER_TRACE_BINDING')
    model=read(root,'factor-model-',factor['model_sha256'])
    teams=[snapshot[s]['provider_id'] for s in ('home','away')]
    if factor.get('rotation_source')==SOURCE:
        rotations,expiry=current_rotation(root,snapshot,factor['rotation_sha256'],asof_utc=factor['generated_at_utc'])
        if expiry!=factor['rotation_valid_until_utc']:raise ValueError('ROTATION_PLAYER_TRACE_EXPIRY')
    else:
        if 'rotation_source' in factor:raise ValueError('ROTATION_PLAYER_TRACE_SOURCE')
        historical=read(root,'historical-five-',factor['rotation_sha256'])
        if (historical['fixture_id']!=snapshot['fixture_id'] or historical['original_snapshot_sha256']!=digest(snapshot)
                or [historical['teams'][s]['team_id'] for s in ('home','away')]!=teams):
            raise ValueError('ROTATION_PLAYER_TRACE_HISTORY')
        rotations=[rotation_from_summary(historical['teams'][s]) for s in ('home','away')]
    forecast=predict(dict(payload=model,sha256=factor['model_sha256']),*teams,rotations)
    if not all(math.isclose(forecast[k],factor['player_candidate'][k],rel_tol=0,abs_tol=1e-8) for k in ('home','away','total')):
        raise ValueError('ROTATION_PLAYER_TRACE_SCORE')
    reference,rows=contribution_rows(model,factor['model_sha256'],teams,rotations)
    return reference,rows,forecast
