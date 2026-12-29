"""Faz 3.2 research: coupled vs independent single simulation, on the same games and the same random draws.

Today two simulations feed one card: the pinned team-level engine (total percentiles, winner) and
the period layer's quarter-level covariance simulation (scenario shares). Faz 3.2 replaces both with
one simulation. This module measures the open choice before it is made: whether that simulation keeps
the period layer's shared game-tempo coupling (COUPLED) or sets it to zero (INDEPENDENT).

Both options use the production quarter means (PRODUCTION_V1, rest adjustment included), each team's
last-ten quarter vectors with the sample covariance (n-1) exactly as the period layer builds them, and
one identical matrix of standard-normal draws per game (common random numbers); the only difference
is the coupling term. Quarter scores are clipped at zero and rounded to whole points, so a regulation
tie exists. Every card output (quarters, halves, team scores, total and margin percentiles, winner,
scenario shares) comes from the same sample set.

Research only: nothing here is used by production, and production files are only read.
"""
import hashlib

import numpy as np

from hybrid_engine.data import Abstain, regulation
from hybrid_engine.period_decision_layer import _cholesky, _covariance, _cross_team_pace, historical_quarter_matrix

OPTIONS = ('COUPLED', 'INDEPENDENT')
SIMULATIONS = 10000
LEVELS = (('p05', .05), ('p25', .25), ('p50', .50), ('p75', .75), ('p95', .95))
# Absolute whole-point regulation margin; the three ranges cover every integer once.
SCENARIOS = (('TEMEL_KONTROL', 0, 6), ('DIRENIS_SON_TOP', 7, 12), ('KOPARMA', 13, None))
WINNER_ORDER = ('HOME', 'REGULATION_TIE', 'AWAY')
COVERAGE_RULE = 'INCLUSIVE_BOUNDS_ON_WHOLE_POINT_REGULATION_TOTAL'


def _history(cut):
    target = cut.target
    home, away, start = target['home_team_id'], target['away_team_id'], target['fixture_start_utc']
    if any(r['fixture_start_utc'] >= start for r in cut.history):
        raise ValueError('SIMULATION_HISTORY_AFTER_CUTOFF')
    return [dict(canonical_id=r['fixture_id'], start_ts_utc=r['fixture_start_utc'], home_team_id=r['home_team_id'],
                 away_team_id=r['away_team_id'], periods=r['periods'])
            for r in cut.history if {home, away} & {r['home_team_id'], r['away_team_id']}]


def inputs(cut, reference):
    """Production quarter means and the period layer's covariance inputs for one game."""
    if reference is None:
        raise Abstain('SIMULATION_REFERENCE_UNAVAILABLE')
    history = _history(cut)
    try:
        profile = historical_quarter_matrix(history, cut.target['home_team_id'], cut.target['away_team_id'], limit=10)
    except ValueError as exc:
        raise Abstain('SIMULATION_' + str(exc)) from exc
    rho, observations, method = _cross_team_pace(history)
    means = np.asarray(reference.quarter_means, dtype=float)          # 4 x 2: quarters x (home, away)
    return dict(means=np.concatenate([means[:, 0], means[:, 1]]),
                home_vectors=profile['teams']['home']['game_vectors'],
                away_vectors=profile['teams']['away']['game_vectors'],
                pace_correlation=rho, pace_observations=observations, pace_method=method)


def covariance(home_vectors, away_vectors, rho):
    """The period layer's 8x8 covariance: within-team blocks plus the rank-one game-tempo term."""
    hc, ac = _covariance(home_vectors), _covariance(away_vectors)
    cov = [[0.0] * 8 for _ in range(8)]
    for i in range(4):
        for j in range(4):
            cov[i][j] = hc[i][j]
            cov[i + 4][j + 4] = ac[i][j]
    rho = max(-0.35, min(0.35, float(rho)))
    if rho:
        scale = abs(rho) ** 0.5
        load = [max(hc[i][i], 1e-6) ** 0.5 * 0.25 * scale for i in range(4)]
        sign = 1.0 if rho >= 0 else -1.0
        load.extend(sign * max(ac[i][i], 1e-6) ** 0.5 * 0.25 * scale for i in range(4))
        for i in range(8):
            for j in range(8):
                cov[i][j] += load[i] * load[j]
    for i in range(8):
        cov[i][i] += 1e-6
    return cov


def draws(fixture_id, simulations=SIMULATIONS):
    """One fixed matrix of standard-normal draws per game, shared by both options."""
    seed = int(hashlib.sha256(str(fixture_id).encode()).hexdigest()[:16], 16) % 2 ** 32
    return np.random.default_rng(seed).standard_normal((simulations, 8))


def simulate(means, cov, z):
    chol = np.asarray(_cholesky(cov), dtype=float)
    return np.rint(np.maximum(0.0, means + z @ chol.T)).astype(np.int64)  # simulations x 8 whole points


