"""Kadro kaydı (shadow): who was listed out when an NBA game was forecast, an hour and half an hour before it.

Approval: Aşama 1, kadro durumu (02.01.2027), for NBA games only. The official report is switched off in the code
(OFFICIAL_REPORT): the NBA's file server does not answer the bot's own name, and it is not asked under another
one. ESPN's list is read. Part of the automatic notebook (hybrid_engine/auto_analysis.py) and kept in its
file. Nothing here reaches the sealed forecast, the archive or a model input, and no message is sent.

One row per game and stage. An hour before the start the official report had named 90% of the absent players' value,
half an hour before 97% (1,552 past games); a day before only 40%. Rules, fixed before the first row:

* Official report, when switched on: the PDF of the latest quarter hour, from the NBA's own file server, read once for all games.
* A team's absent players are ESPN's Out and Suspended; those the official report lists as Out when it was
  read, unless the team had not sent its list yet. Both lists are kept.
* ``margin_shift`` is the sum of hybrid_engine/absence_effect.py over them: what they change in the home margin
  of the güç modeli. None when the box scores of a team's last ten games could not all be read.
"""
from collections import OrderedDict
from datetime import datetime
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

from hybrid_engine import absence_effect as ae, current_roster as cr
from hybrid_engine.roster_participation import SUMMARY_URL
from hybrid_engine.strength_rating import season_of

LOG = logging.getLogger(__name__)
FORECAST, HOUR, HALF = 'TAHMIN', '60', '30'
# stage -> seconds before the start: read from the first, not after the second
STAGES = {HOUR: (3590, 2700), HALF: (1790, 900)}
ATTEMPTS = 3
ATTEMPT_SECONDS = 110
PDF_SECONDS = 15
PDF_PAUSE_SECONDS = 1.2                            # the file server's robots.txt asks for one second
MAX_BOXES = 900
READ, MISSING, CLOSED = 'READ', 'NOT_READ', 'CLOSED'
OFFICIAL_REPORT = False                            # ana proje, karar 1 (02.01.2027); see the docstring
SCHEMA = '''
CREATE TABLE IF NOT EXISTS auto_rosters(
  game_id TEXT NOT NULL REFERENCES auto_forecasts(game_id), stage TEXT NOT NULL, start_utc INTEGER NOT NULL,
  observed_utc INTEGER NOT NULL, official_code TEXT NOT NULL, official_report_utc INTEGER, espn_code TEXT NOT NULL,
  players TEXT NOT NULL, margin_shift REAL, PRIMARY KEY(game_id,stage), CHECK(observed_utc < start_utc));
'''


def code_of(exc):
    text = str(exc)
    return text if isinstance(exc, ValueError) and text.isascii() and text.isupper() and len(text) < 60 else type(exc).__name__


