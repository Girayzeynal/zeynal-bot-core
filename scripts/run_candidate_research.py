"""Measure hybrid_engine/candidate.py on past NBA seasons: do the stated winning chances come true?

Usage: python3 scripts/run_candidate_research.py DATA_DIR      (DATA_DIR as for scripts/run_absence_research.py)

90% of the absent players' value counts as known, the share of an hour before the start. The spreads are fitted on
2021-2025 and every table below them is 2026-2027. Final scores, overtime included. No network, nothing written.
"""
import json
from pathlib import Path
import sys

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from hybrid_engine import absence_effect as ae, candidate as cd, strength_rating as sr
from run_absence_research import boxes, values
from run_strength_research import interval, load, sealed

chance = np.vectorize(sr.win_probability)


def fitted_spread(margin, won):
    def loss(spread):
        p = np.clip(chance(margin, spread), 1e-9, 1 - 1e-9)
        return -np.where(won, np.log(p), np.log(1 - p)).mean()
    return min(np.arange(9, 22, .05), key=loss)


def main(argv):
    folder = Path(argv[1])
    games, periods = load(folder)
    for g in games:
        g['measured'] = sr.season_of(g['day']) >= 2021
    live, rating, box = sealed(games, periods), sr.replay(sr.fresh_state(), games)[0], boxes(folder)
    lines = {}
    for year in range(2021, 2028):
        lines.update({k: float(v[1]) for k, v in json.loads((folder / f'spread_{year}.json').read_text()).items() if v[0].lower() == 'true' and v[1]})
    lost = {share: values(games, box, share=share) for share in (.9, .4)}
    use = [g for g in games if g['id'] in live and g['id'] in lost[.9]]
    year, day = np.array([sr.season_of(g['day']) for g in use]), np.array([g['day'].toordinal() for g in use])
    actual = np.array([sum(periods[g['id']][0]) - sum(periods[g['id']][1]) for g in use], float)
    official = np.array([live[g['id']][0] - live[g['id']][1] for g in use])
    plain = np.array([rating[g['id']]['home'] - rating[g['id']]['away'] for g in use])
    shift = {share: np.array([ae.POINTS * (v[g['id']][0] - v[g['id']][1]) for g in use]) for share, v in lost.items()}
    market, won = np.array([lines.get(g['id'], np.nan) for g in use]), actual > 0
    fit, exam = year <= 2025, year >= 2026
    print(f'{fit.sum()} fitting games, {exam.sum()} exam games')
    for name, margin, spread in (('candidate', plain + shift[.9], cd.SPREAD), ('without a roster', plain, cd.SPREAD_NO_ROSTER), ('official', official, cd.SPREAD_OFFICIAL)):
        print(f'spread, {name}: fitted {fitted_spread(margin[fit], won[fit]):.2f}, in the code {spread}')
    miss = lambda margin: abs(actual - margin)
    for label, part in (('2025/26 and 2026/27', exam), ('2026/27', year == 2027)):
        print(f'\n== {label}: {part.sum()} games; margin error official {miss(official)[part].mean():.2f}, rating {miss(plain)[part].mean():.2f},'
              f' candidate {miss(plain + shift[.9])[part].mean():.2f} (40% of the absences known: {miss(plain + shift[.4])[part].mean():.2f})')
        print('candidate - official', interval(day[part], (miss(plain + shift[.9]) - miss(official))[part]))
        seen = part & np.isfinite(market)
        print('candidate - market  ', interval(day[seen], (miss(plain + shift[.9]) - miss(market))[seen]))
        for name, margin, spread in (('candidate', plain + shift[.9], cd.SPREAD), ('official', official, cd.SPREAD_OFFICIAL)):
            p = chance(margin, spread)
            sure, right = np.maximum(p, 1 - p), (margin > 0) == won
            print(f'{name}: winner {100 * right[part].mean():.1f}%; said -> came true: ' + ', '.join(
                f'{100 * sure[b].mean():.0f} -> {100 * right[b].mean():.0f} ({b.sum()})' for low, high in ((.5, .6), (.6, .7), (.7, .8), (.8, 1.1))
                for b in [part & (sure >= low) & (sure < high)] if b.any()))
    levels = np.array([cd.view(m, s, line)['level'] for m, s, line in zip(plain, shift[.9], market)])
    right = (plain + shift[.9] > 0) == won
    for level in cd.PAST:
        part = exam & np.isfinite(market) & (market != 0) & (levels == level)
        print(f'label {level}: {part.sum()} games, {100 * right[part].mean():.0f}% right; in the code {cd.PAST[level]}')


if __name__ == '__main__':
    main(sys.argv)