def scenario(abs_margin):
    for name, low, high in SCENARIOS:
        if abs_margin >= low and (high is None or abs_margin <= high):
            return name
    raise ValueError('SCENARIO_UNDEFINED')


def card_outputs(samples):
    """Everything a card shows, from one sample set."""
    home_q, away_q = samples[:, :4], samples[:, 4:]
    home, away = home_q.sum(axis=1), away_q.sum(axis=1)
    total, margin = home + away, home - away
    n = len(samples)
    shares = {name: 0 for name, _, _ in SCENARIOS}
    for value, count in zip(*np.unique(np.abs(margin), return_counts=True)):
        shares[scenario(int(value))] += int(count)
    return dict(simulations=n,
                quarters=dict(home=home_q.mean(axis=0).tolist(), away=away_q.mean(axis=0).tolist()),
                halves=dict(home=[float(home_q[:, :2].sum(axis=1).mean()), float(home_q[:, 2:].sum(axis=1).mean())],
                            away=[float(away_q[:, :2].sum(axis=1).mean()), float(away_q[:, 2:].sum(axis=1).mean())]),
                scores=[float(home.mean()), float(away.mean())],
                total_quantiles={k: float(np.quantile(total, p)) for k, p in LEVELS},
                margin_quantiles={k: float(np.quantile(margin, p)) for k, p in LEVELS},
                winner=[float(np.mean(margin > 0)), float(np.mean(margin == 0)), float(np.mean(margin < 0))],
                scenario_shares={k: v / n for k, v in shares.items()})


def compare_game(cut, reference, row):
    """Both options for one test game, with its regulation outcome."""
    x = inputs(cut, reference)
    z = draws(cut.target['fixture_id'])
    options = {name: card_outputs(simulate(x['means'], covariance(x['home_vectors'], x['away_vectors'], rho), z))
               for name, rho in (('COUPLED', x['pace_correlation']), ('INDEPENDENT', 0.0))}
    return dict(fixture_id=cut.target['fixture_id'], start_utc=cut.target['fixture_start_utc'], actual=regulation(row),
                pace_correlation=x['pace_correlation'], pace_method=x['pace_method'],
                options={k: dict(total_quantiles=v['total_quantiles'], winner=v['winner'],
                                 scenario_shares=v['scenario_shares']) for k, v in options.items()})


def _game_scores(row, option):
    o = row['options'][option]
    total = sum(row['actual'])
    q = o['total_quantiles']
    outcome = 0 if row['actual'][0] > row['actual'][1] else 1 if row['actual'][0] == row['actual'][1] else 2
    truth = [1.0 if i == outcome else 0.0 for i in range(3)]
    return np.array([float(q['p25'] <= total <= q['p75']), float(q['p05'] <= total <= q['p95']),
                     sum((p - t) ** 2 for p, t in zip(o['winner'], truth))])


METRICS = ('coverage_p25_p75', 'coverage_p05_p95', 'brier')


def comparison_report(rows, *, iterations=2000, seed=20261229):
    """Coverage of P25-P75 and P05-P95 and the winner Brier score per option, with day-cluster intervals."""
    base = dict(options=list(OPTIONS), simulations=SIMULATIONS, common_random_numbers=True, coverage_rule=COVERAGE_RULE,
                scenarios=[dict(name=n, abs_margin_min=lo, abs_margin_max=hi) for n, lo, hi in SCENARIOS],
                winner_order=list(WINNER_ORDER), brier_definition='SUM_OF_THREE_SQUARED_CLASS_ERRORS_RANGE_0_TO_2',
                nominal=dict(coverage_p25_p75=0.50, coverage_p05_p95=0.90))
    if not rows:
        return dict(base, status='NOT_EVALUABLE', games=0)
    days = sorted({(r['start_utc'] + 10800) // 86400 for r in rows})
    groups = [np.flatnonzero([(r['start_utc'] + 10800) // 86400 == d for r in rows]) for d in days]
    scores = {o: np.array([_game_scores(r, o) for r in rows]) for o in OPTIONS}
    diff = scores['COUPLED'] - scores['INDEPENDENT']
    rng = np.random.default_rng(seed)
    picks = [np.concatenate([groups[j] for j in rng.integers(0, len(groups), len(groups))]) for _ in range(iterations)]

    def summary(values):
        boot = np.array([values[idx].mean(axis=0) for idx in picks])
        low, high = np.quantile(boot, [.025, .975], axis=0)
        return {m: dict(value=float(values[:, i].mean()), interval=[float(low[i]), float(high[i])]) for i, m in enumerate(METRICS)}
    return dict(base, status='MEASURED_UNDER_ASSUMPTION', games=len(rows), day_clusters=len(days),
                interval_method='DAY_CLUSTER_BOOTSTRAP_95_PERCENTILE', bootstrap_iterations=iterations,
                metrics={o: summary(scores[o]) for o in OPTIONS},
                paired_difference_coupled_minus_independent=summary(diff))
