"""Unweighted availability scenarios using existing fitted score and period models.

No probabilities assigned to player availability. No first-forecast writes.
All scenarios use the same verified historical rotation and fitted model pins.
"""
from itertools import product
import time
from core.team_identity import digest
from hybrid_engine.data import Abstain
from hybrid_engine.player_minutes import capped_rotation, official_two_way_assignment
from hybrid_engine.rotation_periods import read, predict as period_predict
from hybrid_engine.rotation_efficiency import predict as factor_predict
from hybrid_engine.rotation_joint import simulate
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS


def exposure_cases(scenario, review, now, maximum_uncertain=6):
    fixed, uncertain, weights = {}, [], {}
    for side in ('home','away'):
        team = scenario['teams'][side]
        weights[side] = team['baseline_hypothetical_minutes']
        records = {}
        for row in review['records']:
            if row['team_id'] == team['team_id']:
                records.setdefault(row['player_id'], []).append(row)
        fixed[side] = set()
        for pid, rows in sorted(records.items()):
            states = {r['status'] for r in rows}
            sources = {r['source'] for r in rows}
            if states <= {'Out','Suspended'} and (
                sources >= {'ESPN','NBA_OFFICIAL_PDF'} or official_two_way_assignment(review,rows,now)):
                fixed[side].add(pid)
            elif states != {'Available'}:
                if pid not in weights[side] or weights[side][pid] <= 0:
                    raise Abstain('UNCERTAIN_PLAYER_WITHOUT_POSITIVE_HISTORY')
                uncertain.append((side,pid))
        # No zero-minute claim for an unobserved current player: disclose the
        # historical support gap; do not create an apparently complete lineup.
        if set(team['unseen_current_roster_players'])-fixed[side]:
            raise Abstain('CONDITIONAL_UNSEEN_PLAYER_HISTORY')
    if len(uncertain)>maximum_uncertain:
        raise Abstain('CONDITIONAL_SCENARIO_COUNT_LIMIT')
    for bits in product((False,True), repeat=len(uncertain)):
        excluded={side:set(v) for side,v in fixed.items()}
        assumptions=[]
        for (side,pid), plays in zip(uncertain,bits):
            assumptions.append(dict(side=side,player_id=pid,plays=plays))
            if not plays:excluded[side].add(pid)
        rotations=[]
        try:
            for side in ('home','away'):
                w=weights[side];ids=sorted(w)
                rotations.append(dict(zip(ids,capped_rotation([0 if p in excluded[side] else w[p] for p in ids]))))
        except Abstain:
            rotations=None
        yield assumptions,rotations


def score_cases(snapshot,scenario,review,folder,receipt,*,now):
    from hybrid_engine.rotation_periods import VERSION as PERIOD_VERSION
    from hybrid_engine.rotation_efficiency import VERSION as FACTOR_VERSION
    p=receipt[3]; original=digest(snapshot);tip=snapshot['fixture_start_utc']
    if (scenario['fixture_id']!=snapshot['fixture_id'] or scenario['original_snapshot_sha256']!=original
        or scenario['source_review_sha256']!=digest(review) or p['original_snapshot_sha256']!=original
        or p['fixture_id']!=snapshot['fixture_id'] or p['fixture_start_utc']!=tip
        or not snapshot['prediction_generated_at_utc']<=receipt[0]<=now
        or not scenario['generated_at_utc']<=now<min(review['valid_until_utc'],tip-PREMATCH_MINIMUM_LEAD_SECONDS)):
        raise Abstain('CONDITIONAL_SCORE_BINDING_OR_CLOCK')
    period=read(folder,'period-score-',p['period_sha256'])
    factor=read(folder,'factor-score-',period['factor_sha256'])
    if any(v['fixture_id']!=snapshot['fixture_id'] or v['original_snapshot_sha256']!=original for v in (period,factor)):
        raise ValueError('CONDITIONAL_MODEL_FIXTURE_BINDING')
    fpin,ppin=factor['model_sha256'],period['model_sha256']
    fm=read(folder,'factor-model-',fpin);pm=read(folder,'period-model-',ppin)
    for model,version in ((fm,FACTOR_VERSION),(pm,PERIOD_VERSION)):
        if (model['format']!=version or model['season']!=snapshot['season'] or
                model['cutoff_utc']>receipt[0] or snapshot['fixture_id'] in model['training_fixture_ids']):
            raise ValueError('CONDITIONAL_MODEL_TRAINING_BINDING')
    pool=read(folder,'joint-pool-',p['residual_pool_sha256'])
    teams=[snapshot[s]['provider_id'] for s in ('home','away')]
    cases=[]
    for assumptions,rotations in exposure_cases(scenario,review,now):
        if int(time.time())>=min(review['valid_until_utc'],tip-PREMATCH_MINIMUM_LEAD_SECONDS):
            raise Abstain('CONDITIONAL_SCORE_WINDOW_CLOSED')
        if rotations is None:
            cases.append(dict(assumptions=assumptions,status='INSUFFICIENT_REPLACEMENT_HISTORY'))
            continue
        scores=factor_predict(dict(payload=fm,sha256=fpin),*teams,rotations)
        q=period_predict(dict(payload=pm,sha256=ppin),*teams,rotations,[scores['home'],scores['away']])
        sim=simulate(q['quarters'],pool)
        cases.append(dict(assumptions=assumptions,status='SCORED',minutes=rotations,
            scores=scores,quarters=q['quarters'],simulation=sim))
    if not any(c['status']=='SCORED' for c in cases):
        raise Abstain('NO_FEASIBLE_CONDITIONAL_SCORE_SCENARIO')
    return dict(format='NBA_CONDITIONAL_SCORE_V1',status='UNWEIGHTED_CONDITIONAL_SCORE_SCENARIOS',
        fixture_id=snapshot['fixture_id'],original_snapshot_sha256=original,
        source_review_sha256=digest(review),conditional_rotation_sha256=digest(scenario),
        rotation_receipt_sha256=receipt[2],factor_model_sha256=fpin,period_model_sha256=ppin,
        generated_at_utc=now,valid_until_utc=min(review['valid_until_utc'],tip-PREMATCH_MINIMUM_LEAD_SECONDS),
        cases=cases,availability_probability=None,calibrated=False,
        forecast_changed=False,production_enabled=False)


def capture(snapshot,scenario,review,folder,*,now):
    from hybrid_engine.rotation_premium import lookup
    from hybrid_engine.boxes import publish_json
    ledger=folder.parent/'live-nba/nba-hybrid.sqlite'
    receipt=lookup(folder,ledger,snapshot,now)
    if receipt is None:
        raise Abstain('CONDITIONAL_FITTED_ROTATION_NOT_READY')
    report=score_cases(snapshot,scenario,review,folder,receipt,now=now)
    pin=digest(report)
    publish_json(folder/('conditional-score-'+pin+'.json'),dict(payload=report,sha256=pin))
    return dict(status=report['status'],sha256=pin,scenario_count=len(report['cases']),
        valid_until_utc=report['valid_until_utc'],
        blocked_count=sum(c['status']!='SCORED' for c in report['cases']),
        cases=[dict(assumptions=c['assumptions'],home=c['scores']['home'],away=c['scores']['away'],
            total=c['scores']['total'],quarters=c['quarters']) for c in report['cases'] if c['status']=='SCORED'],
        score_computed=True,calibrated=False,production_enabled=False)
