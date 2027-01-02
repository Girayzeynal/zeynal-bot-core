"""Güncel durum: what market and roster say NOW beside a forecast that was sealed earlier.

Owner's request, 02.01.2027: a forecast sealed before the lines opened kept answering "VERİ YOK" hours after
they had opened. The seal still never changes; when /analyze shows an earlier forecast again, this module reads
the market and ESPN's injury list once more and the reply shows both moments. Nothing is stored, sealed or given
to the official model; the güç modeli and the candidate (both shadow) are worked out again with what is known now.

Free sources only: ESPN's scoreboard already read by this request, its page of the game and the İddaa bulletin.
The Odds API is never asked here. A source that does not answer leaves the sealed moment in place and is named.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import html
import logging
import time

LOG = logging.getLogger(__name__)
IST = timezone(timedelta(hours=3))
CUTOFF_SECONDS = 300
SCOREBOARD = '/apis/site/v2/sports/basketball/nba/scoreboard?'
GONE = ('OUT', 'SUSPENDED')
SHOWN = 8


def _quotes(snapshot, service, now):
    """Current quotes of this fixture from the cached scoreboard and the bulletin."""
    from verified_analysis import _admit_espn_market_quotes
    target = dict({k: snapshot[k] for k in ('league', 'season', 'fixture_id', 'provider_fixture_ids', 'fixture_start_utc', 'home', 'away',
                                            'model_version', 'model_digest')},
                  home_team_id=snapshot['home']['provider_id'], away_team_id=snapshot['away']['provider_id'], prediction_generated_at_utc=now)
    out = []
    bulletin = getattr(service, '_iddaa_bulletin', None)
    if bulletin is not None:
        try:
            from hybrid_engine.production_markets import iddaa_quotes
            record = bulletin.review(snapshot['league'], target, return_observation=True)
            if isinstance(record, dict):
                out += iddaa_quotes(record, target, target, int(time.time()))
        except Exception as exc:
            LOG.warning('current İddaa line unavailable: %s', type(exc).__name__)
    if snapshot['league'] == 'NBA':
        receipts = [deepcopy(r) for (provider, url), r in list((getattr(service, 'cache', None) or {}).items()) if provider == 'ESPN' and SCOREBOARD in url]
        out += _admit_espn_market_quotes(receipts, target, int(time.time()))[0]
    return out


def _roster(snapshot, service, now):
    """ESPN's current list as roster signals, or None when it could not be read completely."""
    from hybrid_engine import current_roster as cr
    from hybrid_engine.roster_participation import SUMMARY_URL
    from verified_history import checked_fetch
    game = str(snapshot['provider_fixture_ids'][0])
    document = checked_fetch(service.fetch, 'ESPN', SUMMARY_URL + game)['document']
    competition, = document['header']['competitions']
    sides = {c['homeAway']: c['team'] for c in competition['competitors']}
    if (str(document['header']['id']) != game or cr.utc(competition['date']) != snapshot['fixture_start_utc']
            or any(str(sides[s]['id']) != snapshot[s]['provider_id'] for s in ('home', 'away'))):
        raise ValueError('CURRENT_ROSTER_GAME_MISMATCH')
    teams = {s: dict(id=str(t['id']), name=t['displayName'], abbreviation=t['abbreviation']) for s, t in sides.items()}
    rows, rejected, _ = cr.espn_rows_detailed(document, teams, now)
    if rejected:
        return None
    return [dict(team_id=r['team_id'], team_abbreviation=r['team_abbreviation'], player_id=r['player_id'], player=r['player_name'],
                 status='OUT' if r['status'].upper() in GONE else r['status'].upper(), sources=['ESPN'],
                 source_status='SINGLE_SOURCE_UNCONFIRMED', model_effect_applied=False) for r in rows]


