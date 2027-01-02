"""Measure an opponent-adjusted rating for EuroLeague (E) and EuroCup (U) beside the live formula. Research only.

Usage: python3 scripts/run_europe_strength_research.py DATA_DIR E|U [--fetch] [--fit]

--fetch stores the official season catalogs 2015-2026 as DATA_DIR/E2025.json etc.; otherwise no network.
The filter is the one of hybrid_engine/strength_rating.py with a club list instead of the 30 NBA teams.
Parameters: seasons 2016/17-2023/24 only. Exam: 2024/25, 2025/26 and 2026/27, fixed before any exam number
was seen. Like the bot, the live formula reads regular-season games only. Results: docs/europe-strength-20270102.md
"""
from datetime import datetime
import json
import math
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verified_analysis import _rest_adjustment, project_scores

TRAIN, EXAM = range(2016, 2024), (2024, 2025, 2026)
# team_drift, league_drift, season_carry, season_variance, noise_sd, noise_correlation, tired (game within 2 days), home_drift
PARAMETERS = dict(
    E=[0.010695, 0.02741, 0.678894, 4.106023, 9.293799, 0.279431, -0.492201, 0.000592],
    U=[0.014071, 0.007092, 0.61949, 8.601821, 9.361139, 0.315265, -1.205872, 0.000188])
TOTAL, MARGIN = np.array([1, 1]), np.array([1, -1])


def fetch(folder, code):
    from season_archive_collect import fetch_document
    for year in range(2015, 2027):
        url = f'https://api-live.euroleague.net/v2/competitions/{code}/seasons/{code}{year}/games'
        document = fetch_document('EUROLEAGUE_LIVE', url)['document']
        if document['total'] != len(document['data']):
            raise ValueError('INCOMPLETE_CATALOG')
        (folder / f'{code}{year}.json').write_text(json.dumps(document))


def load(folder, code):
    games = []
    for year in range(2015, 2027):
        for g in json.loads((folder / f'{code}{year}.json').read_text())['data']:
            if not g['played']:
                continue
            periods = [[g[s]['partials'][f'partials{i}'] for i in range(1, 5)] for s in ('local', 'road')]
            extra = [sum((g[s]['partials'].get('extraPeriods') or {}).values()) for s in ('local', 'road')]
            final = (g['local']['score'], g['road']['score'])
            assert tuple(sum(p) + e for p, e in zip(periods, extra)) == final
            start = datetime.fromisoformat(g['utcDate'].replace('Z', '+00:00'))
            phase = g['phaseType']['code']
            games.append(dict(id=g['identifier'], year=year, start=int(start.timestamp()), day=start.date().toordinal(),
                              home=g['local']['club']['code'], away=g['road']['club']['code'], regular=phase == 'RS',
                              neutral=g['isNeutralVenue'] is True or phase == 'FF',
                              periods=periods, score=tuple(map(sum, periods)), final=final))
    return sorted(games, key=lambda g: (g['start'], g['id']))


def days(games):
    out = []
    for g in games:
        if not out or out[-1][0]['day'] != g['day']:
            out.append([])
        out[-1].append(g)
    return out


def replay(games, parameters, last_year=9999):
    """({game id: (home, away, margin sd, total sd)}, negative log likelihood of the TRAIN seasons)."""
    team_drift, league_drift, carry, variance, noise_sd, correlation, tired, home_drift = parameters
    clubs = {t: i for i, t in enumerate(sorted({g[s] for g in games for s in ('home', 'away')}))}
    n, each = len(clubs), np.arange(2 * len(clubs))
    league, home = 2 * n, 2 * n + 1
    mean, cov = np.zeros(2 * n + 2), np.diag([2 * variance] * (2 * n) + [16.0, 1.0])
    mean[league], mean[home] = 77, 4
    noise = noise_sd ** 2 * np.array([[1, correlation], [correlation, 1]])
    season, previous, last, out, loss = None, None, {}, {}, 0.0
    for today in days(games):
        day = today[0]['day']
        if today[0]['year'] > last_year:
            break
        if today[0]['year'] != season:
            if season is not None:
                mean[:league] *= carry
                cov[:league] *= carry
                cov[:, :league] *= carry
                cov[each, each] += variance
                cov[league, league] += 6
                cov[home, home] += .1
            season, last = today[0]['year'], {}
        else:
            cov[each, each] += team_drift * (day - previous)
            cov[league, league] += league_drift * (day - previous)
            cov[home, home] += home_drift * (day - previous)
        previous, pending = day, []
        for g in today:
            h, a, court = clubs[g['home']], clubs[g['away']], 0 if g['neutral'] else .5
            index = np.array([h, n + a, a, n + h, league, home])
            design = np.array([[1, -1, 0, 0, 1, court], [0, 0, 1, -1, 1, -court]], float)
            shift = tired * np.array([day - last.get(g[s], -9) <= 2 for s in ('home', 'away')], float)
            spread = design @ cov[np.ix_(index, index)] @ design.T + noise
            points = design @ mean[index] + shift
            both = spread[0, 0] + spread[1, 1]
            out[g['id']] = (*points, math.sqrt(both - 2 * spread[0, 1]), math.sqrt(both + 2 * spread[0, 1]))
            if season in TRAIN:
                miss = np.array(g['score']) - points
                loss += .5 * (np.log(np.linalg.det(spread)) + miss @ np.linalg.solve(spread, miss))
            pending.append((g, index, design, shift))
        for g, index, design, shift in pending:
            last[g['home']] = last[g['away']] = day
            gain = cov[:, index] @ design.T
            k = np.linalg.solve(design @ gain[index] + noise, gain.T).T
            mean = mean + k @ (np.array(g['score']) - shift - design @ mean[index])
            cov = cov - k @ gain.T
    return out, loss