class RosterWatch:
    def __init__(self, notebook, fetch, pause, *, clock=time.time, get=cr.native_get, extract=cr.pdf_extract):
        self.notebook, self.fetch, self.pause, self.clock = notebook, fetch, pause, clock
        self.get, self.extract = get, extract
        self.boxes, self.teams, self.players = OrderedDict(), {}, {}
        self.attempts, self.report, self.error = {}, None, None
        self.done = {(r['game_id'], r['stage']) for r in notebook.rosters()}

    # -- box scores: filled from the summaries the forecast has just read, asked for again only when missing

    def remember(self, document):
        """Keep the minutes, scores and names of one finished game; anything unclear is left out."""
        try:
            game = str(document['header']['id'])
            for side in document['header']['competitions'][0]['competitors']:
                team = str(side['team']['id'])
                lines = ae.box_lines(document, game, team)
                self.teams[team] = str(side['team']['displayName'])
                self.boxes[(game, team)] = lines
                names = self.players.setdefault(team, {})
                for block in next(t for t in document['boxscore']['players'] if str(t['team']['id']) == team)['statistics']:
                    for row in block['athletes']:
                        if str(row['athlete']['id']) in lines:
                            names[cr.player_key(row['athlete']['displayName'])] = str(row['athlete']['id'])
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, StopIteration):
            return
        while len(self.boxes) > MAX_BOXES:
            self.boxes.popitem(last=False)

    def window(self, team, games, start):
        """Box scores of the team's last ten games of this season, or None."""
        season = season_of(datetime.fromtimestamp(start, ZoneInfo('America/New_York')).date())
        past = sorted((g for g in games if g['score'] is not None and g['start'] < start and team in (g['home'], g['away'])
                       and season_of(g['day']) == season), key=lambda g: (g['start'], g['id']))[-10:]
        for g in past:
            if (g['id'], team) not in self.boxes:
                receipt = self.fetch('ESPN', SUMMARY_URL + g['id'])
                if receipt.get('status') == 'DOCUMENT_RECEIVED':
                    self.remember(receipt['document'])
        rows = [self.boxes.get((g['id'], team)) for g in past]
        return rows if len(rows) >= ae.MIN_GAMES and all(rows) else None

    # -- sources

    def official(self):
        """dict(code, at, extraction) of the newest quarter-hour report; one download per report."""
        if not OFFICIAL_REPORT:
            return dict(url=None, code=CLOSED, at=None, extraction=None)
        now = int(self.clock())
        from hybrid_engine.nba_injury_source import official_nba_injury_report_reference
        from hybrid_engine.official_report_link import assert_report_title
        code = MISSING
        for url in cr.direct_report_urls(now, count=2):
            if self.report and self.report['url'] == url:
                return self.report
            self.pause(PDF_PAUSE_SECONDS)
            try:
                received = self.get(url, deadline=time.monotonic() + PDF_SECONDS)
                if received.get('status') != 'RECEIVED':
                    code = f"HTTP_{received['http_status']}" if received.get('http_status') else str(received.get('error') or MISSING)
                    continue
                if not received['body'].startswith(b'%PDF-'):
                    raise ValueError('INVALID_OFFICIAL_PDF')
                reference = official_nba_injury_report_reference(url, retrieved_at_utc=now, prediction_utc=now)
                with TemporaryDirectory(prefix='zeynal-rapor-') as folder:
                    path = Path(folder) / 'rapor.pdf'
                    path.write_bytes(received['body'])
                    extraction = self.extract(path, deadline=time.monotonic() + PDF_SECONDS)
                if extraction.get('status') != 'PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION':
                    raise ValueError(str(extraction.get('status') or 'OFFICIAL_REPORT_NOT_PARSED'))
                assert_report_title(extraction, reference)
                self.report = dict(url=url, code=READ, at=reference['report_timestamp_utc'], extraction=extraction)
                return self.report
            except Exception as exc:
                return dict(url=url, code=code_of(exc), at=None, extraction=None)
        return dict(url=None, code=code, at=None, extraction=None)

    def espn(self, game):
        """(code, rows) of ESPN's list on the game's own page; names of both teams are learned from it."""
        try:
            receipt = self.fetch('ESPN', SUMMARY_URL + game['id'])
            if receipt.get('status') != 'DOCUMENT_RECEIVED':
                return str(receipt.get('status') or MISSING), []
            document = receipt['document']
            competition, = document['header']['competitions']
            sides = {c['homeAway']: c['team'] for c in competition['competitors']}
            if (str(document['header']['id']) != game['id'] or cr.utc(competition['date']) != game['start']
                    or any(str(sides[s]['id']) != game[s] for s in ('home', 'away'))):
                return 'GAME_MISMATCH', []
            teams = {s: dict(id=game[s], name=sides[s]['displayName'], abbreviation=sides[s]['abbreviation']) for s in sides}
            self.teams.update((t['id'], t['name']) for t in teams.values())
            rows, rejected, _ = cr.espn_rows_detailed(document, teams, int(self.clock()))
            return (READ if not rejected else 'READ_PARTLY'), rows
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            return code_of(exc), []

    # -- one game

    def observe(self, game, stage, games):
        """Read both sources and keep the row. True when nothing is left to try again for."""
        espn_code, listed = self.espn(game)
        report = self.official()
        # Box scores first: they also give the ids of the names in the official report.
        windows = {s: self.window(game[s], games, game['start']) for s in ('home', 'away')}
        official_code, rows, sent = report['code'], [], {s: False for s in ('home', 'away')}
        if report['code'] == READ and not all(game[s] in self.teams for s in sent):
            official_code = 'TEAM_NAMES_UNKNOWN'
        elif report['code'] == READ:
            teams = {s: dict(id=game[s], name=self.teams[game[s]], abbreviation='') for s in sent}
            names = {game[s]: self.names(game[s], listed) for s in sent}
            rows, _ = cr.nba_rows(report['extraction'], teams, names, dict(fixture_start_utc=game['start']), report['at'])
            sent, listed_game = self.submitted(report['extraction'], teams, game['start'])
            official_code = READ if all(sent.values()) else 'TEAM_NOT_SUBMITTED' if listed_game else 'GAME_NOT_LISTED'
        players, out = {}, {s: set() for s in sent}
        side_of = {game['home']: 'home', game['away']: 'away'}
        for source, found in (('official', rows), ('espn', listed)):
            for row in found:
                side = side_of[row['team_id']]
                key = (side, row['player_id'] or cr.player_key(row['player_name']))
                entry = players.setdefault(key, dict(side=side, id=row['player_id'], name=row['player_name'], official=None, espn=None))
                entry[source] = row['status']
                if source == 'espn':
                    entry['espn_utc'] = row['status_updated_at_utc']
        for (side, _), entry in players.items():
            status = entry['official'] if sent[side] else entry['espn']
            if entry['id'] and status in (('Out',) if sent[side] else ('Out', 'Suspended')):
                out[side].add(entry['id'])
        known = all(sent[s] or espn_code == READ for s in sent)
        shift = self.shift(out, windows) if known and all(windows.values()) else None
        observed = int(self.clock())
        if observed < game['start']:
            self.notebook.keep_roster(dict(game_id=game['id'], stage=stage, start_utc=game['start'], observed_utc=observed,
                                           official_code=official_code, official_report_utc=report['at'], espn_code=espn_code,
                                           players=json.dumps(list(players.values()), ensure_ascii=False, separators=(',', ':')), margin_shift=shift))
        return official_code == READ if OFFICIAL_REPORT else shift is not None

    def names(self, team, listed):
        found = {cr.player_key(r['player_name']): r['player_id'] for r in listed if r['team_id'] == team}
        return {**found, **self.players.get(team, {})}

    @staticmethod
    def submitted(extraction, teams, start):
        """({side: the team has sent its list}, the game is in the report)"""
        day = datetime.fromtimestamp(start, ZoneInfo('America/New_York')).strftime('%m/%d/%Y')
        matchup = '@'.join(cr._NBA_ABBREVIATIONS[cr.team_key(teams[s]['name'])] for s in ('away', 'home'))
        mine = lambda rows: [r for r in rows if r['matchup'] == matchup and r['game_date'] == day]
        present, waiting = mine(extraction['rows']), mine(extraction.get('not_submitted') or [])
        late = {cr.team_key(r['team']) for r in waiting}
        listed = bool(present or waiting)
        return {s: listed and cr.team_key(t['name']) not in late for s, t in teams.items()}, listed

    @staticmethod
    def shift(out, windows):
        """Change of the home margin by the absent players."""
        margin = 0.0
        for side, sign in (('home', 1), ('away', -1)):
            rows = windows[side]
            for player in out[side]:
                minutes, score = (sum(r[player][i] for r in rows if player in r) for i in (0, 1))
                if minutes:
                    margin += sign * ae.POINTS * ae.value(len(rows), minutes, score)
        return margin

    def due(self, games, saved, now):
        """[(game, stage)] to read now: an hour and half an hour before the start of every forecast game."""
        out = []
        for g in games:
            for stage, (first, last) in STAGES.items():
                key = (g['id'], stage)
                count, at = self.attempts.get(key, (0, 0))
                if g['id'] in saved and key not in self.done and last <= g['start'] - now <= first and count < ATTEMPTS and now - at >= ATTEMPT_SECONDS:
                    out.append((g, stage))
        return sorted(out, key=lambda x: (x[0]['start'], x[0]['id']))

    def read(self, game, stage, games):
        """One attempt; a failure is kept for the report and never reaches the forecasts."""
        key = (game['id'], stage)
        self.attempts[key] = (self.attempts.get(key, (0, 0))[0] + 1, int(self.clock()))
        while len(self.attempts) > 200:
            self.attempts.pop(next(iter(self.attempts)))
        try:
            if self.observe(game, stage, games):
                self.done.add(key)
            self.error = None
        except Exception as exc:
            self.error = code_of(exc)
            LOG.warning('roster record failed: %s', self.error)
