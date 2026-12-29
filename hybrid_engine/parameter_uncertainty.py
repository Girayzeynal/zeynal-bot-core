"""Paket B1 research: does adding parameter uncertainty to the single coupled simulation fix narrow bands?

Live records show the total-score bands covering less than their nominal mass. The production simulation
treats each team's quarter means and quarter covariance, estimated from ten games, as if they were exact.
Three options are compared on the same games, the same inputs and the same random draws:

  COUPLED         the production single simulation (period-layer covariance with the tempo term).
  COUPLED_MEAN    plus mean uncertainty: every draw adds a mean offset ~ N(0, blockdiag(C_home/n_home,
                  C_away/n_away)), the standard predictive term (variance x about 1 + 1/n).
  COUPLED_MEAN_T  plus covariance uncertainty: the game noise is Student-t with nu = n - 1 degrees of
                  freedom (scale sqrt(nu / chi2_nu) per draw; variance x nu / (nu - 2), about 1.29 at n = 10).

C is each team's sample quarter covariance (n - 1) from the same last-ten vectors the period layer uses;
n is the smaller of the two teams' vector counts. Quarter scores are clipped at zero and rounded, as in
production. Reported per option: P25-P75 and P05-P95 coverage of the regulation total, the central interval
score of both bands (lower is better) and the winner Brier score, each with a day-cluster bootstrap 95%
interval, and the paired difference to COUPLED. Nothing is selected; no winner is declared.

Research only: nothing here is used by production, and production files are only read.
"""
import hashlib

import numpy as np

from hybrid_engine.data import regulation
from hybrid_engine.period_decision_layer import _cholesky, _covariance
from hybrid_engine.simulation_comparison import SIMULATIONS, card_outputs, covariance, draws, inputs

OPTIONS = ('COUPLED', 'COUPLED_MEAN', 'COUPLED_MEAN_T')
BANDS = (('P25_P75', 'p25', 'p75', 0.5), ('P05_P95', 'p05', 'p95', 0.1))
METRICS = ('coverage_p25_p75', 'coverage_p05_p95', 'interval_score_p25_p75', 'interval_score_p05_p95', 'brier')
COVERAGE_RULE = 'INCLUSIVE_BOUNDS_ON_WHOLE_POINT_REGULATION_TOTAL'


def mean_covariance(home_vectors, away_vectors):
    """blockdiag(C_home / n_home, C_away / n_away): uncertainty of the two teams' quarter means."""
    cov = np.zeros((8, 8))
    for offset, vectors in ((0, home_vectors), (4, away_vectors)):
        cov[offset:offset + 4, offset:offset + 4] = np.asarray(_covariance(vectors)) / len(vectors)
    return cov + 1e-6 * np.eye(8)


def _rng(fixture_id, salt):
    seed = int(hashlib.sha256((str(fixture_id) + ':' + salt).encode()).hexdigest()[:16], 16) % 2 ** 32
    return np.random.default_rng(seed)


def samples(x, fixture_id, simulations=SIMULATIONS):
    """Whole-point quarter samples of the three options; one game-noise matrix shared by all three."""
    n = min(len(x['home_vectors']), len(x['away_vectors']))
    nu = n - 1
    noise = draws(fixture_id, simulations) @ np.asarray(
        _cholesky(covariance(x['home_vectors'], x['away_vectors'], x['pace_correlation'])), dtype=float).T
    offset = _rng(fixture_id, 'MEAN').standard_normal((simulations, 8)) @ np.asarray(
        _cholesky(mean_covariance(x['home_vectors'], x['away_vectors']).tolist()), dtype=float).T
    scale = np.sqrt(nu / _rng(fixture_id, 'T').chisquare(nu, simulations))[:, None]
    raw = dict(COUPLED=x['means'] + noise, COUPLED_MEAN=x['means'] + offset + noise,
               COUPLED_MEAN_T=x['means'] + offset + scale * noise)
    return {k: np.rint(np.maximum(0.0, v)).astype(np.int64) for k, v in raw.items()}, nu


def compare_game(cut, reference, row):
    x = inputs(cut, reference)
    by_option, nu = samples(x, cut.target['fixture_id'])
    return dict(fixture_id=cut.target['fixture_id'], start_utc=cut.target['fixture_start_utc'], actual=regulation(row),
                degrees_of_freedom=nu,
                options={k: {f: v for f, v in card_outputs(s).items() if f in ('total_quantiles', 'winner')}
                         for k, s in by_option.items()})


def _game_scores(row, option):
    o = row['options'][option]
    total = sum(row['actual'])
    q = o['total_quantiles']
    outcome = 0 if row['actual'][0] > row['actual'][1] else 1 if row['actual'][0] == row['actual'][1] else 2
    coverage = [float(q[lo] <= total <= q[hi]) for _, lo, hi, _ in BANDS]
    interval = [q[hi] - q[lo] + 2 / alpha * (max(0.0, q[lo] - total) + max(0.0, total - q[hi])) for _, lo, hi, alpha in BANDS]
    brier = sum((p - (1.0 if i == outcome else 0.0)) ** 2 for i, p in enumerate(o['winner']))
    return np.array(coverage + interval + [brier])


def uncertainty_report(rows, *, iterations=2000, seed=20261229):
    """Per option: coverage, interval score and Brier with day-cluster intervals; paired difference to COUPLED."""
    base = dict(options=list(OPTIONS), reference='COUPLED', simulations=SIMULATIONS, common_random_numbers=True,
                coverage_rule=COVERAGE_RULE, nominal=dict(coverage_p25_p75=0.50, coverage_p05_p95=0.90),
                interval_score='CENTRAL_INTERVAL_SCORE_LOWER_IS_BETTER',
                brier_definition='SUM_OF_THREE_SQUARED_CLASS_ERRORS_RANGE_0_TO_2')
    if not rows:
        return dict(base, status='NOT_EVALUABLE', games=0)
    days = sorted({(r['start_utc'] + 10800) // 86400 for r in rows})
    groups = [np.flatnonzero([(r['start_utc'] + 10800) // 86400 == d for r in rows]) for d in days]
    scores = {o: np.array([_game_scores(r, o) for r in rows]) for o in OPTIONS}
    rng = np.random.default_rng(seed)
    picks = [np.concatenate([groups[j] for j in rng.integers(0, len(groups), len(groups))]) for _ in range(iterations)]

    def summary(values):
        boot = np.array([values[idx].mean(axis=0) for idx in picks])
        low, high = np.quantile(boot, [.025, .975], axis=0)
        return {m: dict(value=float(values[:, i].mean()), interval=[float(low[i]), float(high[i])]) for i, m in enumerate(METRICS)}
    return dict(base, status='MEASURED_UNDER_ASSUMPTION', games=len(rows), day_clusters=len(days),
                degrees_of_freedom=sorted({r['degrees_of_freedom'] for r in rows}),
                interval_method='DAY_CLUSTER_BOOTSTRAP_95_PERCENTILE', bootstrap_iterations=iterations,
                metrics={o: summary(scores[o]) for o in OPTIONS},
                paired_difference_minus_coupled={o: summary(scores[o] - scores['COUPLED']) for o in OPTIONS[1:]})
