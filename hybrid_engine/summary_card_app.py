"""Özet kart (Telegram Mini App): the /analyze summary as one HTML page, opened from a button.

Approval: FAZ ONAY — Özet kart (Mini App), 30.12.2026. Design: the owner's card image.

* Read-only. The page shows the same report the five text cards show, from the same in-memory
  report cache the detail buttons read (``bot_data['premium_reports']``). Nothing is written: no
  archive, no /data, no forecast. The model, MODEL_DIGEST, pins and the Faz 4 seal are untouched.
* Layout (02.01.2027, the owner's request "daha gelişmiş"): five tabs; the match, the roster warning and
  two charts first, every technical line of the text cards one tap away. Nothing was dropped.
* Honest by construction. Numbers come from the recorded prediction fields only; the güç modeli (shadow)
  is always named as such and comes from the block under the text cards. The market table (``_compared``)
  reads the quotes stored in the record: the match row by the cards' rule, the half and the quarters from
  lines of that very period; a handicap counts only when its side is documented or proven from the
  bulletin's own prices (hybrid_engine/handicap_orientation.py). No line is halved or estimated. Every market and
  roster statement is the exact line of the text cards (the same rules, the same labels: LEAN — PLAY
  DEĞİL, NOT_CALIBRATED, CLV_NOT_VERIFIED, taraf türetilmedi ...); nothing is re-derived here.
* Access. The page itself holds no data. Its data request must carry Telegram's signed init data,
  checked with the bot token (HMAC, Telegram Mini App rules); the user must be on the access list,
  in an allowed chat, and the report must belong to that private chat. Otherwise 403. A missing
  report (expired or after a restart) is 404, as the detail buttons say "oturum sona erdi".
* Switch. ``ENABLED`` below; False removes the button and both routes answer 404. The button is
  added only in private chats (Telegram allows Mini App inline buttons only there).
"""
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from statistics import median
from urllib.parse import parse_qsl

from hybrid_engine.candidate import PAST

ENABLED = True                      # kill switch (one line; the deploy carries no environment changes)
PAGE_PATH = '/kart'
DATA_PATH = '/kart/veri'
INIT_DATA_HEADER = 'X-Telegram-Init-Data'
INIT_DATA_MAX_AGE = 3600            # seconds; the page asks for its data right after it opens
TOKEN = re.compile(r'[0-9a-f]{12}')
EVEN = 0.02                         # a favourite needs more than a 52% share of the two prices
IST = timezone(timedelta(hours=3))
_TAG = re.compile(r'<[^>]+>')
STATUSES = ('OUT', 'DOUBTFUL', 'GTD', 'DAY-TO-DAY', 'QUESTIONABLE', 'PROBABLE')
_PRE = re.compile(r'<pre>.*?</pre>', re.S)


def base_url(environ=None):
    """The app's public HTTPS address from Fly's own FLY_APP_NAME; None when it is not set."""
    env = os.environ if environ is None else environ
    name = env.get('FLY_APP_NAME')
    return f'https://{name}.fly.dev' if isinstance(name, str) and re.fullmatch(r'[a-z0-9-]{1,63}', name) else None


def with_button(markup, token, chat_id, environ=None):
    """The same keyboard with a last 'Kartı aç' row; unchanged when off, not private or no address."""
    url = base_url(environ)
    if not ENABLED or url is None or type(chat_id) is not int or chat_id <= 0 or not TOKEN.fullmatch(str(token)):
        return markup
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    rows = [list(row) for row in markup.inline_keyboard]
    rows.append([InlineKeyboardButton('🃏 Kartı aç', web_app=WebAppInfo(url=f'{url}{PAGE_PATH}?t={token}'))])
    return InlineKeyboardMarkup(rows)


# --- view --------------------------------------------------------------------------------------
def _number(value):
    return float(value) if type(value) in (int, float) and value == value and abs(value) != float('inf') else None


def _lines(card):
    """Plain lines of one text card: tables (<pre>) out, tags out, entities decoded; the heading dropped."""
    text = html.unescape(_TAG.sub('', _PRE.sub('', card)))
    return [line.strip() for line in text.split('\n') if line.strip()][1:]


def _market_lines(snapshot, total, margin):
    """The market total and implied home margin that the text cards compare with (their own rules), or None."""
    from hybrid_engine import universal_premium_ui as ui
    decision = (((snapshot.get('prediction') or {}).get('multilayer') or {}).get('market_decision')) or {}
    if total is None:
        return dict(total=None, margin=None)
    if (decision.get('market_verified') is True and snapshot.get('market_snapshot')
            and ui._canonical_market_label(snapshot) in ui._SUMMARY_MARKET_LABELS):
        return dict(total=_number(decision.get('market_total')), margin=_number(decision.get('market_implied_home_margin')))
    espn = ui._market_line_comparison(snapshot, total, margin) if margin is not None else {}
    if espn:
        return dict(total=espn['total_line'], margin=espn['market_implied_home_margin'])
    only = ui._total_only_view(snapshot, total)
    return dict(total=only['line'] if only else None, margin=None)


def _period_quotes(snapshot, period, market):
    out = []
    for quote in snapshot.get('market_snapshot') or []:
        payload = quote.get('payload') if isinstance(quote, dict) else None
        if isinstance(payload, dict) and payload.get('period') == period and payload.get('market') == market:
            out.append(payload)
    return out


