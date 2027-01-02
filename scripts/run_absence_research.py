"""Measure hybrid_engine/absence_effect.py on past NBA seasons: does taking out the absent players help the rating?

Usage: python3 scripts/run_absence_research.py DATA_DIR

DATA_DIR as for scripts/run_strength_research.py plus player_box_YYYY.csv for 2020-2027 (release
espn_nba_player_boxscores of github.com/sportsdataverse/sportsdataverse-data). "Absent" stands for the OUT list,
which was not kept: a player of the team's last ten games without minutes today whose reason is not the coach's
decision. The slope is fitted on 2021-2025 and measured on 2026-2027. No network, nothing written.
"""
from collections import defaultdict, deque
import json
from pathlib import Path
import random
import sys

import numpy as np
import pandas as pd

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from hybrid_engine import absence_effect as ae, strength_rating as sr
from run_strength_research import interval, load

FIELDS = [f for f in ae.WEIGHTS if f != 'free_throws_missed']


def boxes(folder):
    """{(game, team): {player: (minutes, game score, sat out by the coach's decision)}}"""
    out = defaultdict(dict)
    for year in range(2020, 2028):
        d = pd.read_csv(folder / f'player_box_{year}.csv', low_memory=False, usecols=[
            'game_id', 'athlete_id', 'team_id', 'minutes', 'reason', 'season_type', 'free_throws_made', 'free_throws_attempted', *FIELDS])
        d = d[d.season_type == 2].drop_duplicates(['game_id', 'athlete_id'])
        number = d[['minutes', 'free_throws_made', 'free_throws_attempted', *FIELDS]].apply(pd.to_numeric, errors='coerce').fillna(0.0)
        number['free_throws_missed'] = number.free_throws_attempted - number.free_throws_made
        coach = d.reason.astype(str).str.contains("COACH'S")
        for game, team, player, minutes, score, sat in zip(d.game_id.astype(str), d.team_id.astype(str), d.athlete_id.astype(str),
                                                           number.minutes, ae.game_score(number), coach):
            out[(game, team)][player] = (minutes, score, sat)
    return out


def values(games, box, share=1.0, traded=False):
    """{game id: home value - away value}; ``share``: part of the absences known in time; ``traded``: count players who left."""
    plays = defaultdict(list)
    for g in games:
        for side in ('home', 'away'):
            for player, (minutes, _, _) in box.get((g['id'], g[side]), {}).items():
                if minutes > 0:
                    plays[(player, sr.season_of(g['day']))].append((g['start'], g[side]))
    chance, out, windows, season = random.Random(1), {}, {}, None
    for g in games:
        year = sr.season_of(g['day'])
        if year != season:
            season, windows = year, defaultdict(lambda: deque(maxlen=10))
        both = []
        for team in (g['home'], g['away']):
            today, window = box.get((g['id'], team)), windows[team]
            if today is None or len(window) < ae.MIN_GAMES:
                continue
            totals = defaultdict(lambda: [0.0, 0.0])
            for rows in window:
                for player, (minutes, score, _) in rows.items():
                    if minutes > 0:
                        totals[player][0] += minutes
                        totals[player][1] += score
            lost = 0.0
            for player, (minutes, score) in totals.items():
                if player in today and (today[player][0] > 0 or today[player][2]):
                    continue
                if not traded and next((t for start, t in plays[(player, year)] if start > g['start']), team) != team:
                    continue
                if chance.random() <= share:
                    lost += ae.value(len(window), minutes, score)
            both.append(lost)
        if len(both) == 2:
            out[g['id']] = both
        for team in (g['home'], g['away']):
            if (g['id'], team) in box:
                windows[team].append(box[(g['id'], team)])
    return out


def main(argv):
    folder = Path(argv[1])
    games, _ = load(folder)
    rating, box = sr.replay(sr.fresh_state(), games)[0], boxes(folder)
    spreads = {}
    for year in range(2021, 2028):
        spreads.update({k: float(v[1]) for k, v in json.loads((folder / f'spread_{year}.json').read_text()).items()
                        if v[0].lower() == 'true' and v[1]})
    for name, options in (('all absences known', {}), ('traded players counted too', dict(traded=True)),
                          ('70% known', dict(share=.7)), ('50% known', dict(share=.5))):
        lost = values(games, box, **options)
        use = [g for g in games if g['id'] in lost and sr.season_of(g['day']) >= 2021]
        year, day = np.array([sr.season_of(g['day']) for g in use]), np.array([g['day'].toordinal() for g in use])
        forecast = np.array([(rating[g['id']]['home'], rating[g['id']]['away']) for g in use])
        actual, both = np.array([g['score'] for g in use], float), np.array([lost[g['id']] for g in use])
        miss, x = (actual - forecast) @ [1, -1], both @ [1, -1]
        fit, exam = year <= 2025, year >= 2026
        change = abs(miss - ae.POINTS * x) - abs(miss)
        print(f'\n== {name}: {fit.sum()} fitting games, {exam.sum()} exam games; slope on the fitting games {np.polyfit(x[fit], miss[fit], 1)[0]:.3f}')
        for label, part in (('exam', exam), ('exam, effect of 2+ points', exam & (abs(ae.POINTS * x) >= 2)), ('2025/26', year == 2026), ('2026/27', year == 2027)):
            print(f'{label}: {part.sum()} games, margin error {abs(miss[part]).mean():.2f} -> {(abs(miss) + change)[part].mean():.2f}, change', interval(day[part], change[part]))
        if options:
            continue
        slope = np.polyfit(both.sum(1)[fit], ((actual - forecast).sum(1))[fit], 1)
        total = abs((actual - forecast).sum(1) - np.polyval(slope, both.sum(1))) - abs((actual - forecast).sum(1))
        print('exam total change', interval(day[exam], total[exam]))
        line = np.array([spreads.get(g['id'], np.nan) for g in use])
        lined = exam & np.isfinite(line)
        market = abs(actual @ [1, -1] - line)
        print(f'market error {market[lined].mean():.2f}; corrected rating - market', interval(day[lined], (abs(miss) + change - market)[lined]))


if __name__ == '__main__':
    main(sys.argv)
