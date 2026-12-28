"""Faz 3.1 offline component measurement on top of PRODUCTION_V1. Research only, never production.

The live projection (verified_analysis.project_scores) is the mean of each team's last ten games
(points for of one side and points against of the other, averaged), plus the rest delta. It has no
home advantage, no opponent strength and no pull toward the league mean. Each component is added
on its own, then all together, on exactly the same games, so its contribution is measured rather
than assumed:

- ABL_BASE      the production means, re-derived here and checked against PRODUCTION_V1
- ABL_HOME      + league home advantage: NBA prior 2.5 points, regularised with the pre-cutoff
                  home margin as HOME_PRIOR_GAMES pseudo-games
- ABL_SOS       last-ten points adjusted by each opponent's pre-cutoff average (games against
                  the team itself left out), relative to the league team mean
- ABL_SHRINK    last-ten averages pulled toward the league team mean with SHRINK_PRIOR_GAMES
                  pseudo-games
- ABL_COMBINED  SOS, then shrinkage, then home advantage

Pre-declared after the first run (28.12.2026), evaluated only on later games:

- ABL_TOTAL_SHRINK  the ABL_SHRINK total with the ABL_BASE margin (pull the game total toward the
                    league, keep the team difference). The idea came from looking at the first run,
                    so it is reported only on games starting at or after DECLARED_AT_UTC
                    (29.12.2026 00:00 TSİ), never on the games that suggested it.

Every variant uses the same rounded normal law (the team's last-ten score spread, historical
quarter shares), so differences between variants come from the means alone. Tempo is not measured:
the scoreboards carry no possession counts. The constants are declared before any run and are not
tuned on the evaluated games.
"""
from collections import defaultdict
from statistics import mean, pstdev
import time

from hybrid_engine.data import Abstain, regulation
from hybrid_engine.distributions import gaussian_forecast, quarter_weights

HOME_ADVANTAGE_PRIOR = {'NBA': 2.5}
HOME_PRIOR_GAMES = 100.0
SHRINK_PRIOR_GAMES = 10.0
WINDOW = 10
MIN_GAMES = 6
BASE = 'ABL_BASE'
REFERENCE = 'PRODUCTION_V1'
VARIANTS = ('ABL_BASE', 'ABL_HOME', 'ABL_SOS', 'ABL_SHRINK', 'ABL_COMBINED')
PREDECLARED = ('ABL_TOTAL_SHRINK',)
DECLARED_AT_UTC = 1798491600          # 2026-12-29 00:00 TSİ; the first run's games ended 2026-12-27
NOT_MEASURED = {'TEMPO': 'NOT_MEASURABLE_NO_POSSESSION_DATA'}
CONSTANTS = dict(home_advantage_prior=HOME_ADVANTAGE_PRIOR, home_prior_games=HOME_PRIOR_GAMES,
                 shrink_prior_games=SHRINK_PRIOR_GAMES, window=WINDOW, minimum_games=MIN_GAMES,
                 declared='BEFORE_ANY_RUN_NOT_TUNED_ON_EVALUATED_GAMES')


def _window(history, team, start):
    games = sorted((r for r in history if team in (r['home_team_id'], r['away_team_id']) and r['fixture_start_utc'] < start),
                   key=lambda r: (r['fixture_start_utc'], r['fixture_id']))[-WINDOW:]
    if len(games) < MIN_GAMES:
        raise Abstain('ABLATION_INSUFFICIENT_TEAM_HISTORY')
    return games


def _for_against(row, team):
    scores = regulation(row)
    return (scores[0], scores[1]) if row['home_team_id'] == team else (scores[1], scores[0])


def _opponent(row, team):
    return row['away_team_id'] if row['home_team_id'] == team else row['home_team_id']


def _opponent_rates(history, opponent, team, league_mean):
    """Opponent's pre-cutoff points for/against, leaving out its games against `team`."""
    rows = [r for r in history if opponent in (r['home_team_id'], r['away_team_id']) and team not in (r['home_team_id'], r['away_team_id'])]
    if not rows:
        return league_mean, league_mean
    pairs = [_for_against(r, opponent) for r in rows]
    return mean(p[0] for p in pairs), mean(p[1] for p in pairs)


def components(cut):
    """Per-team last-ten points for/against: raw, SOS-adjusted, and league context."""
    target, history = cut.target, cut.history
    start = target['fixture_start_utc']
    if any(r['fixture_start_utc'] >= start for r in history):
        raise ValueError('ABLATION_HISTORY_AFTER_CUTOFF')
    team_scores = [s for r in history for s in regulation(r)]
    league_mean = mean(team_scores)
    margins = [regulation(r)[0] - regulation(r)[1] for r in history]
    out = dict(league_mean=league_mean, league_games=len(history), observed_home_margin=mean(margins), teams={})
    for side in ('home', 'away'):
        team = target[side + '_team_id']
        games = _window(history, team, start)
        pf, pa, pf_sos, pa_sos = [], [], [], []
        for g in games:
            f, a = _for_against(g, team)
            opp_for, opp_against = _opponent_rates(history, _opponent(g, team), team, league_mean)
            pf.append(f); pa.append(a)
            pf_sos.append(f + (league_mean - opp_against))
            pa_sos.append(a + (league_mean - opp_for))
        out['teams'][side] = dict(n=len(games), points_for=mean(pf), points_against=mean(pa),
                                  points_for_std=pstdev(pf), sos_points_for=mean(pf_sos), sos_points_against=mean(pa_sos))
    return out