def _period_market(snapshot, period):
    """(total, home margin, favourite) of the stored lines of one half or quarter; None where nothing is proven."""
    from hybrid_engine.handicap_orientation import _home_probability, offer_side
    totals = [_number(p.get('line')) for p in _period_quotes(snapshot, period, 'TOTAL')]
    totals = [t for t in totals if t is not None]
    offers = [p for p in _period_quotes(snapshot, period, 'HOME_HANDICAP') if _number(p.get('line')) is not None]
    winners = [p for p in _period_quotes(snapshot, period, 'WINNER') if _home_probability(p.get('prices') or {}) is not None]
    known = [p for p in offers if p.get('handicap_orientation_verified') is True]
    margin = -median(float(p['line']) for p in known) if known else None
    unproven = bool(offers) and not known
    if unproven and len(winners) == 1 and len({(p.get('source_provider'), p.get('source_evidence_sha256')) for p in winners + offers}) == 1:
        priced = [p for p in offers if _home_probability(p.get('prices') or {}) is not None]
        if priced and {offer_side(p['line'], p['prices'], winners[0]['prices']) for p in priced} - {None} == {'HOME'}:
            main = min(priced, key=lambda p: (abs(_home_probability(p['prices']) - .5), abs(p['line'])))
            margin, unproven = -float(main['line']), False
    favourite = None
    if len(winners) == 1:
        home = _home_probability(winners[0]['prices'])
        favourite = 'even' if abs(home - .5) < EVEN else 'home' if home > .5 else 'away'
    return median(totals) if totals else None, margin, favourite, unproven


def _compared(snapshot, score, quarters, line):
    """Model next to market for the match, the first half and each quarter."""
    def row(name, home, away, total, margin, favourite=None, unproven=False):
        known = home is not None and away is not None
        return dict(name=name, model_total=home + away if known else None, model_margin=home - away if known else None,
                    total=total, margin=margin, favourite=favourite, unproven=unproven)
    home, away = ([_number(v) for v in side] for side in quarters)
    full = len(home) == len(away) == 4 and None not in home + away
    rows = [row('Maç', score['home'], score['away'], line['total'], line['margin'],
                unproven=line['margin'] is None and bool(_period_quotes(snapshot, 'FULL', 'HOME_HANDICAP')))]
    rows.append(row('İlk yarı', *((sum(home[:2]), sum(away[:2])) if full else (None, None)), *_period_market(snapshot, '1H')))
    return rows + [row(f'{i + 1}. periyot', home[i] if full else None, away[i] if full else None, *_period_market(snapshot, f'{i + 1}Q'))
                   for i in range(4)]


def _players(snapshot):
    """Every stored roster signal once: name, team, recorded status and sources."""
    from hybrid_engine import universal_premium_ui as ui
    roster = snapshot.get('roster_evidence') if isinstance(snapshot.get('roster_evidence'), dict) else {}
    signals, _ = ui._roster_rows(roster.get('pre_signals'))
    records, _ = ui._roster_rows(roster.get('records'))
    out, seen = [], set()
    for row, signal in [(r, True) for r in signals] + [(r, False) for r in records]:
        name, status = row.get('player') or row.get('player_name'), str(row.get('status') or '').upper()
        if not name or status not in STATUSES or (str(name).casefold(), status) in seen:
            continue
        seen.add((str(name).casefold(), status))
        out.append(dict(name=str(name), status=status, team=str(row.get('team_abbreviation') or row.get('team_name') or ''),
                        source=ui._row_sources(row.get('sources')) or str(row.get('source') or ''),
                        single=signal and row.get('source_status') == 'SINGLE_SOURCE_UNCONFIRMED'))
    return sorted(out, key=lambda r: STATUSES.index(r['status']))


