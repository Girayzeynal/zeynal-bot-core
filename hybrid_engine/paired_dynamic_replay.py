"""Chronological NBA and European replay using explicit native receipts."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import mean

from core.team_identity import digest
from hybrid_engine import nba_dynamic, nba_score_fallback
from hybrid_engine.availability import effective_box_time
from hybrid_engine.chronological_engine_study import corpus, _metrics, _record
from hybrid_engine.data import STRICT, Abstain, available_at, feature_cut, local_path, metadata, regulation
from hybrid_engine.models import HierarchicalStrength
from hybrid_engine.distributions import Budget
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS


def at(cohort, cutoff):
    eligible = []
    for versions in cohort:
        past = [r for r in versions if r['fixture_start_utc'] < available_at(r,STRICT) <= cutoff
                and regulation(r) is not None]
        if not past:
            continue
        exact = max(past, key=lambda r:(available_at(r,STRICT),r['source_catalog_sha256']))
        boxes = [b for r in versions for b in r.get('box_versions',())
                 if b['regulation_eligible'] and effective_box_time(b) <= cutoff]
        if boxes:
            exact = exact.copy()
            exact['box'] = max(boxes, key=effective_box_time)
        eligible.append(exact)
    return eligible


def replay(cohort):
    first, dynamic, failed = [], [], Counter()
    models = {}
    checked = 0
    for versions in cohort:
        truth = max(versions, key=lambda r:(r['ingested_at_utc'],r['source_catalog_sha256']))
        if not truth.get('periods') or regulation(truth) is None:
            continue
        checked += 1
        tip = truth['fixture_start_utc']
        origin = tip-PREMATCH_MINIMUM_LEAD_SECONDS-1
        day = (origin+10800)//86400
        cutoff = day*86400-10800
        try:
            if day not in models:
                history = at(cohort,cutoff)
                try:
                    if len(history)<30:
                        raise Abstain('WALKFORWARD_THIRTY_ASOF_RESULTS_REQUIRED')
                    fitted = nba_dynamic.fit([[row] for row in history],cutoff_utc=cutoff)
                    frozen = HierarchicalStrength().fit(history,cutoff_utc=cutoff,mode=STRICT)
                    models[day] = (fitted,frozen,history)
                except Abstain as exc:
                    models[day] = exc
            prepared = models[day]
            if isinstance(prepared,Abstain):
                raise prepared
            fitted,frozen,history = prepared
            cut = feature_cut([[r] for r in history],truth,mode=STRICT)
            v3 = nba_dynamic.historical_replay(fitted,cut.target,origin_utc=origin)
            v1 = frozen.predict(cut, method='RQMC_HALTON', budget=Budget(seconds=5), bounded_workspace=True)
        except Abstain as exc:
            failed[str(exc)] += 1
            continue
        line = round(v1.scores.sum())+.5
        first.append(_record(v1,cut,truth,'TEST',line,0,frozen.training_ids))
        dynamic.append(_record(v3,cut,truth,'TEST',line,0,fitted['payload']['training_ids']))
    return dict(format='STRICT_PAIRED_DYNAMIC_WALKFORWARD_V1',eligible_final_targets=checked,
                abstentions=dict(failed),matched=len(dynamic),
                v1_kernel=_metrics(first),v3=_metrics(dynamic),prospective_publications=0,
                market_fixture_count=0,
                average_v3_pace=mean(r['prediction']['metadata']['box_pace'] for r in dynamic) if dynamic else None)


def replay_score_fallback(cohort, holdout, frozen, *, training_cutoff):
    """Retrospective comparison on finals excluded from both frozen fits."""
    from hybrid_engine.three_axis_research import _point_metrics

    history = [[row] for row in at(cohort, training_cutoff)]
    fallback = nba_score_fallback.fit(history, cutoff_utc=training_cutoff)
    dynamic = None
    fit_issue = None
    try:
        dynamic = nba_dynamic.fit(history, cutoff_utc=training_cutoff)
    except Abstain as exc:
        if str(exc) not in nba_score_fallback.BOX_SHORTAGE:
            raise
        fit_issue = str(exc)
    training = set(fallback['payload']['training_ids']) | set(frozen.model.training_ids)
    pairs, excluded = [], Counter()
    starts = set()
    for versions in holdout:
        truth = max(versions, key=lambda r: (available_at(r, STRICT), r['source_catalog_sha256']))
        target = metadata(truth)
        start = target['fixture_start_utc']
        origin = start - PREMATCH_MINIMUM_LEAD_SECONDS - 1
        actual = regulation(truth)
        if target['fixture_id'] in training or origin < max(training_cutoff, frozen.payload['prepared_at_utc']):
            excluded['TRAINING_OR_BEFORE_CUTOFF'] += 1
            continue
        if actual is None:
            excluded['NO_VERIFIED_REGULATION_FINAL'] += 1
            continue
        vectors = [frozen.model._vector(target[side + '_team_id'], target[other + '_team_id'], side == 'home')[0]
                   for side, other in (('home', 'away'), ('away', 'home'))]
        scores = [float(v @ frozen.model.coefficients) for v in vectors]
        # The unchanged V3 prediction is preferred if it can score this fixture
        # from the same pre-cutoff history. Measure the repair only on gaps.
        issue = fit_issue
        if dynamic is not None:
            try:
                nba_dynamic.historical_replay(dynamic, target, origin_utc=origin)
            except Abstain as exc:
                issue = str(exc)
            else:
                excluded['BOX_MODEL_ALREADY_AVAILABLE'] += 1
                continue
        if issue not in nba_score_fallback.BOX_SHORTAGE:
            excluded[issue] += 1
            continue
        try:
            repaired = nba_score_fallback.historical_replay(
                fallback, target, scores, origin_utc=origin, reason=issue)
        except Abstain as exc:
            excluded[str(exc)] += 1
            continue
        pair = dict(forecast_before=scores, forecast_candidate=repaired.scores.tolist(),
                    regulation_actual=actual)
        starts.add((start+10800)//86400)
        pairs.append(pair)
    return dict(format='NBA_SCORE_FALLBACK_FIXED_CUTOFF_REPLAY_V1', training_cutoff_utc=training_cutoff,
                frozen_model_sha256=frozen.digest, training_games=len(history),
                native_box_training_games=None if dynamic is None else len(dynamic['payload']['training_ids']),
                fallback_training_sha256=fallback['payload']['training_sha256'],
                tested_finals=len(pairs), istanbul_day_groups=len(starts),
                score_components=_point_metrics(pairs), exclusions=dict(excluded),
                live_publications=0, production_changed=False)


def replay_europe_periods(before, after, *, league, year):
    """Evaluate allocation only, with the same pregame identities and score draws."""
    import numpy as np
    from hybrid_engine.europe_current_team import period_paths
    from hybrid_engine.europe_models import catalog, past_rows
    from hybrid_engine.distributions import Forecast
    from hybrid_engine.intervals import empirical_coverage, prediction_intervals
    from hybrid_engine.live_metrics import interval_scores

    first, last = [catalog(r, league, year, max_age=None) for r in (before, after)]
    cutoff = before['ingested_at_utc']
    if after['ingested_at_utc'] <= cutoff:
        raise ValueError('EUROPE_REPLAY_FINAL_RECEIPT_MUST_FOLLOW_FIT')
    rows = past_rows(first, cutoff)
    model = HierarchicalStrength().fit(rows, cutoff_utc=cutoff, mode=STRICT)
    scheduled = {v['canonical_id'] for v in first['payload']['fixtures'] if not v['completed']
                 and v['start_ts_utc'] > cutoff + PREMATCH_MINIMUM_LEAD_SECONDS}
    original, empirical, totals, games, rejected = [], [], [], set(), Counter()
    for truth in past_rows(last, after['ingested_at_utc']):
        fid = truth['fixture_id']
        if fid in model.training_ids:
            continue
        if fid not in scheduled:
            rejected['NOT_IN_PRE_CUTOFF_SCHEDULE'] += 1
            continue
        try:
            cut = feature_cut([[row] for row in rows], metadata(truth), mode=STRICT)
            baseline = model.predict(cut, method='RQMC_HALTON', bounded_workspace=True)
            samples = period_paths(baseline, cut.history)
        except Abstain as exc:
            rejected[str(exc)] += 1
            continue
        candidate = Forecast(baseline.model, samples.mean(axis=0), samples=samples)
        if not np.array_equal(baseline.samples.sum(axis=1), candidate.samples.sum(axis=1)):
            raise ValueError('EUROPE_REPLAY_FULL_SCORE_PATH_CONFLICT')
        original.append((prediction_intervals(baseline), truth['periods']))
        empirical.append((prediction_intervals(candidate), truth['periods']))
        totals.append(float(samples.sum(axis=(1, 2)).mean()) - sum(regulation(truth)))
        games.add((truth['fixture_start_utc']+10800)//86400)
    return dict(format='EUROPE_FIXED_CUTOFF_PERIOD_REPLAY_V1', league=league, year=year,
                fit_cutoff_utc=cutoff, training_games=len(rows), paired_finals=len(totals),
                istanbul_day_groups=len(games), exclusions=dict(rejected),
                full_game_total_mae=mean(map(abs, totals)) if totals else None,
                unchanged_score_paths=True,
                fixed=dict(coverage=empirical_coverage(original), scores=interval_scores(original)),
                empirical=dict(coverage=empirical_coverage(empirical), scores=interval_scores(empirical)),
                source_receipt_pins=[digest(r) for r in (before, after)], prospective_publications=0)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipts-directory',type=Path)
    parser.add_argument('--year',type=int,required=True)
    parser.add_argument('--score-fallback-holdout-directory',type=Path)
    parser.add_argument('--frozen-model',type=Path)
    parser.add_argument('--frozen-model-sha256')
    parser.add_argument('--training-cutoff-utc',type=int)
    parser.add_argument('--europe-league',choices=('EUROLEAGUE','EUROCUP'))
    parser.add_argument('--europe-training-receipt',type=Path)
    parser.add_argument('--europe-final-receipt',type=Path)
    options=parser.parse_args()
    if options.europe_league:
        if not (options.europe_training_receipt and options.europe_final_receipt):
            parser.error('European replay requires both training and final receipts')
        before,after=[json.loads(local_path(path).read_text()) for path in
                      (options.europe_training_receipt,options.europe_final_receipt)]
        print(json.dumps(replay_europe_periods(before,after,league=options.europe_league,year=options.year)))
        return
    if options.receipts_directory is None:
        parser.error('NBA replay requires --receipts-directory')
    files=sorted(local_path(options.receipts_directory).glob('*.json'))
    native=[json.loads(p.read_text()) for p in files if p.name!='capture-summary.json']
    cohort,rejections=corpus(native,year=options.year)
    if options.score_fallback_holdout_directory is not None:
        from hybrid_engine.live_nba import PreparedBayes
        if not (options.frozen_model and options.frozen_model_sha256 and options.training_cutoff_utc):
            parser.error('score fallback requires the frozen artifact, its trusted SHA and a fixed training cutoff')
        holdout_receipts=[json.loads(p.read_text()) for p in
                          sorted(local_path(options.score_fallback_holdout_directory).glob('*.json'))]
        holdout,_=corpus(holdout_receipts,year=options.year)
        frozen=PreparedBayes(options.frozen_model,trusted_sha256=options.frozen_model_sha256)
        report=replay_score_fallback(cohort,holdout,frozen,training_cutoff=options.training_cutoff_utc)
        report['holdout_receipts_sha256']=[digest(r) for r in holdout_receipts]
    else:
        report=replay(cohort)
    print(json.dumps(dict(report, source_sha256=[digest(r) for r in native],box_rejections=rejections)))


if __name__=='__main__':
    main()