def home_advantage(league, c):
    if league not in HOME_ADVANTAGE_PRIOR:
        raise Abstain('ABLATION_HOME_ADVANTAGE_PRIOR_NOT_DECLARED')
    n = c['league_games']
    return (HOME_PRIOR_GAMES * HOME_ADVANTAGE_PRIOR[league] + n * c['observed_home_margin']) / (HOME_PRIOR_GAMES + n)


def _shrink(value, n, league_mean):
    return (n * value + SHRINK_PRIOR_GAMES * league_mean) / (n + SHRINK_PRIOR_GAMES)


def variant_means(cut, rest):
    """Team means for every variant; `rest` = production's (home, away) rest deltas."""
    c = components(cut)
    h, a, L = c['teams']['home'], c['teams']['away'], c['league_mean']
    H = home_advantage(cut.target['league'], c)

    def pair(home_for, away_against, away_for, home_against):
        return [(home_for + away_against) / 2 + rest[0], (away_for + home_against) / 2 + rest[1]]
    raw = (h['points_for'], a['points_against'], a['points_for'], h['points_against'])
    sos = (h['sos_points_for'], a['sos_points_against'], a['sos_points_for'], h['sos_points_against'])
    ns = (h['n'], a['n'], a['n'], h['n'])
    base = pair(*raw)
    combined = pair(*(_shrink(v, n, L) for v, n in zip(sos, ns)))
    means = dict(ABL_BASE=base, ABL_HOME=[base[0] + H / 2, base[1] - H / 2], ABL_SOS=pair(*sos),
                 ABL_SHRINK=pair(*(_shrink(v, n, L) for v, n in zip(raw, ns))),
                 ABL_COMBINED=[combined[0] + H / 2, combined[1] - H / 2])
    total, margin = sum(means['ABL_SHRINK']), base[0] - base[1]
    means['ABL_TOTAL_SHRINK'] = [(total + margin) / 2, (total - margin) / 2]
    context = dict(home_advantage=H, league_mean=L, league_games=c['league_games'],
                   observed_home_margin=c['observed_home_margin'])
    return means, [h['points_for_std'], a['points_for_std']], context


def _rest_deltas(reference):
    rest = (reference.metadata or {}).get('rest_adjustment') or {}
    if 'home' not in rest:
        return (0.0, 0.0)
    return (float(rest['home']['score_delta']), float(rest['away']['score_delta']))


def ablation_forecasts(cut, reference):
    """Variant forecasts for one game, or Abstain. `reference` is the PRODUCTION_V1 forecast."""
    if reference is None:
        raise Abstain('ABLATION_REFERENCE_UNAVAILABLE')
    began = time.perf_counter()
    means, stds, context = variant_means(cut, _rest_deltas(reference))
    if max(abs(m - s) for m, s in zip(means[BASE], reference.scores)) > 1e-6:
        raise Abstain('ABLATION_BASE_DOES_NOT_REPRODUCE_PRODUCTION')
    if min(stds) <= 0:
        raise Abstain('ABLATION_NO_OBSERVED_SCORE_DISPERSION')
    weights = quarter_weights(cut)
    forecasts = {}
    for name in VARIANTS + PREDECLARED:
        f = gaussian_forecast(means[name], stds, weights, method='ANALYTIC', model=name)
        f.metadata.update(component_context=context, constants_declared=CONSTANTS['declared'])
        forecasts[name] = f
    return forecasts, (time.perf_counter() - began) / len(forecasts)


def component_report(rows, summarize, paired):
    """Variant metrics on the games every variant scored, and paired differences against ABL_BASE."""
    produced = [n for n in VARIANTS if rows.get(n)]
    if BASE not in produced:
        return dict(status='NOT_EVALUABLE', reason='NO_ABLATION_ROWS', not_measured=NOT_MEASURED, constants=CONSTANTS)
    common = set.intersection(*(set(r['fixture_id'] for r in rows[n]) for n in produced))
    if rows.get(REFERENCE):                    # PRODUCTION_V1 shown on exactly the same games
        common &= {r['fixture_id'] for r in rows[REFERENCE]}
    keep = {n: [r for r in rows[n] if r['fixture_id'] in common] for n in produced}
    report = dict(status='MEASURED_UNDER_ASSUMPTION', common_games=len(common), constants=CONSTANTS,
                  not_measured=NOT_MEASURED, metrics={n: summarize(v) for n, v in keep.items()},
                  paired_vs_base={n: paired(keep[BASE], v) for n, v in keep.items() if n != BASE})
    if rows.get(REFERENCE):
        report['reference_metrics'] = {REFERENCE: summarize([r for r in rows[REFERENCE] if r['fixture_id'] in common])}
    report['predeclared'] = predeclared_report(rows, common, summarize, paired)
    return report


def predeclared_report(rows, common, summarize, paired):
    """Pre-declared variants on the common games that start at or after the declaration only."""
    later = {r['fixture_id'] for r in rows[BASE] if r['fixture_id'] in common and r['start_utc'] >= DECLARED_AT_UTC}
    for name in PREDECLARED:
        later &= {r['fixture_id'] for r in rows.get(name, [])}
    out = dict(declared_at_utc=DECLARED_AT_UTC, variants=list(PREDECLARED), games=len(later))
    if not later:
        return dict(out, status='NO_GAMES_AFTER_DECLARATION')
    pick = lambda name: [r for r in rows[name] if r['fixture_id'] in later]
    names = ([REFERENCE] if rows.get(REFERENCE) else []) + [BASE, *PREDECLARED]
    return dict(out, status='EVALUATED_AFTER_DECLARATION', metrics={n: summarize(pick(n)) for n in names},
                paired_vs_base={n: paired(pick(BASE), pick(n)) for n in PREDECLARED})