def card_view(snapshot, cards, timeline_info='', archived_readonly=False, strength=None, strength_values=None, current=None):
    """Everything the page shows. Numbers from the recorded prediction; statements from the text cards.

    ``current`` (hybrid_engine/current_state.py): the market and roster read now beside an earlier forecast."""
    prediction = snapshot.get('prediction') or {}
    layer = prediction.get('multilayer') or {}
    profile = layer.get('historical_profile') or {}
    covariance = layer.get('covariance_simulation') or {}
    simulation = prediction.get('simulation') or {}
    quarters = prediction.get('quarters') or {}
    qh, qa = list(quarters.get('home') or []), list(quarters.get('away') or [])
    rows = {str(r.get('period')): r for r in profile.get('matchup') or [] if isinstance(r, dict)}
    rest = layer.get('rest_adjustment') or {}
    quantiles = simulation.get('total_quantiles') or {}
    counts, sims = covariance.get('scenario_counts') or {}, covariance.get('simulations')
    scenarios = None
    if (type(sims) is int and sims > 0 and counts and all(type(v) is int and v >= 0 for v in counts.values())
            and sum(counts.values()) == sims):
        labels = {'TEMEL_KONTROL': 'Temel kontrol', 'KOPARMA': 'Koparma', 'DIRENIS_SON_TOP': 'Son top'}
        scenarios = [[label, round(100 * counts[key] / sims, 1)] for key, label in labels.items() if key in counts]
    start = snapshot.get('fixture_start_utc')
    decision = (layer.get('market_decision') or {}).get('decision') or 'LEAN — PLAY DEĞİL'
    card1, card2, card3, card4, card5 = (_lines(c) for c in cards)
    seal = [line for line in card5 if line.startswith('Snapshot SHA-256:')]
    score = dict(home=_number(prediction.get('home')), away=_number(prediction.get('away')),
                 total=_number(prediction.get('total')), margin=_number(prediction.get('margin')))
    values = strength_values or {}
    line, lines_of, roster_of, now = _market_lines(snapshot, score['total'], score['margin']), snapshot, snapshot, None
    if current:
        from hybrid_engine.current_state import line_of, moment
        now = dict(at=moment(current['at']), sealed=moment(snapshot['prediction_generated_at_utc']), market=current['market'], roster=current['roster'], then=line)
        if current['market']:
            line, lines_of = line_of(current['snapshot']), current['snapshot']
        if current['roster']:
            roster_of = current['snapshot']
    cut = card5.index('İLK TAHMİN — ARŞİV MÜHRÜ') if 'İLK TAHMİN — ARŞİV MÜHRÜ' in card5 else len(card5)
    trial = values.get('candidate')
    return dict(
        league=str(snapshot.get('league') or 'UNKNOWN'),
        home=str((snapshot.get('home') or {}).get('official_name') or 'Ev sahibi'),
        away=str((snapshot.get('away') or {}).get('official_name') or 'Deplasman'),
        tipoff=datetime.fromtimestamp(start, IST).strftime('%d.%m.%Y · %H:%M TSİ') if type(start) is int else None,
        timeline=str(timeline_info or ''),
        decision=str(decision), archived=bool(archived_readonly),
        start=start if type(start) is int else None,
        score=score, line=line, compared=_compared(lines_of, score, (qh, qa), line), now=now,
        strength=dict(margin=_number(values.get('margin')), absence=_number(values.get('absence')),
                      lines=[l.strip() for l in html.unescape(_TAG.sub('', strength)).split('\n') if l.strip()]) if strength else None,
        candidate=dict({k: trial[k] for k in ('side', 'level', 'roster', 'market')}, sure=_number(100 * trial['sure']), low=_number(trial['low']),
                       high=_number(trial['high']), past=PAST[trial['level']]) if trial else None,
        players=_players(roster_of), roster_ignored=any(l.startswith('Skor etkisi: 0.0') for l in card5),
        periods=[dict(name=p, home=_number(qh[i]) if len(qh) > i else None, away=_number(qa[i]) if len(qa) > i else None,
                      sg=_number((rows.get(p) or {}).get('signal_to_noise')),
                      var=_number((rows.get(p) or {}).get('margin_variance'))) for i, p in enumerate(('1Q', '2Q', '3Q', '4Q'))],
        clearest=profile.get('clearest_period') if profile.get('clearest_period') in ('1Q', '2Q', '3Q', '4Q') else None,
        riskiest=profile.get('riskiest_period') if profile.get('riskiest_period') in ('1Q', '2Q', '3Q', '4Q') else None,
        rest=[(rest.get(s) or {}).get('rest_days') if type((rest.get(s) or {}).get('rest_days')) is int else None
              for s in ('home', 'away')],
        quantiles={k: _number(quantiles.get(k)) for k in ('p05', 'p25', 'p50', 'p75', 'p95')},
        simulations=sims if type(sims) is int else None,
        pace=_number(covariance.get('cross_team_pace_correlation')),
        scenarios=scenarios,
        # card 1 without what the page shows as numbers (league, teams, gate, score, periods): the market,
        # scope and roster-warning statements stay word for word
        summary=[l for l in card1[2:] if not l.startswith(('Karar kapısı:', 'Beklenen skor:', 'Toplam:', 'En net',
                                                            'Çok katmanlı periyot:'))],
        market=card4, roster=card5[:cut],
        labels=[l for l in card2 + card3 if 'NOT_CALIBRATED' in l],
        seal=seal[0].split(':', 1)[1].strip() if seal else None)


