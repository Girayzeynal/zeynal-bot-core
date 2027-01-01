"""Kadro uyarısı: which reported absences the model's own ten games already reflect (display rule only).

Approval: FAZ ONAY — Kadro uyarısı iyileştirme (30.12.2026); classification decided by the owner:

  OUT played in >=1 of the model's games   -> new absence            -> direction blocked
  OUT played in none of them               -> absence already in the averages -> not blocked
  QUESTIONABLE / DOUBTFUL / GTD / DAY-TO-DAY -> status uncertain     -> direction blocked
  PROBABLE played in >=1 game              -> plays as before        -> not blocked
  PROBABLE played in none                  -> return signal          -> direction blocked
  identity or participation not established -> unknown              -> direction blocked

The model's games are exactly the seal's ``history[side].provider_game_ids``; participation is read from
the ESPN box score of each of those games (the same summaries the model's history uses). Nothing here
changes a score, a total, a handicap or a simulation, and nothing is written to the seal (its hash must
stay): the result is a presentation-time annotation. Missing data never unblocks: a player is "not
played" only when every window game was read and he is absent by ESPN athlete id, or listed by exact name
without minutes. Players ESPN does not list are not checked (returns are stated as unchecked).

Correction (01.01.2027): an empty roster list used to count as "nobody to warn about" although the source
may not have been read at all. The list is known only when the seal has roster rows and, in this process,
ESPN's injury list for the game was read completely (``listing``). ESPN's Day-To-Day and Suspended rows
have no value in the seal; their count comes from ``listing``.

Decision 02.01.2027 (FAZ ONAY — Yön her zaman görünsün): the direction is always shown. Where the table
above says "blocked" the player is counted in the KADRO RİSKİ label next to the direction; an unknown list
gives KADRO BİLİNMİYOR and a league without a roster source KADRO KAYNAĞI YOK.
"""
import asyncio
import re
import time

SUMMARY_URL = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event='
BUDGET_SECONDS = 10
UNCERTAIN = frozenset({'QUESTIONABLE', 'DOUBTFUL', 'GTD', 'DAY-TO-DAY'})
NEEDS_WINDOW = frozenset({'OUT', 'PROBABLE'})
WARNED = UNCERTAIN | NEEDS_WINDOW
BLOCKING = frozenset({'NEW_ABSENCE', 'UNCERTAIN_STATUS', 'PROBABLE_RETURN', 'UNKNOWN'})


