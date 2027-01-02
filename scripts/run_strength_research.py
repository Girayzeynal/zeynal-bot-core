"""Measure hybrid_engine/strength_rating.py on past NBA seasons, beside the sealed model and the market spread.

Usage: python3 scripts/run_strength_research.py DATA_DIR [--write-seed LAST_ET_DATE]

DATA_DIR holds nba_schedule_YYYY.csv (release espn_nba_schedules) for 2020-2027 and spread_YYYY.json for
2021-2027: {game_id: [game_spread_available, home_team_spread]}, the first row of each game in
play_by_play_YYYY.csv (release espn_nba_pbp). Both releases: github.com/sportsdataverse/sportsdataverse-data.
The measured code is the module the bot runs. Seasons up to 2025 were used for fitting; 2026 and 2027 were not.
No network, no ledger. --write-seed rewrites hybrid_engine/strength_seed.json.
"""
from collections import defaultdict
from datetime import date
import json
from pathlib import Path
import re
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hybrid_engine import strength_rating as sr
from verified_analysis import _rest_adjustment, project_scores

MEASURED, FITTED = (2026, 2027), (2021, 2022, 2023, 2024, 2025)


def load(folder):
    games, periods = [], {}
    for year in range(2020, 2028):
        d = pd.read_csv(folder / f'nba_schedule_{year}.csv', low_memory=False).drop_duplicates('game_id')
        d = d[(d.season_type == 2) & (d.status_type_completed.astype(str).str.lower() == 'true')
              & d.type_abbreviation.isin(['STD']) & d.home_id.between(1, 30) & d.away_id.between(1, 30)]
        for r in d.itertuples():
            q = [[int(float(v)) for v in re.findall(r"'value': ([0-9.]+)", t)] for t in (r.home_linescores, r.away_linescores)]
            if min(map(len, q)) < 4 or [sum(v) for v in q] != [int(r.home_score), int(r.away_score)]:
                continue
            start = int(pd.Timestamp(r.date).timestamp())
            game = dict(id=str(r.game_id), day=sr.et_day(start), start=start, home=str(r.home_id), away=str(r.away_id),
                        neutral=str(r.neutral_site).lower() == 'true', score=(sum(q[0][:4]), sum(q[1][:4])))
            games.append(game)
            periods[game['id']] = q
    return sorted(games, key=lambda g: (g['start'], g['id'])), periods


def sealed(games, periods):
    """The live means on the games of earlier days; every 100th game is checked against project_scores itself."""
    def points(rows, team, own):
        return np.mean([sum(x['periods']['home' if (x['home_team_id'] == team) == own else 'away'][:4]) for x in rows])
    checked = 0
    out, history, season = {}, defaultdict(list), None
    by_day = defaultdict(list)
    for g in games:
        by_day[g['day']].append(g)
    for day in sorted(by_day):
        if sr.season_of(day) != season:
            season, history = sr.season_of(day), defaultdict(list)
        for g in by_day[day]:
            if not g['measured'] or min(len(history[g['home']]), len(history[g['away']])) < 6:
                continue
            rows = list({x['canonical_id']: x for t in (g['home'], g['away']) for x in history[t][-10:]}.values())
            last = {t: sorted((x for x in rows if t in (x['home_team_id'], x['away_team_id'])),
                              key=lambda x: (x['start_ts_utc'], x['canonical_id']))[-10:] for t in (g['home'], g['away'])}
            out[g['id']] = tuple((points(last[t], t, True) + points(last[o], o, False)) / 2
                                 + _rest_adjustment(rows, t, g['start'])['score_delta']
                                 for t, o in ((g['home'], g['away']), (g['away'], g['home'])))
            if len(out) % 100 == 1:
                p, _ = project_scores(rows, g['home'], g['away'], fixture_start_utc=g['start'])
                assert max(abs(p['home'] - out[g['id']][0]), abs(p['away'] - out[g['id']][1])) < 1e-9
                checked += 1
        for g in by_day[day]:
            row = dict(canonical_id=g['id'], home_team_id=g['home'], away_team_id=g['away'], start_ts_utc=g['start'],
                       provider_fixture_ids=[g['id']], periods=dict(zip(('home', 'away'), periods[g['id']])))
            history[g['home']].append(row)
            history[g['away']].append(row)
    print('live formula checked against project_scores on', checked, 'games')
    return out


def interval(days, d, draws=4000):
    _, index = np.unique(days, return_inverse=True)
    total, n = np.bincount(index, d), np.bincount(index)
    pick = np.random.default_rng(20270102).integers(0, len(n), (draws, len(n)))
    low, high = np.percentile(total[pick].sum(1) / n[pick].sum(1), [2.5, 97.5])
    return f'{d.mean():+.3f} [{low:+.3f}, {high:+.3f}]'


