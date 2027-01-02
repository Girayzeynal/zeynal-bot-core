"""Sakatlık etkisi: what the OUT players of an NBA game are worth to the home margin (shadow only).

Approval: FAZ ONAY — kalan maddeler, sakatlık etkisi (02.01.2027). Used by the güç modeli block only. For each
OUT player of the sealed roster list with an ESPN id, from his team's own last ten games (the seal's window):

    value = minutes per team game x (game score per minute above a replacement player, shrunk)
    home margin changes by POINTS x (home value - away value)

Games he missed inside the window count as zero minutes, so an absence the averages already contain weighs less.
POINTS was fitted on 2020/21-2024/25; on the 1,546 games after that the margin error fell by 0.16 points
[0.05, 0.27]; the total did not improve and is left alone (docs/absence-effect-20270102.md). Questionable and
Day-To-Day players and returning players are not counted.

It reads the summaries the analysis has just used (same source and cache): no quota, nothing written, and no
part of the sealed forecast, the ledger or MODEL_DIGEST.
"""
import re
import time

from hybrid_engine import roster_participation as rp

POINTS = -0.43
REPLACEMENT, SHRINK_MINUTES = 0.26, 100.0
MIN_GAMES = 6
BUDGET_SECONDS = 8
WEIGHTS = dict(points=1, field_goals_made=.4, field_goals_attempted=-.7, free_throws_missed=-.4, offensive_rebounds=.7,
               defensive_rebounds=.3, steals=1, assists=.7, blocks=.7, fouls=-.4, turnovers=-1)
_KEYS = {'points': ('points',), 'fieldGoalsMade-fieldGoalsAttempted': ('field_goals_made', 'field_goals_attempted'),
         'freeThrowsMade-freeThrowsAttempted': ('made', 'attempted'), 'offensiveRebounds': ('offensive_rebounds',),
         'defensiveRebounds': ('defensive_rebounds',), 'steals': ('steals',), 'assists': ('assists',), 'blocks': ('blocks',),
         'fouls': ('fouls',), 'turnovers': ('turnovers',), 'minutes': ('minutes',)}


def game_score(stats):
    """Hollinger's game score from the WEIGHTS fields."""
    return sum(weight * stats[name] for name, weight in WEIGHTS.items())


def value(games, minutes, score):
    """One player's value from his minutes and game score in a window of ``games`` team games."""
    return minutes / games * ((score + SHRINK_MINUTES * REPLACEMENT) / (minutes + SHRINK_MINUTES) - REPLACEMENT)


def box_lines(document, game_id, team_id):
    """{athlete id: (minutes, game score)} of the players of one team who played; ValueError if unbound or unclear."""
    if str((document.get('header') or {}).get('id')) != game_id:
        raise ValueError('BOX_SCORE_GAME_MISMATCH')
    teams = [t for t in (document.get('boxscore') or {}).get('players') or [] if str((t.get('team') or {}).get('id')) == team_id]
    if len(teams) != 1:
        raise ValueError('BOX_SCORE_TEAM_MISSING')
    out = {}
    for block in teams[0]['statistics']:
        if not set(_KEYS) <= set(block['keys']):
            raise ValueError('BOX_SCORE_COLUMNS_MISSING')
        for row in block['athletes']:
            if row.get('didNotPlay') is True or not row.get('stats'):
                continue
            stats = {}
            for key, text in zip(block['keys'], row['stats'], strict=True):
                if key not in _KEYS:
                    continue
                numbers = str(text).split('-')
                if len(numbers) != len(_KEYS[key]) or not all(re.fullmatch(r'\d+', n) for n in numbers):
                    raise ValueError('BOX_SCORE_VALUE_INVALID')
                stats.update(zip(_KEYS[key], map(int, numbers)))
            stats['free_throws_missed'] = stats['attempted'] - stats['made']
            if stats['minutes'] > 0:
                out[str(row['athlete']['id'])] = (stats['minutes'], game_score(stats))
    if not out:
        raise ValueError('BOX_SCORE_EMPTY')
    return out


def effect(snapshot, fetch, budget=BUDGET_SECONDS):
    """None without an OUT player; else dict(status='OK', margin, players=[(name, side, points)], out, unknown) or
    dict(status='UNAVAILABLE'). ``margin`` is added to the home margin. Never raises for a source failure."""
    out = [e for e in rp.entries(snapshot) if e['status'] == 'OUT']
    if snapshot.get('league') != 'NBA' or not out:
        return None
    sides = {str(snapshot[s]['provider_id']): s for s in ('home', 'away')}
    windows = {t: g for t, g in rp.team_windows(snapshot).items() if any(e['team_id'] == t for e in out)}
    if fetch is None or set(windows) != {e['team_id'] for e in out} or any(len(g) < MIN_GAMES or None in g for g in windows.values()):
        return dict(status='UNAVAILABLE')
    from verified_history import checked_fetch
    stop, totals = time.monotonic() + budget, {}
    try:
        for team, games in windows.items():
            for game in games:
                if time.monotonic() > stop:
                    return dict(status='UNAVAILABLE')
                for pid, (minutes, score) in box_lines(checked_fetch(fetch, 'ESPN', rp.SUMMARY_URL + game)['document'], game, team).items():
                    slot = totals.setdefault((team, pid), [0, 0.0])
                    slot[0] += minutes
                    slot[1] += score
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError):
        return dict(status='UNAVAILABLE')
    players, unknown = [], 0
    for e in out:
        side = sides[e['team_id']]
        if e['player_id'] is None:
            unknown += 1
            continue
        minutes, score = totals.get((e['team_id'], e['player_id']), (0, 0.0))
        if minutes:
            players.append((e['name'], side, POINTS * value(len(windows[e['team_id']]), minutes, score)))
    margin = sum(points if side == 'home' else -points for _, side, points in players)
    return dict(status='OK', margin=margin, players=sorted(players, key=lambda p: p[2]), out=len(out), unknown=unknown)
