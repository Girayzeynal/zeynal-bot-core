"""Aday model (shadow): the NBA home margin and winning chance that may one day replace the sealed forecast.

Ana proje, adım 2 (02.01.2027). Candidate = güç modeli + effect of the absent players + one fixed spread around
the margin. The spreads were fitted on 2020/21-2024/25 (5,605 games); on the 1,546 games after that the stated
chances held (scripts/run_candidate_research.py, docs/candidate-20270102.md). Nothing here is sealed, archived or
a model input, and MODEL_DIGEST does not know it.

The live exam below was fixed before its first game and must not be changed by looking at results: it is taken
once, on the first games that reach GAMES, DAYS and SURE_GAMES together. A passed exam changes nothing by itself.
"""
import math

from hybrid_engine import market_scorecard as ms
from hybrid_engine.strength_rating import win_probability

SPREAD, SPREAD_NO_ROSTER, SPREAD_OFFICIAL, HALF = 13.05, 13.45, 12.8, 0.674490
HIGH, MIDDLE = .80, .70
# label -> (games, % right) on the 1,546 games after the fitting seasons
PAST = {'YÜKSEK': (244, 85), 'ORTA': (369, 75), 'DÜŞÜK': (931, 61)}
GAMES, DAYS, SURE_GAMES, TOLERANCE = 300, 30, 100, 8.0


def view(margin, absence=None, market=None):
    """Chance, label and range for a rating margin, the change by the absent players and the market's home margin."""
    known = absence is not None
    spread = SPREAD if known else SPREAD_NO_ROSTER
    margin += absence or 0.0
    chance = win_probability(margin, spread)
    sure = max(chance, 1 - chance)
    level = 'YÜKSEK' if sure >= HIGH else 'ORTA' if sure >= MIDDLE else 'DÜŞÜK'
    against = market is not None and market * margin < 0
    if against:
        level = 'DÜŞÜK'
    elif market is None and level == 'YÜKSEK':            # the label was measured beside a market line
        level = 'ORTA'
    return dict(margin=margin, home=chance, side='home' if margin >= 0 else 'away', sure=sure, level=level, roster=known,
                market='none' if market is None else 'against' if against else 'same',
                low=margin - HALF * spread, high=margin + HALF * spread)


def line(v, names):
    """The candidate's line in the güç modeli block (plain text)."""
    notes = [*([] if v['roster'] else ['eksik oyuncu bilgisi yok']),
             *({'none': ['piyasa çizgisi yok'], 'against': ['piyasa diğer takımı önde görüyor']}.get(v['market'], []))]
    return (f"🎯 Aday tahmin (sınavda): {names[v['side']]} %{100 * v['sure']:.0f} ihtimalle kazanır · güven {v['level']}"
            + (f" ({', '.join(notes)})" if notes else ''))


def exam_rows(rows, rosters, finals):
    """One row per finished game since the first roster record; a game without a record counts, rated without one."""
    if not rosters:
        return []
    shifts = {r['game_id']: r['margin_shift'] for r in rosters if r['stage'] == '60'}
    first, out = min(r['start_utc'] for r in rosters), []
    for r in rows:
        final = finals.get(r['game_id'])
        if final is None or r['start_utc'] < first or r['rating']['margin'] is None or r['last']['margin'] is None:
            continue
        v, official = view(r['rating']['margin'], shifts.get(r['game_id'])), r['model']['margin']
        actual, close = final[0] - final[1], r['last']['margin']
        won, chance = actual > 0, win_probability(official, SPREAD_OFFICIAL)
        out.append(dict(day=r['day'], sure=v['sure'], right=(v['side'] == 'home') == won, official_right=(official > 0) == won,
                        error=abs(actual - v['margin']), official_error=abs(actual - official),
                        line=abs(close - v['margin']) - abs(close - official), score=(v['home'] - won) ** 2 - (chance - won) ** 2))
    return sorted(out, key=lambda r: r['day'])


def exam(rows):
    """(rows the exam is taken on, complete): whole days, up to the first day on which all three counts are reached."""
    used, sure = [], 0
    for i, r in enumerate(rows):
        used.append(r)
        sure += r['sure'] >= MIDDLE
        last_of_day = i + 1 == len(rows) or rows[i + 1]['day'] != r['day']
        if last_of_day and len(used) >= GAMES and sure >= SURE_GAMES and len({u['day'] for u in used}) >= DAYS:
            return used, True
    return used, False


def conditions(used):
    """[(name, value as text, passed)], all four needed."""
    days, mean = {}, lambda values: sum(values) / len(values)
    for r in used:
        days.setdefault(r['day'], []).append(r['line'])
    near, _, high = ms.day_interval(days)
    error = mean([r['error'] - r['official_error'] for r in used])
    score = mean([r['score'] for r in used])
    sure = [r for r in used if r['sure'] >= MIDDLE]
    said, got = (100 * mean([r[k] for r in sure]) if sure else None for k in ('sure', 'right'))
    return [('Son çizgiye resmî modelden daha yakın', f'{ms._num(near, 2, sign=True)} sayı', high is not None and high < 0),
            ('Ev farkı hatası daha büyük değil', f'{ms._num(error, 2, sign=True)} sayı', error <= 0),
            (f'%70 üstü güvende fark en çok {TOLERANCE:.0f} puan', f'dedi %{said:.0f}, oldu %{got:.0f} ({len(sure)} maç)' if sure else 'henüz maç yok',
             bool(sure) and abs(said - got) <= TOLERANCE),
            ('Yüzde hatası (Brier) daha büyük değil', ms._num(score, 3, sign=True), score <= 0)]


def lines(rows, rosters, finals):
    """ADAY MODEL SINAVI of /otomatik_karne."""
    used, complete = exam(exam_rows(rows, rosters, finals))
    out = ['', 'ADAY MODEL SINAVI · gölge, resmî tahmin değil']
    if not used:
        return out + ['• Henüz sayılan maç yok: kadro kaydı, son çizgisi ve finali olan maçlar sayılır.']
    right = lambda key: f"%{100 * sum(r[key] for r in used) / len(used):.0f}"
    sure = sum(r['sure'] >= MIDDLE for r in used)
    out += [f"• {len(used)}/{GAMES} maç · {len({r['day'] for r in used})}/{DAYS} gün · %70 üstü güven {sure}/{SURE_GAMES} maç",
            f"• Kazananı bilme: aday {right('right')} · resmî {right('official_right')}"]
    checks = conditions(used)
    out += [f"• {'✅ ' if ok else '❌ '}{name}: {value}" if complete else f'• {name}: {value}' for name, value, ok in checks]
    if complete:
        return out + ['• SONUÇ: ' + ('GEÇTİ. Resmî modele geçiş ayrı onay ister.' if all(ok for _, _, ok in checks) else 'GEÇEMEDİ. Bu sezon geçiş yapılmaz.')]
    return out + ['• Sınav sürüyor; ara sayılar hüküm değildir.']
