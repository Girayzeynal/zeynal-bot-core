"""İddaa fiyat karşılaştırması: what İddaa's odds cost against the other bookmakers of the same seal (read-only).

Approval: FAZ ONAY — İddaa oran karşılaştırması (02.01.2027). İddaa's odds are lower than everyone else's
on nearly every offer, so "lower than abroad" says nothing. This block says how much lower, in money:

* Fair price: the median win probability of the other bookmakers on exactly the same line, their own margin
  removed (the two-sided proportional rule of the cards). Different lines are never converted.
* Cost: probability x İddaa's odds - 1, as TL per 100 TL staked, if the other bookmakers are right.
* Needed hit rate: 1 / odds.

Only the quotes already sealed with the forecast are read: no request, no credit, nothing written. İddaa does
not say whose handicap it prints; the number is used only when it has the sign of the other bookmakers' home
line and lies within SAME_LINE points of it. It is a price comparison, never a bet suggestion.
"""
from datetime import datetime
import html
from statistics import median
from zoneinfo import ZoneInfo

from hybrid_engine.market_scorecard import _num

IST = ZoneInfo('Europe/Istanbul')
TITLE = '💰 <b>İDDAA FİYAT KARŞILAŞTIRMASI</b>'
MARKETS = ('WINNER', 'HOME_HANDICAP', 'TOTAL')
SAME_LINE = 3
STALE_SECONDS = 600
LARGE_MARGIN = 0.15          # one point is worth about 4-6 TL per 100; two do not repay a margin above this


def _offer(quote):
    """(market, line, (home or over, away or under), source, book) of one full-game two-way offer, else None."""
    p = quote.get('payload') if isinstance(quote, dict) else None
    if not isinstance(p, dict) or p.get('period') != 'FULL' or p.get('market') not in MARKETS or type(p.get('line')) not in (int, float):
        return None
    prices = p.get('prices') or dict(over=p.get('decimal_over_or_home_cover'), under=p.get('decimal_under_or_away_cover'))
    if set(prices) not in ({'over', 'under'}, {'home', 'away'}):
        return None
    pair = (prices.get('over', prices.get('home')), prices.get('under', prices.get('away')))
    if any(type(v) not in (int, float) or not 1 < v <= 1001 for v in pair):
        return None
    iddaa = p.get('source_provider') == 'IDDAA'
    if iddaa and p.get('declared_scope') != 'INCLUDING_OVERTIME':
        return None
    if not iddaa and p['market'] == 'HOME_HANDICAP' and p.get('handicap_orientation_verified') is not True:
        return None
    return p['market'], float(p['line']), pair, iddaa, ''.join(str(p.get('bookmaker') or '').casefold().split())


def _margin(pair):
    return 1 / pair[0] + 1 / pair[1] - 1


def compare(quotes):
    """One row per market İddaa offers; ``chance`` is None without another bookmaker on the same line."""
    offers = [o for o in map(_offer, quotes or ()) if o]
    rows = []
    for market in MARKETS:
        others = {}                                          # one offer per book and line: ESPN repeats a book
        for kind, line, pair, iddaa, book in offers:
            if kind == market and not iddaa:
                others.setdefault((book, line), pair)
        typical = median(line for _, line in others) if others else None
        own = []
        for kind, line, pair, iddaa, _ in offers:
            if kind != market or not iddaa:
                continue
            if market == 'HOME_HANDICAP' and (typical is None or line * typical <= 0 or abs(line - typical) > SAME_LINE):
                continue
            same = [other for (_, at), other in others.items() if at == line]
            own.append(dict(market=market, line=line, odds=pair, margin=_margin(pair), typical=typical, books=len(same),
                            other_margin=median(map(_margin, same)) if same else None,
                            chance=median(1 / a / (1 / a + 1 / b) for a, b in same) if same else None))
        if own:
            rows.append(min(own, key=lambda r: (r['chance'] is None, abs(r['odds'][0] - r['odds'][1]))))
    return rows


def _row(r, home, away):
    line, typical = r['line'], r['typical']
    name, sides = {'WINNER': ('Kazanan (uzatma dahil)', (home, away)),
                   'HOME_HANDICAP': ('Handikap', (f'{home} {_num(line, sign=True)}', f'{away} {_num(-line, sign=True)}')),
                   'TOTAL': (f'Toplam {_num(line)}', ('ÜST', 'ALT'))}[r['market']]
    if r['chance'] is not None:
        out = [f'• {name}']
        for side, odds, chance in zip(sides, r['odds'], (r['chance'], 1 - r['chance'])):
            cost = 100 * (chance * odds - 1)
            out.append(f"   {side}: {_num(odds, 2)} · adil {_num(1 / chance, 2)} · 100 TL’de {_num(cost, 0, sign=True)}" + (' ❗' if cost > 0 else ''))
        return '\n'.join(out)
    text = f"• {name}\n   " + ' · '.join(f'{side}: {_num(odds, 2)}' for side, odds in zip(sides, r['odds'])) + '\n   '
    if typical is None or typical == line:
        return text + 'karşılaştıracak teklif yok'
    # A higher number helps the home side of a handicap and the under of a total.
    better = sides[0] if (line > typical) == (r['market'] == 'HOME_HANDICAP') else sides[1]
    return (text + f"diğerlerinde çizgi {_num(typical, sign=r['market'] == 'HOME_HANDICAP')}: fark {_num(abs(line - typical))} sayı, "
            f'{better} lehine; oranlar doğrudan karşılaştırılamaz')


def block(snapshot, now):
    """Text for one sealed forecast, or None when it holds no İddaa offer. Reads the snapshot only."""
    rows = compare(snapshot.get('market_snapshot'))
    if not rows:
        return None
    home, away = (html.escape(str(snapshot[s].get('official_name') or s)[:40]) for s in ('home', 'away'))
    sealed = snapshot.get('prediction_generated_at_utc') or snapshot['created_at_utc']
    compared = [r for r in rows if r['chance'] is not None]
    even = min((o for r in rows for o in r['odds']), key=lambda o: abs(o - 2 / (1 + median(r['margin'] for r in rows))))
    out = [f"{TITLE} · {datetime.fromtimestamp(sealed, IST):%d.%m %H:%M} fiyatları",
           f"Şirket payı: İddaa %{_num(100 * median(r['margin'] for r in rows), 0)}"
           + (f" · diğerleri %{_num(100 * median(r['other_margin'] for r in compared), 0)} (en çok {max(r['books'] for r in compared)} şirket)" if compared else ''),
           *(_row(r, home, away) for r in rows),
           f"Başa baş için gereken isabet: {_num(even, 2)} oranda %{_num(100 / even, 0)}."]
    if compared:
        out.append('100 TL’de: diğer şirketlerin olasılığı doğruysa bahsin ortalama kazancı (+) ya da kaybı (−).')
    if any(r['typical'] not in (None, r['line']) and r['margin'] > LARGE_MARGIN and abs(r['line'] - r['typical']) <= 2 for r in rows):
        out.append('1–2 sayılık çizgi farkı İddaa’nın payını kapatmaz.')
    if any(chance * odds > 1 for r in compared for odds, chance in zip(r['odds'], (r['chance'], 1 - r['chance']))):
        out.append('❗ İddaa diğerlerinden iyi fiyat veriyor; geç güncellenmiş ya da hatalı oran da olabilir, bültenden kontrol edin.')
    if now - sealed > STALE_SECONDS:
        out.append('Bu fiyatlar mühür anına ait; şimdi değişmiş olabilir.')
    return '\n'.join(out + ['Bahis önerisi değildir.'])
