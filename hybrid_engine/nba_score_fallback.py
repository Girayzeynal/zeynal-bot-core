"""NBA current score when a verified fixture has too little usable box history."""
import time

import numpy as np

from core.team_identity import digest
from hybrid_engine.adaptive_models import checked_rows
from hybrid_engine.data import STRICT, Abstain, available_at
from hybrid_engine.distributions import Forecast
from hybrid_engine.nba_dynamic import POLICY as BOX_POLICY, _normals
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

VERSION = 'NBA_REGULATION_TOTAL_SHRINKAGE'
BOX_SHORTAGE = frozenset({
    'DYNAMIC_THIRTY_NATIVE_BOX_GAMES_REQUIRED',
    'DYNAMIC_EFFECTIVE_RECENT_SAMPLE_TOO_SMALL',
    'DYNAMIC_RECENT_TEAM_HISTORY_REQUIRED',
})
POLICY = dict(original_total_weight=.5, minimum_results=30, minimum_team_results=6,
              maximum_team_age_days=14, covariance_shrinkage=.5, scenarios=10000, seed=20261118)


def fit(cohort, *, cutoff_utc):
    rows = checked_rows(cohort, cutoff_utc)
    if any(row['league'] != 'NBA' for row in rows):
        raise ValueError('SCORE_FALLBACK_NBA_ONLY')
    if len(rows) > BOX_POLICY['maximum_history_games']:
        raise Abstain('SCORE_FALLBACK_HISTORY_BUDGET')
    if len(rows) < POLICY['minimum_results']:
        raise Abstain('SCORE_FALLBACK_INSUFFICIENT_REGULATION_RESULTS')
    points = np.array([[row['periods'][side][:4] for side in ('home', 'away')]
                       for row in rows], dtype=float).transpose(0, 2, 1)
    average = points.mean(axis=0)
    if np.any(average.sum(axis=0) <= 0):
        raise ValueError('SCORE_FALLBACK_INVALID_PERIOD_PROFILE')
    covariance = np.cov(points.reshape(-1, 8), rowvar=False)
    shrink = POLICY['covariance_shrinkage']
    covariance = (1 - shrink) * covariance + shrink * np.diag(np.diag(covariance)) + np.eye(8)
    team_starts = {}
    for row in rows:
        for side in ('home', 'away'):
            team_starts.setdefault(row[side + '_team_id'], []).append(row['fixture_start_utc'])
    payload = dict(format=VERSION, policy=POLICY, season=rows[0]['season'],
                   cutoff_utc=cutoff_utc, prepared_at_utc=int(time.time()),
                   training_available_max=max(available_at(row, STRICT) for row in rows),
                   training_ids=sorted(row['fixture_id'] for row in rows),
                   training_sha256=digest([
                       (row['fixture_id'], row['source_catalog_sha256'], available_at(row, STRICT))
                       for row in rows]),
                   team_starts=team_starts,
                   league_total_median=float(np.median(points.sum(axis=(1, 2)))),
                   quarter_profile=(average / average.sum(axis=0)).tolist(),
                   quarter_covariance=covariance.tolist(), production_enabled=False)
    return dict(payload=payload, sha256=digest(payload))


def _checked_fit(wrapper, target, cutoff_utc, reason):
    p = wrapper['payload']
    if (digest(p) != wrapper['sha256'] or p['format'] != VERSION or p['policy'] != POLICY
            or p['production_enabled'] is not False):
        raise ValueError('SCORE_FALLBACK_MODEL_PIN')
    if not (0 < p['training_available_max'] <= p['cutoff_utc'] <= cutoff_utc
            < target['fixture_start_utc'] - PREMATCH_MINIMUM_LEAD_SECONDS):
        raise Abstain('SCORE_FALLBACK_MODEL_OR_PREMATCH_CLOCK')
    if ((target['league'], target['season']) != ('NBA', p['season'])
            or target['fixture_id'] in p['training_ids'] or reason not in BOX_SHORTAGE):
        raise ValueError('SCORE_FALLBACK_SCOPE_CONFLICT')
    for side in ('home', 'away'):
        starts = p['team_starts'].get(target[side + '_team_id'], [])
        if (len(starts) < POLICY['minimum_team_results'] or
                cutoff_utc - max(starts) > POLICY['maximum_team_age_days'] * 86400):
            raise Abstain('SCORE_FALLBACK_RECENT_TEAM_RESULTS_REQUIRED')
    return p


def predict(wrapper, target, original_scores, *, cutoff_utc, reason):
    p = _checked_fit(wrapper, target, cutoff_utc, reason)
    if not p['cutoff_utc'] <= p['prepared_at_utc'] <= cutoff_utc <= int(time.time()):
        raise Abstain('SCORE_FALLBACK_MODEL_OR_PREMATCH_CLOCK')
    if int(time.time()) >= target['fixture_start_utc'] - PREMATCH_MINIMUM_LEAD_SECONDS:
        raise Abstain('SCORE_FALLBACK_MODEL_OR_PREMATCH_CLOCK')
    return _simulate(wrapper, original_scores, reason)


def historical_replay(wrapper, target, original_scores, *, origin_utc, reason):
    """Replay the same mathematics with archived pre-origin training results."""
    p = _checked_fit(wrapper, target, origin_utc, reason)
    if not origin_utc < p['prepared_at_utc'] <= int(time.time()) or target['fixture_start_utc'] >= int(time.time()):
        raise Abstain('SCORE_FALLBACK_HISTORICAL_ORIGIN_INVALID')
    forecast = _simulate(wrapper, original_scores, reason)
    forecast.metadata.update(historical_replay=True, verified_asof_origin_utc=origin_utc)
    return forecast


def _simulate(wrapper, original_scores, reason):
    p = wrapper['payload']
    original_weight = POLICY['original_total_weight']
    original = np.asarray(original_scores, dtype=float)
    if original.shape != (2,) or not np.isfinite(original).all() or np.any(original <= 0):
        raise ValueError('SCORE_FALLBACK_ORIGINAL_SCORE_INVALID')
    # The median is the constant which minimizes absolute error. Contract the
    # uncertain total towards it without changing the original expected margin.
    adjustment = (1 - original_weight) * (p['league_total_median'] - original.sum()) / 2
    scores = original + adjustment
    if np.any(scores < 50) or np.any(scores > 180):
        raise Abstain('SCORE_FALLBACK_SCORE_OUT_OF_RANGE')
    quarters = np.asarray(p['quarter_profile']) * scores
    normals = _normals(POLICY['scenarios'], 'RQMC_HALTON_8D', POLICY['seed'])
    noise = normals @ np.linalg.cholesky(np.asarray(p['quarter_covariance'])).T
    samples = np.maximum(0, np.rint(quarters.reshape(8) + noise)).astype(np.int32).reshape(-1, 4, 2)
    return Forecast(VERSION, quarters, samples=samples, metadata=dict(
        model_sha256=wrapper['sha256'], fit_cutoff_utc=p['cutoff_utc'],
        method='RQMC_HALTON_8D', scenarios=POLICY['scenarios'], seed=POLICY['seed'],
        fallback_reason=reason, original_margin_retained=True,
        league_total_median=p['league_total_median'], original_total=float(original.sum()),
        training_games=len(p['training_ids']), deterministic_period_allocation=False,
        period_covariance='SHRUNK_EMPIRICAL_REGULATION_PERIODS',
        calibration_status='NOT_CALIBRATED', confidence_index=None, measured_pbp=False,
        player_effects=False, rest_effects=False, travel_effects=False))