def fit(games):
    from scipy.optimize import minimize
    logistic, expit = (lambda v: math.log(v / (1 - v))), (lambda v: 1 / (1 + math.exp(-v)))
    into = (math.log, math.log, logistic, math.log, math.log, math.atanh, float, math.log)
    back = (math.exp, math.exp, expit, math.exp, math.exp, math.tanh, float, math.exp)
    start = np.array([f(v) for f, v in zip(into, (.03, .03, .5, 6, 9.5, .2, -.5, .002))])

    def target(x):
        x = np.clip(x, -9, 6)
        return replay(games, [f(v) for f, v in zip(back, x)], max(TRAIN))[1] + .01 * float(((x - start) ** 2).sum())
    return [f(v) for f, v in zip(back, minimize(target, start, method='L-BFGS-B', options=dict(maxiter=40, eps=1e-3)).x)]


def live(games):
    """The bot's own means, from regular-season games of earlier days; every 200th is checked against project_scores."""
    out, history, season = {}, [], None
    for today in days(games):
        if today[0]['year'] != season:
            season, history = today[0]['year'], []
        today = [g for g in today if g['regular'] and season >= min(TRAIN)]
        for g in today:
            sides = (g['home'], g['away'])
            own = {t: [x for x in history if t in (x['home_team_id'], x['away_team_id'])] for t in sides}
            if min(map(len, own.values())) < 6:
                continue

            def points(team, scored):
                return np.mean([sum(x['periods']['home' if (x['home_team_id'] == team) == scored else 'away'])
                                for x in own[team][-10:]])
            out[g['id']] = tuple((points(t, True) + points(o, False)) / 2 + _rest_adjustment(history, t, g['start'])['score_delta']
                                 for t, o in (sides, sides[::-1]))
            if len(out) % 200 == 1:
                p, _ = project_scores(history, *sides, fixture_start_utc=g['start'])
                assert max(abs(p['home'] - out[g['id']][0]), abs(p['away'] - out[g['id']][1])) < 1e-8
        history += [dict(canonical_id=g['id'], home_team_id=g['home'], away_team_id=g['away'], start_ts_utc=g['start'],
                         provider_fixture_ids=[g['id']], periods=dict(home=g['periods'][0], away=g['periods'][1])) for g in today]
    return out


def interval(day, d, draws=4000):
    _, index = np.unique(day, return_inverse=True)
    total, n = np.bincount(index, d), np.bincount(index)
    pick = np.random.default_rng(1).integers(0, len(n), (draws, len(n)))
    low, high = np.percentile(total[pick].sum(1) / n[pick].sum(1), [2.5, 97.5])
    return f'{d.mean():+.2f} [{low:+.2f}, {high:+.2f}]'


def main(argv):
    folder, code = Path(argv[1]), argv[2]
    if '--fetch' in argv:
        fetch(folder, code)
    games = load(folder, code)
    parameters = fit(games) if '--fit' in argv else PARAMETERS[code]
    print(code, len(games), 'games; parameters', [round(v, 5) for v in parameters])
    rating, now = replay(games, parameters)[0], live(games)
    court = np.mean([np.dot(g['score'], MARGIN) - np.dot(now[g['id']], MARGIN) for g in games if g['id'] in now and g['year'] in TRAIN])
    print('home points missing from the live formula, training seasons', round(court, 2))
    for years in (*((y,) for y in EXAM), EXAM):
        use = [g for g in games if g['id'] in now and g['year'] in years]
        day = np.array([g['day'] for g in use])
        y, final = np.array([g['score'] for g in use], float), np.array([g['final'] for g in use])
        a, b = np.array([now[g['id']] for g in use]), np.array([rating[g['id']] for g in use])
        print(f'\n== {years}: {len(use)} games; regulation errors, minus = rating better')
        for name, c, sd in (('total', TOTAL, b[:, 3]), ('margin', MARGIN, b[:, 2])):
            ea, eb = abs((y - a) @ c), abs((y - b[:, :2]) @ c)
            print(f'{name}: live {ea.mean():.2f} rating {eb.mean():.2f} difference {interval(day, eb - ea)} | bias live '
                  f'{((a - y) @ c).mean():+.2f} rating {((b[:, :2] - y) @ c).mean():+.2f} | coverage % 50/90 '
                  f'{100 * (eb < .67449 * sd).mean():.0f}/{100 * (eb < 1.64485 * sd).mean():.0f}')
        with_court = abs((y - a) @ MARGIN - court)
        print(f'margin, live + home constant: {with_court.mean():.2f}; rating minus that {interval(day, eb - with_court)}')
        won = final[:, 0] > final[:, 1]
        hits = [100.0 * ((m > 0) == won) for m in (a @ MARGIN, a @ MARGIN + court, b[:, :2] @ MARGIN)]
        print('winner %: live {:.1f}, live + home {:.1f}, rating {:.1f}'.format(*(h.mean() for h in hits)),
              '| rating - live', interval(day, hits[2] - hits[0]), f'| always home {100 * won.mean():.1f}')


if __name__ == '__main__':
    main(sys.argv)
