"""Join cached official player seconds to a European forecast's native history."""

import json
import re
from collections import defaultdict
from statistics import mean

from core.team_identity import digest
from hybrid_engine.boxes import normalize_box, url_for
from hybrid_engine.data import STRICT, available_at, local_path


def rotation_history(ctx, history, *, asof_utc, read_receipt):
    league = ctx['league']
    if league not in ('EUROLEAGUE', 'EUROCUP') or not 0 < asof_utc < ctx['fixture_start_utc']:
        raise ValueError('EUROPE_ROTATION_HISTORY_CUTOFF_OR_LEAGUE')
    sides = {side: ctx[side]['provider_id'] for side in ('home', 'away')}
    eligible = sorted((r for r in history if r['provider'] == 'EUROLEAGUE_LIVE'
        and r['league'].upper() == league and r['season'] == ctx['season']
        and r['fixture_id'] != ctx['fixture_id'] and r['home_team_id'] != r['away_team_id']
        and r['periods'] and len(r['periods']['home']) == len(r['periods']['away']) >= 4
        and r['fixture_start_utc'] < available_at(r, STRICT) <= asof_utc),
        key=lambda r: (r['fixture_start_utc'], r['fixture_id']), reverse=True)
    teams = {}
    for side, team_id in sides.items():
        covered = []
        overtime = []
        samples = defaultdict(list)
        checked = set()
        for row in eligible:
            if len(checked) == 8:
                break
            if team_id not in (row['home_team_id'], row['away_team_id']) or row['fixture_id'] in checked:
                continue
            checked.add(row['fixture_id'])
            box_side = 'home' if row['home_team_id'] == team_id else 'away'
            native = 'local' if box_side == 'home' else 'road'
            try:
                receipt = read_receipt(url_for(row))
                if not receipt or not row['fixture_start_utc'] < receipt['observed_at_utc'] <= receipt['ingested_at_utc'] <= asof_utc:
                    continue
                box = normalize_box(row, receipt)
                box_players = [p for p in box['players'] if p['side'] == box_side]
                players = {p['player_id']: p['seconds_played'] for p in box_players}
                game_seconds = (40 + 5 * (len(row['periods'][box_side]) - 4)) * 60
                if (len(players) != len(box_players)
                        or any(not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', pid)
                               or not 0 <= seconds <= game_seconds for pid, seconds in players.items())
                        or sum(players.values()) != 5 * game_seconds):
                    continue
                coach = receipt['document'][native].get('coach') or {}
                coach_id = coach.get('code') if isinstance(coach, dict) else None
                if not isinstance(coach_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', coach_id):
                    coach_id = None
                game = dict(fixture_id=row['fixture_id'], start_utc=row['fixture_start_utc'],
                    document_sha256=receipt['document_sha256'], source_url=receipt['source_url'],
                    ingested_at_utc=receipt['ingested_at_utc'], coach_id=coach_id, game_seconds=game_seconds)
                if not box['regulation_eligible']:
                    overtime.append(game)
                    continue
                covered.append(game)
                for pid, seconds in players.items():
                    if seconds > 0:
                        samples[pid].append(seconds)
            except (ValueError, KeyError, TypeError, OSError, OverflowError):
                # The game score and the other team's minutes stay usable.
                continue
        players = [dict(player_id=pid, mean_seconds_when_played=mean(seconds), played_games=len(seconds))
                   for pid, seconds in samples.items()]
        teams[side] = dict(team_id=team_id, checked_games=len(checked), verified_games=covered, verified_overtime_games=overtime,
            players=sorted(players, key=lambda item: (-item['played_games'], -item['mean_seconds_when_played'], item['player_id'])))
    return dict(format='EUROPE_OFFICIAL_ROTATION_HISTORY_V1', league=league, season=ctx['season'],
        fixture_id=ctx['fixture_id'], original_forecast_sha256=ctx['original_forecast_sha256'],
        asof_utc=asof_utc, teams=teams, forecast_input=False, availability_verified=False, coach_effect=None)


def cached_reader(box_directory):
    def read(url):
        pin = digest(dict(provider='EUROLEAGUE_LIVE', url=url))
        path = local_path(box_directory / 'box-receipts' / (pin + '.json'))
        if path.is_file() and path.stat().st_size <= 2 * 1024 * 1024:
            return json.loads(path.read_text())
        return None
    return read


def render(report, ctx, native_rosters):
    lines = ['Resmî geçmiş maç dakikaları']
    for side, team in report['teams'].items():
        games = team['verified_games']
        overtime = team['verified_overtime_games']
        coverage = f"{len(games)} normal süre, {len(overtime)} uzatmalı"
        lines.append(f"{ctx[side]['official_name']} · {len(games)+len(overtime)}/{team['checked_games']} kutu skor · {coverage}")
        registration = (native_rosters or {}).get('teams', {}).get(side, {})
        roster = {p['player_id']: p['name'] for p in registration.get('registered_players', [])
                  if p['team_id'] == team['team_id']}
        for p in team['players'][:6]:
            pid = p['player_id']
            lines.append(f"{roster.get(pid, pid)} · {p['mean_seconds_when_played'] / 60:.1f} dk · {p['played_games']} maç")
        coaches = list(dict.fromkeys(g['coach_id'] for g in sorted([*games,*overtime], key=lambda g:g['start_utc'], reverse=True) if g['coach_id']))
        if coaches:
            lines.append('Geçmiş resmî koç kimliği · ' + ', '.join(coaches))
    lines.append('Ortalamalar oyuncunun süre aldığı, normal sürede biten maçlara aittir. Güncel katılım, tahmini dakika ve koç etkisi henüz hesapta yok.')
    return '\n'.join(lines)
