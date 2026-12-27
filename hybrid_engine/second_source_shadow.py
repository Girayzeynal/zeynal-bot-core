"""Shadow comparison of the model's ESPN history with balldontlie (NBA, stage 1: memory only).

For a new NBA forecast it compares the quarter scores of the games the model used (the
sealed snapshot's history.provider_game_ids) with balldontlie, and returns one diagnostic
line. It never feeds the forecast, the simulation, the sealed record, MODEL_DIGEST or pins;
nothing is written to disk. Results and counters live in this process only and are lost on
a restart or deploy. Agreement means two pipelines agree, not independent verification.

ESPN side: no new request. The /analyze transport hands every received ESPN document to
capture(); completed game summaries and the team directory are copied (read only) into an
in-memory store. balldontlie side: one GET per forecast, a hard 3 s limit and no retry.

Labels, highest priority first: TWO_PIPELINES_CONFLICT (a verified game's scores differ),
FIXTURE_NOT_VERIFIED (a game or team could not be matched, or the two game sets differ),
SECOND_SOURCE_UNAVAILABLE (the request failed), TWO_PIPELINES_AGREE (every expected game
matched and every non-overtime game agrees). Overtime games are compared but never count
towards agreement. No source is ever chosen automatically.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timedelta, timezone
import json
import os
import re
import threading
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from core.league_identity import normalize_name
from core.team_identity import nba_official_code

LABELS = ('TWO_PIPELINES_CONFLICT', 'FIXTURE_NOT_VERIFIED', 'SECOND_SOURCE_UNAVAILABLE', 'TWO_PIPELINES_AGREE')
API_URL = 'https://api.balldontlie.io/v1/games'
KEY_ENV = 'BALLDONTLIE_API_KEY'
REQUEST_LIMIT_SECONDS = 3.0
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_GAMES = 4000
GAME_TTL_SECONDS = 36 * 3600
ET = ZoneInfo('America/New_York')

# balldontlie team id and full name per official code, taken from a real balldontlie
# response (tests/fixtures/balldontlie_games_20261220_23_26.json: all 30 teams on 2026-12-23).
BDL_TEAMS = {
    'ATL': (1, 'Atlanta Hawks'), 'BKN': (3, 'Brooklyn Nets'), 'BOS': (2, 'Boston Celtics'),
    'CHA': (4, 'Charlotte Hornets'), 'CHI': (5, 'Chicago Bulls'), 'CLE': (6, 'Cleveland Cavaliers'),
    'DAL': (7, 'Dallas Mavericks'), 'DEN': (8, 'Denver Nuggets'), 'DET': (9, 'Detroit Pistons'),
    'GSW': (10, 'Golden State Warriors'), 'HOU': (11, 'Houston Rockets'), 'IND': (12, 'Indiana Pacers'),
    'LAC': (13, 'LA Clippers'), 'LAL': (14, 'Los Angeles Lakers'), 'MEM': (15, 'Memphis Grizzlies'),
    'MIA': (16, 'Miami Heat'), 'MIL': (17, 'Milwaukee Bucks'), 'MIN': (18, 'Minnesota Timberwolves'),
    'NOP': (19, 'New Orleans Pelicans'), 'NYK': (20, 'New York Knicks'), 'OKC': (21, 'Oklahoma City Thunder'),
    'ORL': (22, 'Orlando Magic'), 'PHI': (23, 'Philadelphia 76ers'), 'PHX': (24, 'Phoenix Suns'),
    'POR': (25, 'Portland Trail Blazers'), 'SAC': (26, 'Sacramento Kings'), 'SAS': (27, 'San Antonio Spurs'),
    'TOR': (28, 'Toronto Raptors'), 'UTA': (29, 'Utah Jazz'), 'WAS': (30, 'Washington Wizards'),
}

_SUMMARY = re.compile(r'https://site\.api\.espn\.com/apis/site/v2/sports/basketball/nba/summary\?event=[0-9]{1,15}\Z')
_DIRECTORY = re.compile(r'https://site\.api\.espn\.com/apis/site/v2/sports/basketball/nba/teams\?')
_lock = threading.Lock()
_games = {}          # ESPN event id -> completed game record (immutable once final)
_teams = {}          # ESPN team id -> (displayName, abbreviation)
_counts = Counter()  # label -> forecasts compared in this process


# ------------------------------------------------------------------ ESPN capture (read only)
def _int_score(value):
    if type(value) is int and 0 <= value <= 300:
        return value
    if type(value) is float and value == int(value) and 0 <= value <= 300:
        return int(value)
    if type(value) is str and value.isascii() and value.isdigit() and len(value) <= 3:
        return int(value)
    return None


def _period(part):
    """The same rule as verified_history: a numeric value, else digit-only displayValue."""
    if not isinstance(part, dict):
        return None
    value = _int_score(part.get('value'))
    return value if value is not None else _int_score(part.get('displayValue'))


def _utc_seconds(text):
    if type(text) is not str:
        return None
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    return int(moment.timestamp()) if moment.tzinfo is not None else None


def _summary_record(document):
    header = document['header']
    competition = header['competitions'][0]
    if competition['status']['type'].get('completed') is not True:
        return None
    event_id = header['id']
    start = _utc_seconds(competition.get('date'))
    if type(event_id) is not str or not event_id.isdigit() or start is None:
        return None
    sides = {}
    for team in competition['competitors']:
        side, team_id = team.get('homeAway'), (team.get('team') or {}).get('id')
        periods = [_period(p) for p in team.get('linescores') or []]
        score = _int_score(team.get('score'))
        if side not in ('home', 'away') or side in sides or type(team_id) is not str or score is None:
            return None
        if len(periods) < 4 or any(p is None for p in periods):
            return None
        sides[side] = dict(team_id=team_id, score=score, periods=periods)
    if set(sides) != {'home', 'away'}:
        return None
    return dict(event_id=event_id, start_utc=start, home=sides['home'], away=sides['away'])


def capture(provider, url, receipt):
    """Copy what the comparison needs from a received ESPN document; never raises, never mutates."""
    try:
        if provider != 'ESPN' or not isinstance(receipt, dict) or receipt.get('status') != 'DOCUMENT_RECEIVED':
            return
        document = receipt.get('document')
        if type(url) is not str or not isinstance(document, dict):
            return
        now = int(time.time())
        if _SUMMARY.match(url):
            record = _summary_record(document)
            if record is None:
                return
            with _lock:
                record['captured_at'] = now
                _games[record['event_id']] = record
                if len(_games) > MAX_GAMES:
                    for key in sorted(_games, key=lambda k: _games[k]['captured_at'])[:len(_games) - MAX_GAMES]:
                        _games.pop(key, None)
        elif _DIRECTORY.match(url):
            teams = {}
            for row in document['sports'][0]['leagues'][0]['teams']:
                team = row['team']
                if type(team.get('id')) is str and type(team.get('displayName')) is str and \
                        type(team.get('abbreviation')) is str:
                    teams[team['id']] = (team['displayName'], team['abbreviation'])
            if teams:
                with _lock:
                    _teams.update(teams)
    except Exception:
        return


def _espn_game(event_id, now):
    with _lock:
        record = _games.get(event_id)
        if record is None or now - record['captured_at'] > GAME_TTL_SECONDS:
            return None
        return record


def team_code(espn_team_id):
    """Official code via ESPN's own name and abbreviation; the name must also match balldontlie's."""
    with _lock:
        team = _teams.get(espn_team_id)
    if team is None:
        return None
    name, abbreviation = team
    code = nba_official_code(name, abbreviation)
    bdl = BDL_TEAMS.get(code)
    if bdl is None or normalize_name(name) != normalize_name(bdl[1]):
        return None
    return code


# ------------------------------------------------------------------ balldontlie request
def _http_get(url, key):
    import requests
    with requests.get(url, headers={'Authorization': key}, timeout=(1.5, 1.5), stream=True,
                      allow_redirects=False) as response:
        body = b''
        for chunk in response.iter_content(65536):
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return response.status_code, None
        return response.status_code, body


def _fetch(url, key, getter):
    """(document, None) or (None, reason). One attempt, hard limit, no retry."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(getter, url, key)
        try:
            status, body = future.result(timeout=REQUEST_LIMIT_SECONDS)
        except FutureTimeout:
            return None, 'TIMEOUT'
        except Exception:
            return None, 'NETWORK_ERROR'
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if status != 200:
        return None, f'HTTP_{status}' if type(status) is int else 'NETWORK_ERROR'
    if body is None:
        return None, 'BODY_TOO_LARGE'
    try:
        document = json.loads(body)
    except (ValueError, TypeError):
        return None, 'INVALID_JSON'
    if not isinstance(document, dict) or not isinstance(document.get('data'), list):
        return None, 'UNEXPECTED_SHAPE'
    return document, None


