"""Reuse the European team fit and redistribute its full-game samples across periods."""
from dataclasses import replace
import time

import numpy as np

from core.team_identity import digest
from hybrid_engine import adaptive_models
from hybrid_engine.data import STRICT, Abstain, feature_cut
from hybrid_engine.distributions import Forecast
from hybrid_engine.models import HierarchicalStrength
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS


def fit(cohort, *, league, season, cutoff_utc):
    if not cohort:
        raise Abstain('CURRENT_EUROPE_REGULATION_HISTORY_UNAVAILABLE')
    rows = adaptive_models.checked_rows(cohort, cutoff_utc)
    model = HierarchicalStrength().fit(rows, cutoff_utc=cutoff_utc, mode=STRICT)
    if model.identity != (league, season) or league not in ('EuroLeague', 'EuroCup'):
        raise ValueError('CURRENT_EUROPE_TEAM_FIT_SCOPE')
    payload = dict(format=adaptive_models.VERSION, league=league, season=season,
                   cutoff_utc=cutoff_utc, prepared_at_utc=int(time.time()), team=model.artifact(),
                   training_rows=rows, training_ids=model.training_ids, production_enabled=False,
                   box_team=None)
    return dict(payload=payload, sha256=digest(payload))


def period_paths(forecast, rows):
    """Resample paired quarter shares, conditional on each simulated score pair."""
    observed = np.asarray([[row['periods'][side][:4] for side in ('home', 'away')]
                           for row in rows], dtype=float).transpose(0, 2, 1)
    observed = observed[(observed.sum(axis=1) > 0).all(axis=1)]
    if len(observed) < adaptive_models.MINIMUM_TRAIN:
        raise Abstain('CURRENT_EUROPE_PERIOD_SHARE_HISTORY_UNAVAILABLE')
    shares = observed / observed.sum(axis=1, keepdims=True)
    rng = np.random.default_rng(np.random.SeedSequence([forecast.metadata['seed'], 402]))
    selected = rng.integers(len(shares), size=len(forecast.samples))
    center = forecast.quarter_means / forecast.scores
    weights = np.maximum(0, center + shares[selected] - shares.mean(axis=0))
    totals = forecast.samples.sum(axis=1)
    raw = totals[:, None, :] * (weights / weights.sum(axis=1, keepdims=True))
    allocated = np.floor(raw).astype(np.int32)
    remainder = totals - allocated.sum(axis=1)
    order = np.argsort(allocated - raw, axis=1, kind='stable')
    ranks = np.argsort(order, axis=1)
    allocated += ranks < remainder[:, None, :]
    if not np.array_equal(allocated.sum(axis=1), totals):
        raise ValueError('CURRENT_EUROPE_PERIOD_SCORE_CONSERVATION')
    return allocated


def predict(wrapper, target, *, cutoff_utc, box_reason):
    p = wrapper['payload']
    if digest(p) != wrapper['sha256'] or p['format'] != adaptive_models.VERSION or p['production_enabled'] is not False:
        raise ValueError('CURRENT_EUROPE_TEAM_MODEL_PIN')
    if not (p['cutoff_utc'] <= p['prepared_at_utc'] <= cutoff_utc <= int(time.time())
            < target['fixture_start_utc'] - PREMATCH_MINIMUM_LEAD_SECONDS):
        raise Abstain('CURRENT_EUROPE_TEAM_MODEL_OR_PREMATCH_CLOCK')
    if ((target['league'], target['season']) != (p['league'], p['season'])
            or target['league'] not in ('EuroLeague', 'EuroCup') or target['fixture_id'] in p['training_ids']):
        raise ValueError('CURRENT_EUROPE_TEAM_TARGET_SCOPE')
    model = adaptive_models.hierarchy(p['team'])
    cut = replace(feature_cut([[row] for row in p['training_rows']], target, mode=STRICT),
                  cutoff_utc=cutoff_utc)
    forecast = model.predict(cut, method='RQMC_HALTON', bounded_workspace=True)
    samples = period_paths(forecast, cut.history)
    return Forecast(forecast.model, samples.mean(axis=0), samples=samples, metadata=dict(
        forecast.metadata, quarter_allocation='EMPIRICAL_PAIRED_REGULATION_PERIOD_SHARES',
        deterministic_period_allocation=False, box_shortage=box_reason,
        period_training_games=len(cut.history), fit_cutoff_utc=p['cutoff_utc']))