def collect(snapshot, service, clock=time.time):
    """dict(at, snapshot, market, roster) or None once the game is about to start. ``snapshot`` is a copy of the sealed
    one with the quotes and roster that could be read now; the two flags say which were."""
    now = int(clock())
    if snapshot.get('league') not in ('NBA', 'EUROLEAGUE', 'EUROCUP') or snapshot['fixture_start_utc'] - now <= CUTOFF_SECONDS:
        return None
    current, quotes, rows = deepcopy(snapshot), [], None
    try:
        quotes = _quotes(snapshot, service, now)
    except Exception as exc:
        LOG.warning('current market unavailable: %s', type(exc).__name__)
    if snapshot['league'] == 'NBA':
        try:
            rows = _roster(snapshot, service, now)
        except Exception as exc:
            LOG.warning('current roster unavailable: %s', type(exc).__name__)
    if quotes:
        current['market_snapshot'] = quotes
    if rows is not None:
        current['roster_evidence'] = dict(pre_signals=rows, records=[])
    return dict(at=now, snapshot=current, market=bool(quotes), roster=rows is not None)


def line_of(snapshot):
    """Market total and home margin of the full game by the cards' own median rule."""
    from hybrid_engine.period_decision_layer import market_consensus
    found = market_consensus(snapshot.get('market_snapshot') or ())
    return dict(total=found.get('market_total'), margin=found.get('market_implied_home_margin'))


def _gone(snapshot):
    from hybrid_engine.roster_participation import entries
    return {e['name'].casefold(): e for e in entries(snapshot) if e['status'] == 'OUT'}


def moment(timestamp):
    return f'{datetime.fromtimestamp(timestamp, IST):%d.%m %H:%M}'


def text(sealed, state):
    """The block above the five cards."""
    from hybrid_engine.strength_rating import _num
    current, prediction = state['snapshot'], sealed['prediction']
    out = [f"🔄 <b>GÜNCEL DURUM</b> · {moment(state['at'])} TSİ",
           f"Skor tahmini {moment(sealed['prediction_generated_at_utc'])} TSİ'de mühürlendi ve değişmedi. Piyasa ve kadro şimdi yeniden okundu."]
    before, after = line_of(sealed), line_of(current) if state['market'] else dict(total=None, margin=None)
    for key, name, model, sign, sides in (('total', 'Toplam', prediction['home'] + prediction['away'], False, ('▲ ÜST', '▼ ALT')),
                                          ('margin', 'Ev farkı', prediction['home'] - prediction['away'], True, ('EV', 'DEP'))):
        show = lambda value: 'yok' if value is None else _num(value, sign=sign)
        row = f'{name} · model {_num(model, sign=sign)} · piyasa: tahmin anında {show(before[key])}, şimdi <b>{show(after[key])}</b>'
        if after[key] is not None:
            gap = round(model - after[key], 1)
            row += ' · model piyasayla aynı' if gap == 0 else f' · model {sides[gap < 0]} tarafında ({_num(gap, sign=True)})'
        out.append(row)
    if not state['market']:
        out.append('Piyasa şu anda da okunamadı ya da bu maç için henüz açılmadı.')
    if sealed['league'] == 'NBA' and not state['roster']:
        out.append('Kadro şu anda okunamadı; aşağıdaki liste tahmin anına aittir.')
    elif state['roster']:
        then, now = _gone(sealed), _gone(current)
        names = lambda keys, rows: ', '.join(html.escape(rows[k]['name']) for k in keys[:SHOWN]) + (f' ve {len(keys) - SHOWN} oyuncu daha' if len(keys) > SHOWN else '')
        new, back = sorted(now.keys() - then.keys()), sorted(then.keys() - now.keys())
        out.append('Oynamıyor (ESPN): ' + (names(sorted(now), now) if now else 'kimse yok'))
        if new:
            out.append('⚠️ Tahminden sonra eklenen: ' + names(new, now))
        if back:
            out.append('Artık oynamıyor denmeyen: ' + names(back, then))
        if now:
            out.append('Resmî tahmin eksik oyuncuları hesaba katmaz.')
    out.append('Taraf oynama önerisi değildir. Aşağıdaki 5 bölüm tahmin anına aittir.')
    return '\n'.join(out)