# --- access ------------------------------------------------------------------------------------
def verify_init_data(init_data, bot_token, now=None):
    """The Telegram user id when the signed init data is genuine and fresh, else None (never raises)."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > 4096 or not bot_token:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    if len(data) != len(pairs) or 'hash' not in data:
        return None
    given = data.pop('hash')
    check = '\n'.join(f'{k}={data[k]}' for k in sorted(data))
    secret = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), given):
        return None
    now = int(time.time()) if now is None else now
    try:
        auth = int(data.get('auth_date', ''))
        user = json.loads(data.get('user', ''))
    except ValueError:
        return None
    if not (now - INIT_DATA_MAX_AGE <= auth <= now + 60) or not isinstance(user, dict) or type(user.get('id')) is not int:
        return None
    return user['id']


def lookup(cache, token, init_data, bot_token, policy, now=None):
    """(status, body): 200 with the card, 403 for any access failure, 404 for an unknown report."""
    if not ENABLED:
        return 404, dict(error='KAPALI')
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        return 404, dict(error='OTURUM_YOK')
    user = verify_init_data(init_data, bot_token, now)
    if user is None or policy.users is None or policy.chats is None or user not in policy.users or user not in policy.chats:
        return 403, dict(error='ERISIM_REDDEDILDI')
    entry = (cache or {}).get(token)
    if not entry or not entry.get('card_view'):
        return 404, dict(error='OTURUM_YOK')
    if entry.get('chat_id') != user:                        # the report belongs to this private chat only
        return 403, dict(error='ERISIM_REDDEDILDI')
    return 200, entry['card_view']


# --- HTTP --------------------------------------------------------------------------------------
def register(web_app, application, bot_token, policy_factory=None):
    """Add the page and its data route to the existing aiohttp server (same process as the bot)."""
    from aiohttp import web
    from hybrid_engine.access_guard import AccessPolicy
    policy_factory = policy_factory or AccessPolicy.from_env
    headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}

    async def page(_request):
        if not ENABLED:
            return web.json_response(dict(error='KAPALI'), status=404, headers=headers)
        nonce = secrets.token_urlsafe(16)
        csp = (f"default-src 'none'; script-src 'nonce-{nonce}' https://telegram.org; style-src 'nonce-{nonce}'; "
               "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'")
        return web.Response(text=PAGE.replace('__NONCE__', nonce), content_type='text/html', charset='utf-8',
                            headers=dict(headers, **{'Content-Security-Policy': csp}))

    async def data(request):
        status, body = lookup(application.bot_data.get('premium_reports', {}), request.query.get('t'),
                              request.headers.get(INIT_DATA_HEADER), bot_token, policy_factory())
        return web.json_response(body, status=status, headers=headers, dumps=lambda v: json.dumps(v, ensure_ascii=False))

    web_app.router.add_get(PAGE_PATH, page)
    web_app.router.add_get(DATA_PATH, data)


PAGE = r"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Zeynal · Özet kart</title>
<script nonce="__NONCE__" src="https://telegram.org/js/telegram-web-app.js"></script>
<style nonce="__NONCE__">
:root{color-scheme:dark;--bg:#070b14;--card:#0f1726;--inner:#0b1220;--line:#1f2a3d;--text:#e8edf5;--muted:#93a1b5;
--green:#5eead4;--gold:#f5c451;--red:#ff7b8a;--s1:#338ced;--s2:#e76624;--s3:#00a888}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
main{max-width:560px;margin:0 auto;padding:12px 12px calc(28px + env(safe-area-inset-bottom))}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:14px;margin:0 0 12px}
.top{display:flex;align-items:center;justify-content:space-between;gap:8px;color:var(--muted);font-size:13px}
.top b{color:var(--text)}.pill{border:1px solid var(--gold);color:var(--gold);border-radius:999px;padding:3px 10px;
font-size:12px;font-weight:700;white-space:nowrap}
.side{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0}
.side+.side{border-top:1px solid var(--line)}.side small{display:block;color:var(--muted);font-size:12px}
.side b{font-size:18px;overflow-wrap:anywhere}.side .pts{font-size:34px;line-height:1.1;font-weight:800;font-variant-numeric:tabular-nums;
white-space:nowrap}.side.lead .pts{color:var(--green)}.hero{margin:8px 0 10px}
h2{font-size:16px;margin:0 0 4px}.sub{color:var(--muted);font-size:13px;margin:0 0 12px}
.grid{display:grid;gap:8px}.g2{grid-template-columns:1fr 1fr}
.tile{background:var(--inner);border:1px solid var(--line);border-radius:12px;padding:10px 12px;min-width:0}
.tile small,.tile em{display:block;color:var(--muted);font-size:12px;font-style:normal;overflow-wrap:anywhere}
.tile b{display:block;font-size:20px;margin:1px 0;font-variant-numeric:tabular-nums}
.tabs{position:sticky;top:0;z-index:2;display:flex;gap:4px;background:var(--bg);padding:8px 0;margin:0 0 4px}
.tabs button{flex:1 1 auto;min-height:44px;padding:0 4px;border:1px solid transparent;border-radius:12px;background:none;color:var(--muted);
font:600 14px/1 inherit;font-family:inherit}.tabs button[aria-selected=true]{background:var(--card);border-color:var(--line);color:var(--text)}
button:focus-visible,summary:focus-visible{outline:2px solid var(--green);outline-offset:2px}
.warn{border-color:#7a5c17;background:#1d1808}.warn b{color:var(--gold)}.warn p{margin:4px 0 0;font-size:13.5px}
.link{margin-top:10px;min-height:44px;width:100%;border:1px solid #7a5c17;border-radius:12px;background:none;color:var(--gold);font:600 14px/1 inherit;font-family:inherit}
.row{display:grid;grid-template-columns:100px 1fr 46px;gap:8px;align-items:center;min-height:34px;font-size:13.5px}
.row>span:last-child{text-align:right;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
.track{position:relative;height:34px}.track i{position:absolute;display:block}
.zero{left:50%;top:0;bottom:0;width:1px;background:#3a4860}.stem{top:16px;height:2px}
.dot{top:11px;width:12px;height:12px;border-radius:50%;margin-left:-6px;box-shadow:0 0 0 2px var(--card)}
.a{background:var(--s1)}.b{background:var(--s2)}.c{background:var(--s3)}
.ends{display:grid;grid-template-columns:100px 1fr 46px;gap:8px;color:var(--muted);font-size:12px}
.ends div{display:flex;justify-content:space-between;gap:8px;white-space:nowrap}
.band{position:relative;height:86px;margin:0 14px}.band i,.band span{position:absolute;display:block}
.band .wide{top:38px;height:12px;border-radius:6px;background:#1b3a5f}.band .mid{top:38px;height:12px;background:var(--s1)}
.band .p50{top:34px;width:2px;height:20px;background:var(--text);margin-left:-1px}
.band .mk{top:20px;height:36px;border-left:2px dashed var(--muted)}
.band span{font-size:12px;color:var(--muted);transform:translateX(-50%);white-space:nowrap}.band .lo{top:56px}.band .hi{top:0;color:var(--text)}
.bar{display:flex;gap:2px;height:28px}.bar i{display:grid;place-items:center start;padding-left:8px;border-radius:4px;font-size:12.5px;font-weight:700;font-style:normal;color:#0b0f18;min-width:0}
.key{list-style:none;margin:10px 0 0;padding:0;font-size:13.5px}.key li{display:flex;align-items:center;gap:8px;padding:3px 0}
.key i{width:10px;height:10px;border-radius:3px;flex:none}.key b{margin-left:auto;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}
th{color:var(--muted);font-weight:500;font-size:12px;text-align:right;padding:0 0 6px;vertical-align:bottom}td{padding:9px 0;border-top:1px solid var(--line);text-align:right}
th:first-child,td:first-child{text-align:left}tr.sum td{font-weight:700}td:last-child{font-weight:700}th+th,td+td{padding-left:10px}
.tag{display:inline-block;margin-left:6px;padding:1px 7px;border-radius:999px;font-size:11.5px;font-weight:600;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.tag.ok{border-color:#2f8f6f;color:var(--green)}.tag.bad{border-color:#9c3b4a;color:var(--red)}.tag.maybe{border-color:#7a5c17;color:var(--gold)}
.pl{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 0;border-top:1px solid var(--line)}
.pl:first-of-type{border-top:0}.pl small{display:block;color:var(--muted);font-size:12.5px}.pl .tag{margin:0;font-size:12.5px;padding:3px 10px}
.list{margin:0;padding:0;list-style:none}.list li{padding:8px 0;border-top:1px solid var(--line);font-size:13.5px;overflow-wrap:anywhere}
.list li:first-child{border-top:0}.note{color:var(--muted);font-size:12.5px;margin:12px 0 0}.gold{color:var(--gold);font-weight:700}
details{margin-top:12px;border-top:1px solid var(--line)}summary{min-height:44px;display:flex;align-items:center;justify-content:space-between;color:var(--muted);
font-size:13.5px;font-weight:600;cursor:pointer;list-style:none}summary::-webkit-details-marker{display:none}summary::after{content:"+";font-size:20px;font-weight:400}
.sure{display:flex;align-items:center;gap:12px;margin:6px 0 10px}.sure div{flex:1;min-width:0}.sure .right{flex:none;display:grid;justify-items:end;gap:2px}.sure div b{display:block;font-size:17px;overflow-wrap:anywhere}.sure small{color:var(--muted);font-size:12.5px}.sure .pts{font-size:30px;font-weight:800;font-variant-numeric:tabular-nums}.sure .tag{margin:0;font-size:12.5px;padding:3px 10px}
.calm{border-color:var(--line);color:var(--text)}.cmp td,.cmp th{padding-left:6px}.cmp td:first-child,.cmp th:first-child{padding-left:0;white-space:nowrap}.cmp td:nth-child(4){color:var(--muted)}.dim td{color:var(--muted);font-weight:400}.tag.side{margin:0;color:var(--text);padding:2px 8px;font-weight:700}main .fold{padding-top:2px;padding-bottom:2px}.fold details{margin:0;border:0}details[open] summary::after{content:"−"}
.seal{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--muted);word-break:break-all}
.msg{padding:28px 14px;text-align:center;color:var(--muted)}[hidden]{display:none!important}
</style></head>
<body><main id="root"><div class="msg">Kart yükleniyor…</div></main>
<script nonce="__NONCE__">
(function(){
const root=document.getElementById('root');
const NONE='Veri yok';
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined&&text!==null)e.textContent=String(text);return e}
function add(e,...kids){kids.forEach(k=>{if(k)e.append(k)});return e}
function ok(v){return typeof v==='number'&&isFinite(v)}
function num(v,d){if(!ok(v))return NONE;const t=v.toFixed(d===undefined?1:d);return (Number(t)===0?t.replace('-',''):t).replace('-','−').replace('.',',')}
function signed(v,d){const t=num(v,d);return ok(v)&&v>0&&Number(v.toFixed(d===undefined?1:d))!==0?'+'+t:t}
function msg(t){root.replaceChildren(el('div','msg',t))}
function tile(label,value,note){return add(el('div','tile'),el('small','',label),el('b','',value),note?el('em','',note):null)}
function list(lines){const u=el('ul','list');(lines||[]).forEach(l=>u.append(el('li','',l)));return u}
function card(title,sub){const c=el('section','card');if(title)c.append(el('h2','',title));if(sub)c.append(el('p','sub',sub));return c}
function more(title,...kids){return add(el('details'),el('summary','',title),...kids)}
function at(e,left,width){e.style.left=left+'%';if(width!==undefined)e.style.width=width+'%';return e}

// Home margin of every source on one line: right of the middle the home side is ahead, left the away side.
function marginChart(v){
  const s=v.strength||{},rows=[['Resmî tahmin',v.score.margin,'a']];
  if(ok(s.margin))rows.push(['Güç (gölge)',s.margin,'a']);
  if(ok(s.margin)&&ok(s.absence))rows.push(['Güç, eksiklerle',s.margin+s.absence,'a']);
  if(ok(v.line.margin))rows.push(['Piyasa',v.line.margin,'b']);
  const shown=rows.filter(r=>ok(r[1]));if(!shown.length)return null;
  const reach=Math.max(5,...shown.map(r=>Math.abs(r[1])))*1.1;
  const c=card('Kim, kaç sayı önde?','Artı sayı ev sahibi önde, eksi sayı deplasman önde demektir.');
  shown.forEach(([name,value,cls])=>{const x=50+50*value/reach,t=el('div','track');t.setAttribute('aria-hidden','true');
    t.append(el('i','zero'),at(el('i','stem '+cls),Math.min(50,x),Math.abs(x-50)),at(el('i','dot '+cls),x));
    c.append(add(el('div','row'),el('span','',name),t,el('span','',signed(value))))});
  const e=el('div','ends');e.append(el('span'),add(el('div'),el('span','','← Dep.'),el('span','','Ev →')),el('span'));c.append(e);
  if(ok(s.margin))c.append(el('p','note','Güç modeli yalnızca denemedir; resmî tahmini değiştirmez.'));
  return c}

// The simulated total: 90% band, 50% band, the middle; the market total as a dashed line.
function totalChart(v){
  const q=v.quantiles,c=card('Toplam sayı nerede biter?','Koyu bant simülasyonların %90’ı, açık bant ortadaki %50’si.');
  if(!['p05','p25','p50','p75','p95'].every(k=>ok(q[k]))||q.p95<=q.p05){c.append(el('p','note','Dağılım: '+NONE));return c}
  const m=v.line.total,lo=Math.min(q.p05,ok(m)?m:q.p05),hi=Math.max(q.p95,ok(m)?m:q.p95),x=t=>100*(t-lo)/(hi-lo);
  const b=el('div','band');b.append(at(el('i','wide'),x(q.p05),x(q.p95)-x(q.p05)),at(el('i','mid'),x(q.p25),x(q.p75)-x(q.p25)),at(el('i','p50'),x(q.p50)));
  const wide=x(q.p75)-x(q.p25)>=22;
  ['p05','p25','p50','p75','p95'].filter(k=>wide||k==='p05'||k==='p50'||k==='p95').forEach(k=>b.append(at(el('span','lo',num(q[k],0)),x(q[k]))));
  if(ok(m)){b.append(at(el('i','mk'),x(m)));const l=at(el('span','hi','Piyasa '+num(m)),Math.min(82,Math.max(18,x(m))));b.append(l)}
  c.append(b,el('p','note',(ok(v.simulations)?v.simulations.toLocaleString('tr-TR')+' simülasyon. ':'')+'Kalibre değildir: gerçek olasılık sayılmaz.'));
  return c}

// The candidate (shadow): who wins, how sure, and how often this label was right in the past.
function candidateCard(v){
  const t=v.candidate;if(!t)return null;
  const c=card('Kim kazanır, ne kadar güvenli?','Aday model (gölge): sınavda, resmî tahmin değildir.'),name=t.side==='home'?v.home:v.away;
  c.append(add(el('div','sure'),add(el('div'),el('b','',name),el('small','','kazanma ihtimali')),
    add(el('div','right'),el('span','pts','%'+num(t.sure,0)),el('span','tag '+({'YÜKSEK':'ok','ORTA':'maybe','DÜŞÜK':''})[t.level],t.level+' güven'))));
  const s=['Geçmiş sınavda '+t.level+' güven verdiği '+t.past[0]+' maçın %'+t.past[1]+' kadarını bildi.',
    'Fark yarı ihtimalle '+(t.side==='home'?signed(t.low,0)+' ile '+signed(t.high,0):signed(-t.high,0)+' ile '+signed(-t.low,0))+' arasında; artı sayı '+name+' önde demektir.'];
  const lead=ok(v.score.margin)&&Number(v.score.margin.toFixed(1))!==0?(v.score.margin>0?'home':'away'):null;
  if(lead&&lead!==t.side)s.push('⚠️ Resmî tahmin diğer takımı önde görüyor.');
  if(t.market==='against')s.push('⚠️ Piyasa diğer takımı önde görüyor; güven bu yüzden DÜŞÜK.');
  if(t.market==='none')s.push('Piyasa çizgisi yok; güven en çok ORTA yazılır.');
  if(!t.roster)s.push('⚠️ Eksik oyuncu bilgisi yok; hesap tam kadro varsayar.');
  c.append(list(s),el('p','note','Güven kazanan içindir; handikap ya da toplam için değildir.'));return c}

const STATUS={'OUT':['Oynamıyor','bad'],'DOUBTFUL':['Oynaması zor','maybe'],'QUESTIONABLE':['Şüpheli','maybe'],'GTD':['Maç saatinde belli olur','maybe'],
  'DAY-TO-DAY':['Günlük takipte','maybe'],'PROBABLE':['Oynaması bekleniyor','ok']};

// An earlier forecast shown again: what was read now, and what the market said when it was sealed.
function nowCard(v){
  const n=v.now;if(!n)return null;const c=card('Güncel durum · '+n.at,'Skor tahmini '+n.sealed+' TSİ’de mühürlendi, değişmedi.'),g=el('div','grid g2');
  const was=(x,f)=>'tahmin anında '+(ok(x)?f(x):'yoktu');
  if(n.market){g.append(tile('Piyasa toplamı, şimdi',ok(v.line.total)?num(v.line.total):'yok',was(n.then.total,num)),
    tile('Piyasa ev farkı, şimdi',ok(v.line.margin)?signed(v.line.margin):'yok',was(n.then.margin,signed)));c.append(g)}
  else c.append(el('p','note','Piyasa şu anda okunamadı ya da henüz açılmadı.'));
  c.append(el('p','note',n.roster?'Kadro listesi de şu anki listedir.':'Kadro listesi tahmin anına aittir.'));return c}

function summaryTab(v,open){
  const out=[],p=v.players,gone=p.filter(x=>x.status==='OUT').length,unsure=p.filter(x=>x.status!=='OUT'&&x.status!=='PROBABLE').length;
  const alarm=v.summary.filter(l=>l.startsWith('KADRO'));
  if(gone||unsure||alarm.length){const c=el('section','card warn');
    const said=[gone?gone+' oyuncu oynamıyor':'',unsure?unsure+' oyuncunun durumu belirsiz':''].filter(Boolean).join(', ');
    c.append(el('b','','⚠️ '+(said||'Kadro uyarısı')));if(v.roster_ignored)c.append(el('p','','Resmî tahmin eksik oyuncuları hesaba katmaz.'));
    if(!said)alarm.forEach(l=>c.append(el('p','',l)));
    const b=el('button','link','Kadroyu gör');b.type='button';b.onclick=()=>open(3);c.append(b);out.push(c)}
  const fresh=nowCard(v);if(fresh)out.push(fresh);const trial=candidateCard(v);if(trial)out.push(trial);
  out.push(marginChart(v),totalChart(v));
  const c=el('section','card fold');c.append(more('Sohbetteki özet satırları',list(v.summary)));out.push(c);
  return out}

function periodTab(v,open){
  const q=v.periods,c=card('Periyot periyot'),t=el('table'),sum=(...i)=>['home','away'].map(s=>i.every(k=>ok(q[k][s]))?i.reduce((a,k)=>a+q[k][s],0):null);
  const cells=(name,h,a,cls,tag)=>{const r=el('tr',cls),f=el('td','',name);if(tag)f.append(tag);
    return add(r,f,el('td','',num(h)),el('td','',num(a)),el('td','',ok(h)&&ok(a)?signed(h-a):NONE))};
  t.append(add(el('tr'),el('th'),el('th','','Ev'),el('th','','Deplasman'),el('th','','Fark')));
  q.forEach((p,i)=>t.append(cells((i+1)+'. periyot',p.home,p.away,'',p.name===v.clearest?el('span','tag ok','en net'):p.name===v.riskiest?el('span','tag bad','en riskli'):null)));
  t.append(cells('İlk yarı',...sum(0,1),'sum'),cells('İkinci yarı',...sum(2,3),'sum'));c.append(t);
  const g=el('table');g.append(add(el('tr'),el('th'),el('th','','Sinyal/gürültü'),el('th','','Fark varyansı')));
  q.forEach((p,i)=>g.append(add(el('tr'),el('td','',(i+1)+'. periyot'),el('td','',num(p.sg,3)),el('td','',num(p.var,1)))));
  const k=el('button','link calm','Piyasayla karşılaştır');k.type='button';k.onclick=()=>open(2);c.append(k);
  c.append(more('Periyot güveni',g,el('p','note','Sinyal/gürültü yüksekse periyot daha net, varyans yüksekse daha risklidir. Risk tanısıdır, olasılık değildir.')));
  const r=card('Dinlenme');r.append(add(el('div','grid g2'),...[v.home,v.away].map((n,i)=>tile(n,v.rest[i]==null?NONE:v.rest[i]+' gün'))));
  const out=[c,r],s=card('Maç nasıl geçer?','Simülasyonların maç senaryolarına dağılımı.');
  if(v.scenarios){const b=el('div','bar'),k=el('ul','key');b.setAttribute('aria-hidden','true');v.scenarios.forEach(([n,pct],i)=>{const cls='abc'[i];
      if(pct>0){const e=el('i',cls,pct>=14?'%'+num(pct,0):'');e.style.flex=pct+' 1 0';b.append(e)}
      k.append(add(el('li'),el('i',cls),el('span','',n),el('b','','%'+num(pct))))});s.append(b,k,el('p','note','Model simülasyonu · normal süre · kalibre değil'))}
  else s.append(el('p','note','Senaryo payları: '+NONE));
  if(ok(v.pace))s.append(el('p','note','Tempo korelasyonu '+signed(v.pace,3)));
  s.append(more('Model uyarıları',list(v.labels)));out.push(s);return out}

function marketTab(v){
  const R=v.compared,out=[],any=k=>R.some(r=>ok(r[k]));
  const table=(mine,theirs,f,side)=>{const t=el('table','cmp');t.append(add(el('tr'),...['','Model','Piyasa','Fark','Taraf'].map(h=>el('th','',h))));
    R.forEach(r=>{const a=r[mine],b=r[theirs],both=ok(a)&&ok(b),d=both?Number((a-b).toFixed(1)):0;
      t.append(add(el('tr',both?'':'dim'),el('td','',r.name),el('td','',f(a)),el('td','',ok(b)?f(b):'—'),el('td','',both?signed(a-b):'—'),
        add(el('td'),both?el('span','tag side',d===0?'Eşit':d>0?side[0]:side[1]):el('span','','—'))))});return t};
  const o=card('Toplam sayı: alt mı, üst mü?','Üst: model piyasanın bareminden fazla sayı bekliyor. Alt: daha az bekliyor.');
  o.append(table('model_total','total',num,['▲ ÜST','▼ ALT']));out.push(o);
  const h=card('Handikap: ev mi, deplasman mı?','Artı sayı ev sahibi önde demektir. Piyasada +4,5, ev sahibinin −4,5 handikabıdır.');
  h.append(table('model_margin','margin',signed,['EV','DEP']));
  h.append(el('p','note','EV: model, ev sahibini piyasadan daha güçlü görüyor. DEP: deplasmanı daha güçlü görüyor.'));
  const lead=m=>!ok(m)||Number(m.toFixed(1))===0?'başa baş':m>0?v.home:v.away;
  R.filter(r=>r.favourite&&!ok(r.margin)).forEach(r=>h.append(el('p','note',r.name+' kim önde bitirir? Piyasa: '
    +({home:v.home,away:v.away,even:'başa baş'})[r.favourite]+' · Model: '+lead(r.model_margin))));
  const open=R.filter(r=>r.unproven).map(r=>r.name);if(open.length)h.append(el('p','note',open.join(', ')+': handikabın hangi takıma ait olduğu kanıtlanamadı, taraf yazılmadı.'));
  out.push(h);
  const c=card('Bilmen gerekenler');const notes=[(v.now&&v.now.market?'Piyasa sayıları şu anki baremlerdir ('+v.now.at+'); skor tahmini daha önce mühürlendi.':'Piyasa sayıları tahmin anındaki baremlerdir.')+' “—” o bölüm için barem gelmediğini gösterir; tahmini sayı yazılmaz.'];
  if(ok(v.line.total)||ok(v.line.margin))notes.push('Model yalnızca normal süreyi hesaplar; piyasanın maç baremi uzatmayı da kapsayabilir.');
  if((any('total')||any('margin'))&&v.summary.some(l=>l.startsWith('KADRO')))notes.push('⚠️ Kadro uyarısı var: resmî tahmin eksikleri görmediği için taraf yanıltıcı olabilir.');
  notes.push('Taraf yalnızca modelin piyasanın hangi yanında durduğunu söyler; oynama önerisi değildir.');
  c.append(list(notes),more('Piyasa satırlarının tamamı',list(v.market)));v.market.filter(l=>l.startsWith('LEAN')).forEach(l=>c.append(el('p','note',l)));out.push(c);
  if(v.strength){const s=card('Güç modeli (gölge)','Deneme modelidir; resmî tahmine girmez.');s.append(list(v.strength.lines.length>1?v.strength.lines.slice(1):v.strength.lines));out.push(s)}
  return out}

function rosterTab(v){
  const c=card('Kadro durumu',v.roster_ignored?'Resmî tahmin bu listeyi hesaba katmaz.':null);
  v.players.forEach(p=>{const [label,cls]=STATUS[p.status]||[p.status,''];
    c.append(add(el('div','pl'),add(el('div'),el('b','',p.name),el('small','',[p.team,p.source&&'kaynak '+p.source,p.single&&'tek kaynak, doğrulanmadı'].filter(Boolean).join(' · '))),el('span','tag '+cls,label)))});
  if(!v.players.length)c.append(el('p','note','Kayıtlı oyuncu bildirimi yok. Bu, kadronun tam olduğu anlamına gelmez.'));
  if(v.strength&&ok(v.strength.absence)){const g=el('div','grid');g.append(tile('Oynamayanların ev farkına etkisi (gölge)',signed(v.strength.absence)+' sayı','Güç modelinin hesabıdır; resmî tahmine eklenmez.'));c.append(g)}
  c.append(more('Kadro satırlarının tamamı',list(v.roster)));return [c]}

function recordTab(v){
  const c=card('İlk tahminin mührü','Tahmin sonradan değişirse bu kod tutmaz.');c.append(el('div','seal',v.seal||NONE));
  const lines=String(v.timeline||'').split('\n').map(s=>s.trim()).filter(Boolean);
  if(lines.length)c.append(more('Kayıt zamanları ve makbuzlar',list(lines)));
  const d=card('Bu kart nasıl okunmalı?');d.append(list(['Karar: '+v.decision,'Kalibrasyon: NOT_CALIBRATED · yüzdeler gerçek olasılık sayılmaz.','Resmî tahmin normal süreyi kapsar; uzatma dahil değildir.']));
  return [c,d]}

function left(start){
  if(!ok(start))return '';const m=Math.floor((start*1000-Date.now())/60000);
  if(m<0)return 'Maç saati geçti';const d=Math.floor(m/1440),h=Math.floor(m%1440/60);
  return (d?d+' gün '+h+' sa':h?h+' sa '+m%60+' dk':m+' dk')+' kaldı'}

function render(v){
  const S=v.score,hero=el('section','card'),when=el('span','',left(v.start));setInterval(()=>{when.textContent=left(v.start)},20000);
  hero.append(add(el('div','top'),el('b','',v.league),el('span','pill',v.decision)));
  const box=el('div','hero');[['Ev sahibi',v.home,S.home,S.margin>0],['Deplasman',v.away,S.away,S.margin<0]].forEach(([role,name,pts,lead])=>
    box.append(add(el('div','side'+(lead?' lead':'')),add(el('div'),el('small','',role),el('b','',name)),el('span','pts',num(pts)))));
  hero.append(box);const g=el('div','grid g2'),even=ok(S.margin)&&Number(Math.abs(S.margin).toFixed(1))===0;
  g.append(tile('Beklenen fark',ok(S.margin)?num(Math.abs(S.margin))+' sayı':NONE,even?'başa baş':ok(S.margin)?(S.margin>0?v.home:v.away)+' önde':null),
    tile('Beklenen toplam',num(S.total),'normal süre'));hero.append(g);
  if(v.archived)hero.append(el('p','gold','YENİ TAHMİN ÜRETİLMEDİ · ARŞİV OKUMASI'));
  hero.append(add(el('p','top note'),el('span','',v.tipoff||''),when));
  const bar=el('div','tabs');bar.setAttribute('role','tablist');const panes=[],keys=[];
  const open=i=>{keys.forEach((k,j)=>{k.setAttribute('aria-selected',String(i===j));k.tabIndex=i===j?0:-1;panes[j].hidden=i!==j});
    if(bar.getBoundingClientRect().top<=0)window.scrollTo(0,bar.offsetTop)};
  [['Özet',summaryTab],['Periyot',periodTab],['Piyasa',marketTab],['Kadro',rosterTab],['Kayıt',recordTab]].forEach(([name,make],i)=>{
    const k=el('button','',name),p=el('div');k.type='button';k.id='t'+i;p.id='p'+i;k.setAttribute('role','tab');k.setAttribute('aria-controls',p.id);
    p.setAttribute('role','tabpanel');p.setAttribute('aria-labelledby',k.id);k.onclick=()=>open(i);
    k.onkeydown=e=>{const d={ArrowRight:1,ArrowLeft:4}[e.key];if(d){const n=(i+d)%5;open(n);keys[n].focus()}};
    add(p,...make(v,open));bar.append(k);keys.push(k);panes.push(p)});
  root.replaceChildren(hero,bar,...panes);open(0)}

const tg=window.Telegram&&window.Telegram.WebApp;
const token=new URLSearchParams(location.search).get('t')||'';
if(!tg||!tg.initData){msg('Bu kart yalnızca Telegram içinden açılır.');return}
tg.ready();tg.expand();
try{tg.setHeaderColor('#070b14');tg.setBackgroundColor('#070b14')}catch(e){}
fetch('/kart/veri?t='+encodeURIComponent(token),{headers:{'X-Telegram-Init-Data':tg.initData},cache:'no-store'})
 .then(r=>r.json().then(b=>[r.status,b])).then(([s,b])=>{
   if(s===200)render(b);
   else if(s===404)msg('Bu raporun oturumu sona erdi. /analyze ile tekrar açın.');
   else msg('Erişim reddedildi.');
 }).catch(()=>msg('Kart yüklenemedi.'));
})();
</script></body></html>
"""