def _bdl_index(document, season):
    """Final games by (start minute, home code, visitor code); ambiguous keys are kept as lists."""
    index = {}
    for game in document['data']:
        try:
            if game.get('status') != 'Final' or game.get('season') != season or game.get('postseason') is not False:
                continue
            start = _utc_seconds(game.get('datetime'))
            home, visitor = game['home_team']['abbreviation'], game['visitor_team']['abbreviation']
            if start is None or home not in BDL_TEAMS or visitor not in BDL_TEAMS:
                continue
            if game['home_team'].get('id') != BDL_TEAMS[home][0] or game['visitor_team'].get('id') != BDL_TEAMS[visitor][0]:
                continue
            index.setdefault((start // 60, home, visitor), []).append(game)
        except (KeyError, TypeError, AttributeError):
            continue
    return index


def _compare(record, game):
    """(conflicts, overtime). Conflicts name the period and both values."""
    conflicts = []
    for side, prefix in (('home', 'home'), ('away', 'visitor')):
        espn = record[side]
        for quarter in range(4):
            theirs = game.get(f'{prefix}_q{quarter + 1}')
            if theirs != espn['periods'][quarter]:
                conflicts.append((side, f'{quarter + 1}. çeyrek', espn['periods'][quarter], theirs))
        if game.get(f'{prefix}_team_score') != espn['score']:
            conflicts.append((side, 'final', espn['score'], game.get(f'{prefix}_team_score')))
    overtime = len(record['home']['periods']) > 4 or len(record['away']['periods']) > 4
    if overtime:
        for side, prefix in (('home', 'home'), ('away', 'visitor')):
            extra = record[side]['periods'][4:]
            for index, value in enumerate(extra[:3]):
                theirs = game.get(f'{prefix}_ot{index + 1}')
                if theirs is not None and theirs != value:
                    conflicts.append((side, f'{index + 1}. uzatma', value, theirs))
    return conflicts, overtime


# ------------------------------------------------------------------ comparison
def compare(snapshot, *, getter=None, api_key=None, now=None):
    """A result dict for an NBA forecast, or None when there is nothing to compare. Never raises."""
    try:
        return _compare_snapshot(snapshot, getter or _http_get, api_key, now)
    except Exception:
        return dict(label='SECOND_SOURCE_UNAVAILABLE', reason='INTERNAL_ERROR', expected=0, matched=0,
                    agreed=0, overtime=0, conflicts=[], fixture_issues=[])


def _compare_snapshot(snapshot, getter, api_key, now):
    if not isinstance(snapshot, dict) or snapshot.get('league') != 'NBA':
        return None
    history = snapshot.get('history')
    if not isinstance(history, dict):
        return None
    expected = {}
    for side in ('home', 'away'):
        series = history.get(side)
        for ids in (series.get('provider_game_ids') or [] if isinstance(series, dict) else []):
            for event_id in ids if isinstance(ids, list) else []:
                if type(event_id) is str and event_id.isdigit():
                    expected.setdefault(event_id, set()).add(side)
    if not expected:
        return None
    now = int(time.time()) if now is None else now
    result = dict(label=None, reason=None, expected=len(expected), matched=0, agreed=0, overtime=0,
                  conflicts=[], fixture_issues=[])
    fixture_codes = {side: team_code((snapshot.get(side) or {}).get('provider_id')) for side in ('home', 'away')}
    records = {}
    for event_id in expected:
        record = _espn_game(event_id, now)
        if record is None:
            result['fixture_issues'].append(('ESPN_RECORD_MISSING', event_id))
            continue
        codes = (team_code(record['home']['team_id']), team_code(record['away']['team_id']))
        if None in codes:
            result['fixture_issues'].append(('TEAM_NOT_MAPPED', event_id))
            continue
        records[event_id] = (record, codes)
    if None in fixture_codes.values():
        result['fixture_issues'].append(('FIXTURE_TEAM_NOT_MAPPED', None))
        return _finish(result)
    if not records:
        return _finish(result)
    key = api_key if api_key is not None else os.environ.get(KEY_ENV)
    if not key:
        result['reason'] = 'KEY_NOT_CONFIGURED'
        return _finish(result)
    season = int(str(snapshot.get('season', ''))[:4]) if str(snapshot.get('season', ''))[:4].isdigit() else None
    if season is None:
        result['fixture_issues'].append(('SEASON_NOT_KNOWN', None))
        return _finish(result)
    starts = [record['start_utc'] for record, _ in records.values()]
    first = (datetime.fromtimestamp(min(starts), ET) - timedelta(days=1)).date().isoformat()
    last = (datetime.fromtimestamp(max(starts), ET) + timedelta(days=1)).date().isoformat()
    query = [('team_ids[]', BDL_TEAMS[fixture_codes['home']][0]), ('team_ids[]', BDL_TEAMS[fixture_codes['away']][0]),
             ('seasons[]', season), ('start_date', first), ('end_date', last), ('per_page', 100)]
    document, reason = _fetch(API_URL + '?' + urlencode(query), key, getter)
    if document is None:
        result['reason'] = reason
        return _finish(result)
    index = _bdl_index(document, season)
    truncated = bool((document.get('meta') or {}).get('next_cursor'))
    for event_id, (record, codes) in records.items():
        games = index.get((record['start_utc'] // 60, codes[0], codes[1])) or []
        if len(games) != 1:
            result['fixture_issues'].append(('PAGE_LIMIT' if truncated and not games else
                                             'SECOND_SOURCE_GAME_MISSING' if not games else 'AMBIGUOUS', event_id))
            continue
        result['matched'] += 1
        conflicts, overtime = _compare(record, games[0])
        for side, period, espn, theirs in conflicts:
            result['conflicts'].append(dict(event_id=event_id, home=codes[0], away=codes[1],
                                            date=datetime.fromtimestamp(record['start_utc'], ET).date().isoformat(),
                                            side=side, period=period, espn=espn, second=theirs))
        if overtime:
            result['overtime'] += 1
        elif not conflicts:
            result['agreed'] += 1
    # Same game set: the second source's most recent finals of each fixture team before the
    # forecast must be exactly the games the model used for that team.
    cutoff = snapshot.get('prediction_generated_at_utc') if type(snapshot.get('prediction_generated_at_utc')) is int else now
    for side in ('home', 'away'):
        code = fixture_codes[side]
        used = {(record['start_utc'] // 60) for event_id, (record, _) in records.items() if side in expected[event_id]}
        espn_count = sum(1 for sides in expected.values() if side in sides)
        theirs = sorted({start for (start, home, visitor) in index if code in (home, visitor) and start * 60 < cutoff
                         and start * 60 >= min(starts) - 60}, reverse=True)[:espn_count]
        if used and set(theirs) != used:
            result['fixture_issues'].append(('GAME_SET_DIFFERS', code))
    return _finish(result)


def _finish(result):
    if result['conflicts']:
        result['label'] = 'TWO_PIPELINES_CONFLICT'
    elif result['fixture_issues']:
        result['label'] = 'FIXTURE_NOT_VERIFIED'
    elif result['reason']:
        result['label'] = 'SECOND_SOURCE_UNAVAILABLE'
    elif result['matched'] == result['expected'] and result['agreed'] >= 1:
        result['label'] = 'TWO_PIPELINES_AGREE'
    else:
        result['label'] = 'FIXTURE_NOT_VERIFIED'
        result['fixture_issues'].append(('NO_REGULATION_GAME_COMPARED', None))
    with _lock:
        _counts[result['label']] += 1
    return result


def counts():
    with _lock:
        return {label: _counts.get(label, 0) for label in LABELS}


# ------------------------------------------------------------------ rendering
_SHORT = {'TWO_PIPELINES_AGREE': 'AGREE', 'TWO_PIPELINES_CONFLICT': 'CONFLICT',
          'FIXTURE_NOT_VERIFIED': 'FIXTURE_NOT_VERIFIED', 'SECOND_SOURCE_UNAVAILABLE': 'UNAVAILABLE'}


def render(result):
    if not isinstance(result, dict) or result.get('label') not in LABELS:
        return None
    parts = [result['label'],
             f"beklenen {result['expected']} maç, eşleşen {result['matched']}",
             f"uzatmasız {result['agreed']} maçta 4 çeyrek ve final aynı"]
    if result['overtime']:
        parts.append(f"uzatmalı {result['overtime']} maç başarıya katılmadı")
    for conflict in result['conflicts'][:2]:
        side = 'ev' if conflict['side'] == 'home' else 'deplasman'
        parts.append(f"{conflict['date']} {conflict['home']}–{conflict['away']} {conflict['period']} {side}: "
                     f"ESPN {conflict['espn']} / balldontlie {conflict['second']}")
    if len(result['conflicts']) > 2:
        parts.append(f"toplam {len(result['conflicts'])} fark")
    if result['fixture_issues']:
        codes = Counter(code for code, _ in result['fixture_issues'])
        parts.append('eşleşme sorunu: ' + ', '.join(f'{code} {n}' for code, n in sorted(codes.items())))
    if result['reason']:
        parts.append('istek: ' + result['reason'])
    tally = counts()
    parts.append('bu süreçte (yalnızca bellek, yeniden başlatmada sıfırlanır): ' +
                 ' · '.join(f'{_SHORT[label]} {tally[label]}' for label in LABELS))
    return ('İkinci kaynak karşılaştırması (balldontlie, gölge; bağımsız doğrulama değildir): ' +
            ' · '.join(parts))


def shadow_line(snapshot, **kw):
    """compare + render; None when there is nothing to show. Never raises."""
    try:
        return render(compare(snapshot, **kw))
    except Exception:
        return None