def write_seed(games, through):
    _, state = sr.replay(sr.fresh_state(), [g for g in games if sr.season_of(g['day']) < sr.season_of(through)])
    rows = [[g['id'], g['day'].isoformat(), g['start'], g['home'], g['away'], int(g['neutral']), *g['score']]
            for g in games if sr.season_of(g['day']) == sr.season_of(through) and g['day'] <= through]
    seed = dict(source='ESPN scores via github.com/sportsdataverse/sportsdataverse-data (espn_nba_schedules)',
                parameters=sr.PARAMETERS, games_through=through.isoformat(),
                state=dict(season=state['season'], day=state['day'].isoformat(), mean=[round(v, 6) for v in state['mean'].tolist()],
                           covariance_upper=[round(v, 6) for v in state['covariance'][np.triu_indices(sr.SIZE)].tolist()]),
                games=rows)
    text = json.dumps(seed, separators=(',', ':')).replace('],["', '],\n["')
    sr.SEED_PATH.write_text(text + '\n')
    print('seed', len(rows), 'games through', through, len(text), 'bytes')


def main(argv):
    folder = Path(argv[1])
    games, periods = load(folder)
    if '--write-seed' in argv:
        return write_seed(games, date.fromisoformat(argv[argv.index('--write-seed') + 1]))
    spreads = {}
    for year in range(2021, 2028):
        spreads.update({k: float(v[1]) for k, v in json.loads((folder / f'spread_{year}.json').read_text()).items()
                        if v[0].lower() == 'true' and v[1]})
    for g in games:
        g['measured'] = sr.season_of(g['day']) in MEASURED
    live, rating = sealed(games, periods), sr.replay(sr.fresh_state(), games)[0]
    fitted = [g for g in games if sr.season_of(g['day']) in FITTED]
    final = {k: (sum(q[0]), sum(q[1])) for k, q in periods.items()}
    residual = np.array([final[g['id']][0] - final[g['id']][1] - spreads[g['id']] for g in fitted if g['id'] in spreads])
    print('overtime points per game', round(np.mean([sum(final[g['id']]) - sum(g['score']) for g in fitted]), 3),
          '| sd around the spread', round(residual.std(), 3), '(2021-2025)')
    for name, years in (('2025/26', (2026,)), ('2026/27', (2027,)), ('both', MEASURED)):
        use = [g for g in games if g['id'] in live and sr.season_of(g['day']) in years]
        days = np.array([g['day'].toordinal() for g in use])
        y = np.array([g['score'] for g in use], float)
        f = np.array([final[g['id']] for g in use], float)
        a = np.array([live[g['id']] for g in use])
        b = np.array([(rating[g['id']]['home'], rating[g['id']]['away']) for g in use])
        sd = np.array([(rating[g['id']]['margin_sd'], rating[g['id']]['total_sd']) for g in use])
        print(f'\n== {name}: {len(use)} games, {len(set(days))} days; regulation errors, minus = rating better')
        for label, c in (('total ', np.array([1, 1])), ('margin', np.array([1, -1]))):
            ea, eb = abs(y @ c - a @ c), abs(y @ c - b @ c)
            print(label, f'sealed {ea.mean():.2f} rating {eb.mean():.2f} difference', interval(days, eb - ea),
                  f'| rating bias {(b @ c - y @ c).mean():+.2f}')
        ea, eb = abs(y - a).mean(1), abs(y - b).mean(1)
        print('team  ', f'sealed {ea.mean():.2f} rating {eb.mean():.2f} difference', interval(days, eb - ea))
        inside = lambda col, z: 100 * (abs((y @ np.array([1, [-1, 1][col]])) - b @ np.array([1, [-1, 1][col]])) <= z * sd[:, col]).mean()
        print('rating coverage % total 50/90:', round(inside(1, .67449), 1), round(inside(1, 1.64485), 1),
              '| margin:', round(inside(0, .67449), 1), round(inside(0, 1.64485), 1))
        m = np.array([spreads.get(g['id'], np.nan) for g in use])
        ok = np.isfinite(m)
        result, da, db = (f[:, 0] - f[:, 1])[ok], (a[:, 0] - a[:, 1])[ok], (b[:, 0] - b[:, 1])[ok]
        m, days = m[ok], days[ok]
        print(f'market spread ({ok.sum()} games, final margin): sealed {abs(result - da).mean():.2f} rating {abs(result - db).mean():.2f}'
              f' market {abs(result - m).mean():.2f}')
        print('  sealed - market', interval(days, abs(result - da) - abs(result - m)), '| rating - market', interval(days, abs(result - db) - abs(result - m)))
        for label, x in (('sealed', da), ('rating', db)):
            decided = (result != m) & (x != m)
            far = decided & (abs(x - m) >= 5)
            hit = (x > m) == (result > m)
            print(f'  {label}: right side of the spread {100 * hit[decided].mean():.1f}% of {decided.sum()};'
                  f' 5+ points away {100 * hit[far].mean():.1f}% of {far.sum()}')
        won = result > 0
        brier = lambda q: ((q - won) ** 2).mean()
        p = np.array([sr.win_probability(x, s) for x, s in zip(db, sd[ok, 0])])
        q = np.array([sr.win_probability(x, residual.std()) for x in m])
        print(f'  winner: sealed {100 * ((da > 0) == won).mean():.1f}% rating {100 * ((db > 0) == won).mean():.1f}%'
              f' market {100 * (((m > 0) == won)[m != 0]).mean():.1f}% | Brier rating {brier(p):.4f} market {brier(q):.4f}')


if __name__ == '__main__':
    main(sys.argv)