def _name(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip().casefold()


def entries(snapshot):
    """Warned players of the stored roster evidence, once each: a record repeating a pre-signal (same id, or
    same name and status) or a nameless record next to pre-signals is not counted again."""
    roster = snapshot.get('roster_evidence') if isinstance(snapshot.get('roster_evidence'), dict) else {}
    out, ids, names = [], set(), set()
    pre = roster.get('pre_signals') if isinstance(roster.get('pre_signals'), list) else []
    rec = roster.get('records') if isinstance(roster.get('records'), list) else []
    for kind, rows in (('pre_signals', pre), ('records', rec)):
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            status = str(row.get('status') or '').upper()
            if status not in WARNED:
                continue
            pid = row.get('player_id') if isinstance(row.get('player_id'), str) and row['player_id'].isdigit() else None
            name = str(row.get('player') or row.get('player_name') or '')
            team = str(row.get('team_id')) if row.get('team_id') is not None else None
            if (pid and (team, pid, status) in ids) or (name and (_name(name), status) in names):
                continue
            if kind == 'records' and not pid and not name and pre:
                continue
            ids.add((team, pid, status)); names.add((_name(name), status)) if name else None
            sources = row.get('sources') if isinstance(row.get('sources'), list) else [row.get('source')]
            out.append(dict(team_id=team, player_id=pid, name=name or '#' + str(index), status=status,
                            sources=sorted({str(src).upper() for src in sources if src}),
                            confirmed=row.get('evidence_tier') == 'CONFIRMED_EVIDENCE'))
    return out


def read_listing(service, snapshot):
    """ESPN's injury-list result for this game from the roster reviewer of this process, or None."""
    try:
        reviewer = getattr(service, '_nba_roster_reviewer', None)
        ids = snapshot.get('provider_fixture_ids')
        if snapshot.get('league') != 'NBA' or reviewer is None or not isinstance(ids, list) or not ids:
            return None
        listing = reviewer.espn_listing(ids[0])
    except (AttributeError, TypeError, KeyError):
        return None
    return listing if isinstance(listing, dict) else None


def listing_text(listing):
    """One phrase for the card: what came back from ESPN's injury list."""
    if not listing:
        return 'ESPN sakatlık listesi bu oturumda okunmadı'
    if listing.get('status') == 'UNAVAILABLE':
        code = listing.get('http_status')
        return 'ESPN sakatlık listesi alınamadı · ' + (f'HTTP {code}' if type(code) is int else str(listing.get('error') or 'hata türü yok'))
    if listing.get('status') != 'READ':
        return 'ESPN yanıtı bu maça bağlanamadı'
    text = f"ESPN sakatlık listesi okundu · {listing.get('rows', 0)} kayıt"
    if listing.get('not_sealed'):
        text += f" · Day-To-Day/Suspended {listing['not_sealed']}"
    if listing.get('rejected'):
        text += f" · okunamayan satır {listing['rejected']}"
    return text


def listing_gap(snapshot, listing):
    """Why the roster list is not fully known, or None when it was read completely."""
    if snapshot.get('league') != 'NBA':
        return 'bu lig için kadro/sakatlık kaynağı bağlı değil'
    roster = snapshot.get('roster_evidence') if isinstance(snapshot.get('roster_evidence'), dict) else {}
    stored = any(isinstance(row, dict) for key in ('pre_signals', 'records')
                 for row in (roster.get(key) if isinstance(roster.get(key), list) else []))
    complete = bool(listing and listing.get('status') == 'READ' and not listing.get('rejected')
                    and not listing.get('not_sealed'))
    return None if stored and complete else listing_text(listing)


def team_windows(snapshot):
    """{ESPN team id: [ESPN game ids of the model's window]} from the seal (NBA only)."""
    if snapshot.get('league') != 'NBA':
        return {}
    history = snapshot.get('history') if isinstance(snapshot.get('history'), dict) else {}
    out = {}
    for side in ('home', 'away'):
        team = (snapshot.get(side) or {}).get('provider_id')
        games = (history.get(side) or {}).get('provider_game_ids')
        if not isinstance(team, str) or not isinstance(games, list) or not games:
            continue
        ids = []
        for entry in games:
            digits = [g for g in (entry if isinstance(entry, list) else [entry]) if isinstance(g, str) and g.isdigit()]
            ids.append(digits[0] if len(digits) == 1 else None)
        out[team] = ids
    return out


def box_score(document, game_id, team_id):
    """{athlete id: (display name, minutes played)} of one team in one ESPN summary; ValueError if unbound."""
    header = document.get('header') or {}
    if str(header.get('id')) != game_id:
        raise ValueError('BOX_SCORE_GAME_MISMATCH')
    teams = [t for t in (document.get('boxscore') or {}).get('players') or []
             if str((t.get('team') or {}).get('id')) == team_id]
    if len(teams) != 1:
        raise ValueError('BOX_SCORE_TEAM_MISSING')
    athletes = {}
    for block in teams[0].get('statistics') or []:
        names = [str(n).upper() for n in block.get('names') or []]
        keys = [str(k) for k in block.get('keys') or []]
        index = names.index('MIN') if 'MIN' in names else keys.index('minutes') if 'minutes' in keys else None
        for row in block.get('athletes') or []:
            athlete = row.get('athlete') or {}
            pid = athlete.get('id')
            if not isinstance(pid, str) or not pid.isdigit():
                continue
            minutes = 0
            stats = row.get('stats') or []
            if row.get('didNotPlay') is not True and index is not None and index < len(stats):
                match = re.match(r'\s*(\d+)', str(stats[index]))
                minutes = int(match.group(1)) if match else 0
            athletes[pid] = (str(athlete.get('displayName') or ''), minutes)
    if not athletes:
        raise ValueError('BOX_SCORE_EMPTY')
    return athletes


def collect(snapshot, fetch, budget=BUDGET_SECONDS):
    """dict(status='OK', teams={team: dict(games, read, athletes={pid: dict(name, played)})}),
    dict(status='NOT_APPLICABLE') or dict(status='UNAVAILABLE', reason). Never raises."""
    needed = {e['team_id'] for e in entries(snapshot) if e['status'] in NEEDS_WINDOW}
    windows = {t: g for t, g in team_windows(snapshot).items() if t in needed}
    if not needed:
        return dict(status='NOT_APPLICABLE')
    if fetch is None or not windows:
        return dict(status='UNAVAILABLE', reason='NO_WINDOW_OR_SOURCE')
    from verified_history import checked_fetch
    stop = time.monotonic() + budget
    teams = {}
    for team, games in windows.items():
        athletes, read = {}, 0
        for game in games:
            if game is None or time.monotonic() > stop:
                continue
            try:
                players = box_score(checked_fetch(fetch, 'ESPN', SUMMARY_URL + game)['document'], game, team)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError):
                # one unreadable game only keeps the window incomplete; it never unblocks
                continue
            read += 1
            for pid, (name, minutes) in players.items():
                slot = athletes.setdefault(pid, dict(name=name, played=0))
                slot['played'] += 1 if minutes > 0 else 0
        teams[team] = dict(games=len(games), read=read, athletes=athletes)
    return dict(status='OK', teams=teams)


async def collect_async(snapshot, fetch, budget=BUDGET_SECONDS):
    try:
        return await asyncio.wait_for(asyncio.to_thread(collect, snapshot, fetch, budget), timeout=budget + 2)
    except asyncio.TimeoutError:
        return dict(status='UNAVAILABLE', reason='TIMEOUT')


def classify(entry, participation):
    """One of NEW_ABSENCE, ABSORBED_ABSENCE, UNCERTAIN_STATUS, PROBABLE_ACTIVE, PROBABLE_RETURN, UNKNOWN."""
    if entry['status'] in UNCERTAIN:
        return 'UNCERTAIN_STATUS'
    team = ((participation or {}).get('teams') or {}).get(entry['team_id']) if (participation or {}).get('status') == 'OK' else None
    if team is None:
        return 'UNKNOWN'
    complete = team['read'] == team['games'] and team['games'] > 0
    athletes = team['athletes']
    if entry['player_id'] is not None:
        played = athletes.get(entry['player_id'], {}).get('played', 0)
        if played == 0 and not complete:
            return 'UNKNOWN'
    else:
        named = [a for a in athletes.values() if _name(a['name']) == _name(entry['name']) and _name(entry['name'])]
        if len(named) != 1 or (named[0]['played'] == 0 and not complete):
            return 'UNKNOWN'
        played = named[0]['played']
    if entry['status'] == 'OUT':
        return 'NEW_ABSENCE' if played else 'ABSORBED_ABSENCE'
    return 'PROBABLE_ACTIVE' if played else 'PROBABLE_RETURN'
