"""Which team a published İddaa handicap belongs to, proven from the bulletin's own two prices.

İddaa prints one signed number and the outcomes "1" and "2" without saying whose handicap the number is.
Approval: FAZ ONAY — Harman ölçümü ve Avrupa handikabı (02.01.2027). The proof needs no model and no
second source, only an order that must hold inside one bulletin and one scope:

  the home team gives points -> covering is harder than winning -> P(home covers) < P(home wins)
  the home team gets points  -> covering is easier than winning -> P(home covers) > P(home wins)

The number is the home team's when its sign and this order agree. Both probabilities have the bookmaker's
margin removed; a distance under MIN_DISTANCE proves nothing. One contradicting offer leaves the whole
bulletin unverified: a line is never converted, flipped or guessed.

Only EuroLeague and EuroCup lines are marked. NBA already has sources with a documented side; there
side_agreement only checks this proof against them. Of several offers only the one nearest to even prices is
marked, because alternative lines would move the median line away from the market's own.
"""
from statistics import median

from core.team_identity import digest
from hybrid_engine.period_decision_layer import _no_vig_pair

LEAGUES = ('EUROLEAGUE', 'EUROCUP')
MIN_DISTANCE = 0.05
BASIS = 'PRICE_ORDER_AGAINST_WINNER'


def _home_probability(prices):
    pair = _no_vig_pair(prices, ('home',), ('away',))
    return None if pair is None else pair[0]


def offer_side(line, handicap_prices, winner_prices):
    """'HOME', 'AWAY' or None (not provable) for one offer; prices are {home: ..., away: ...} decimals."""
    cover, win = _home_probability(handicap_prices), _home_probability(winner_prices)
    if type(line) not in (int, float) or line == 0 or cover is None or win is None:
        return None
    if abs(cover - win) < MIN_DISTANCE:
        return None
    return 'HOME' if (line > 0) == (cover > win) else 'AWAY'


def _payloads(quotes):
    return [q['payload'] for q in quotes or () if isinstance(q, dict) and isinstance(q.get('payload'), dict)
            and q['payload'].get('period') == 'FULL']


def proven_side(quotes):
    """(side, the payload of the offer nearest to even prices) of one İddaa bulletin, else (None, None)."""
    own = [p for p in _payloads(quotes) if p.get('source_provider') == 'IDDAA']
    winners = [p for p in own if p.get('market') == 'WINNER']
    offers = [p for p in own if p.get('market') == 'HOME_HANDICAP' and type(p.get('line')) in (int, float)
              and _home_probability(p.get('prices')) is not None]
    if len(winners) != 1 or len({p.get('source_evidence_sha256') for p in winners + offers}) != 1:
        return None, None
    sides = {offer_side(p['line'], p['prices'], winners[0].get('prices')) for p in offers} - {None}
    if len(sides) != 1:
        return None, None
    return sides.pop(), min(offers, key=lambda p: (abs(_home_probability(p['prices']) - .5), abs(p['line'])))


def verified_handicaps(quotes):
    """The same quotes; the proven EuroLeague/EuroCup line is a marked copy with its own hash."""
    side, main = proven_side(quotes)
    if side != 'HOME' or main.get('league') not in LEAGUES:
        return quotes
    marked = dict(main, handicap_orientation_verified=True, handicap_orientation_basis=BASIS)
    return [dict(q, payload=marked, sha256=digest(marked)) if isinstance(q, dict) and q.get('payload') is main else q
            for q in quotes]


def side_agreement(quotes):
    """Does the proof agree with the other sources' verified home line? None without both."""
    side, main = proven_side(quotes)
    known = [p['line'] for p in _payloads(quotes) if p.get('source_provider') != 'IDDAA'
             and p.get('market') == 'HOME_HANDICAP' and p.get('handicap_orientation_verified') is True
             and type(p.get('line')) in (int, float)]
    if side is None or not known or median(known) == 0:
        return None
    return (main['line'] > 0) == (median(known) > 0) if side == 'HOME' else (main['line'] > 0) != (median(known) > 0)
