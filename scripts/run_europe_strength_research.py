"""Measure an opponent-adjusted rating for EuroLeague (E) and EuroCup (U) beside the live formula.

Usage: python3 scripts/run_europe_strength_research.py DATA_DIR E|U [--fetch] [--fit | --write-seed]

--fetch stores the official season catalogs 2015-2026 as DATA_DIR/E2025.json etc.; otherwise no network.
The measured code is hybrid_engine/europe_strength.py, the module the bot runs; --write-seed (E) rewrites its seed.
Parameters: seasons 2016/17-2023/24 only. Exam: 2024/25, 2025/26 and 2026/27, fixed before any exam number
was seen. Like the bot, the live formula reads regular-season games only. Results: docs/europe-strength-20270102.md
"""
from itertools import groupby
import json
import math
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hybrid_engine import europe_strength as es
from verified_analysis import _rest_adjustment, project_scores

TRAIN, EXAM = range(2016, 2024), (2024, 2025, 2026)
PARAMETERS = dict(E=es.PARAMETERS, U=dict(
    team_drift=0.014071, league_drift=0.007092, season_carry=0.61949, season_variance=8.601821,
    noise_sd=9.361139, noise_correlation=0.315265, tired=-1.205872, home_drift=0.000188))
TOTAL, MARGIN = np.array([1, 1]), np.array([1, -1])


def fetch(folder, code):
    from season_archive_collect import fetch_document
    for year in range(2015, 2027):
        document = fetch_document('EUROLEAGUE_LIVE', es.CATALOG.format(code, year))['document']
        if document['total'] != len(document['data']):
            raise ValueError('INCOMPLETE_CATALOG')
        (folder / f'{code}{year}.json').write_text(json.dumps(document))


def load(folder, code):
    games = []
    for year in range(2015, 2027):
        document = json.loads((folder / f'{code}{year}.json').read_text())
        raw = {g['identifier']: g for g in document['data']}
        for g in es.parse_catalog(document, year, code):
            if g['score'] is None:
                continue
            local, road = raw[g['id']]['local'], raw[g['id']]['road']
            games.append(dict(g, year=year, regular=raw[g['id']]['phaseType']['code'] == 'RS', final=(local['score'], road['score']),
                              periods=[[s['partials'][f'partials{i}'] for i in range(1, 5)] for s in (local, road)]))
    return sorted(games, key=lambda g: (g['start'], g['id']))


def days(games):
    return [list(rows) for _, rows in groupby(games, key=lambda g: g['day'])]


def rate(games, parameters):
    clubs = sorted({g[s] for g in games for s in ('home', 'away')})
    return es.replay(es.fresh_state(clubs, parameters), games, parameters)


def loss(games, parameters):
    """Negative log likelihood of the two scores in the training seasons."""
    games = [g for g in games if g['year'] <= max(TRAIN)]
    found, total = rate(games, parameters)[0], 0.0
    for g in games:
        if g['year'] in TRAIN:
            f = found[g['id']]
            miss = np.array(g['score']) - (f['home'], f['away'])
            total += .5 * (np.log(np.linalg.det(f['spread'])) + miss @ np.linalg.solve(f['spread'], miss))
    return total


def write_seed(games):
    """State after 2025/26, for the clubs of all seasons read."""
    _, state = rate([g for g in games if g['year'] <= 2025], es.PARAMETERS)
    seed = dict(source='official EuroLeague season catalogs 2015/16-2025/26', parameters=es.PARAMETERS, season=state['season'],
                day=state['day'].isoformat(), clubs=state['clubs'], mean=[round(v, 6) for v in state['mean'].tolist()],
                covariance_upper=[round(v, 6) for v in state['covariance'][np.triu_indices(len(state['mean']))].tolist()])
    es.SEED_PATH.write_text(json.dumps(seed, separators=(',', ':')) + '\n')
    print('seed', len(state['clubs']), 'clubs through', state['day'], es.SEED_PATH.stat().st_size, 'bytes')


def fit(games):
    from scipy.optimize import minimize
    logistic, expit = (lambda v: math.log(v / (1 - v))), (lambda v: 1 / (1 + math.exp(-v)))
    into = (math.log, math.log, logistic, math.log, math.log, math.atanh, float, math.log)
    back = (math.exp, math.exp, expit, math.exp, math.exp, math.tanh, float, math.exp)
    start = np.array([f(v) for f, v in zip(into, (.03, .03, .5, 6, 9.5, .2, -.5, .002))])

    def target(x):
        x = np.clip(x, -9, 6)
        return loss(games, dict(zip(es.PARAMETERS, (f(v) for f, v in zip(back, x))))) + .01 * float(((x - start) ** 2).sum())
    best = minimize(target, start, method='L-BFGS-B', options=dict(maxiter=40, eps=1e-3)).x
    return dict(zip(es.PARAMETERS, (f(v) for f, v in zip(back, best))))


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
    print(code, len(games), 'games; parameters', {k: round(v, 6) for k, v in parameters.items()})
    if '--write-seed' in argv:
        return write_seed(games)
    found, now = rate(games, parameters)[0], live(games)
    rating = {k: (v['home'], v['away'], v['margin_sd'], v['total_sd']) for k, v in found.items()}
    court = np.mean([np.dot(g['score'], MARGIN) - np.dot(now[g['id']], MARGIN) for g in games if g['id'] in now and g['year'] in TRAIN])
    print('home points missing from the live formula, training seasons', round(court, 2))
    for years in (*((y,) for y in EXAM), EXAM):
        use = [g for g in games if g['id'] in now and g['year'] in years]
        day = np.array([g['day'].toordinal() for g in use])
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
