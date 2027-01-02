"""Otomatik analiz defteri (shadow): every NBA game forecast once before tip-off, plus the last line.

Approval: FAZ ONAY — Otomatik maç analizi ve son çizgi kaydı (02.01.2027). Why not /analyze for every game:
* The Odds API costs 3 credits per analysis and this process sends it at most 24 requests a day; a full NBA
  night does not fit in the free plan. Here only public ESPN pages are read: no key, no credit.
* The production archive is read whole by the reports (1,000 records, 48 MB). Every NBA game in it would
  stop them within the season, and would change which games enter the registered calibration plan.
So the same score function runs on the same history, and a few numbers per game go to a small file of its
own beside the archive. Nothing here is sealed, sent or shown as the official forecast.

One row per game, written once: official score function, güç modeli and the line of that moment, at most
LEAD_SECONDS before tip-off. The closing line is the last one seen before the scheduled start, from the
same bookmaker, looked up again every two minutes in the last CLOSE_SECONDS. Results are not stored: they
come from the güç modeli's scoreboards. EuroLeague and EuroCup rows (hybrid_engine/europe_auto.py) share
the file; the game id tells the league. hybrid_engine/roster_watch.py adds who was listed out (NBA only).
"""
import asyncio
from contextlib import closing, contextmanager
import logging
import os
from pathlib import Path
import sqlite3
import time

from hybrid_engine.observed_markets import observe_espn
from hybrid_engine.strength_rating import SCOREBOARD, et_day, season_of

LOG = logging.getLogger(__name__)
FILE_NAME = 'auto_analysis.sqlite'
LEAD_SECONDS = 10 * 3600
LATEST_SECONDS = 600                               # no forecast in the last ten minutes
WAIT_FOR_LINE_SECONDS = 3600                       # until an hour before tip-off a missing line is waited for
CLOSE_SECONDS = 900
CLOSE_EVERY_SECONDS = 110
TICK_SECONDS = 60
NEXT_GAME_SECONDS = 90
IDLE_SECONDS = 600
RETRY_SECONDS = 1800
REQUEST_PAUSE_SECONDS = 0.3
YIELD_SECONDS = 60                                 # longest wait, per request, for a running /analyze
REFUSALS = ('SOURCE_RATE_LIMITED', 'SOURCE_ACCESS_DENIED')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS auto_forecasts(
  game_id TEXT PRIMARY KEY, day TEXT NOT NULL, start_utc INTEGER NOT NULL, created_utc INTEGER NOT NULL,
  home TEXT NOT NULL, away TEXT NOT NULL, home_name TEXT NOT NULL, away_name TEXT NOT NULL,
  model_digest TEXT NOT NULL, model_home REAL NOT NULL, model_away REAL NOT NULL,
  rating_home REAL, rating_away REAL, book TEXT, line_total REAL, line_margin REAL,
  CHECK(created_utc < start_utc));
CREATE TABLE IF NOT EXISTS auto_closing(
  game_id TEXT PRIMARY KEY REFERENCES auto_forecasts(game_id), start_utc INTEGER NOT NULL,
  observed_utc INTEGER NOT NULL, book TEXT NOT NULL, line_total REAL, line_margin REAL,
  CHECK(observed_utc < start_utc));
'''


_USER_ANALYSES = [0]                               # /analyze requests being answered; changed on the event loop only


@contextmanager
def user_analysis():
    _USER_ANALYSES[0] += 1
    try:
        yield
    finally:
        _USER_ANALYSES[0] -= 1


def archive_path():
    return Path(os.getenv('PREDICTION_LEDGER_DB', '/data/prediction_ledger.sqlite')).with_name(FILE_NAME)


def league_of(game_id):
    return {'E': 'EUROLEAGUE', 'U': 'EUROCUP'}.get(game_id[:1], 'NBA')


class Notebook:
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def prepare(self):
        with closing(self._connect()) as db, db:
            from hybrid_engine.roster_watch import SCHEMA as ROSTERS
            db.executescript(SCHEMA + ROSTERS)

    def add(self, row):
        """Once per game; a second forecast of the same game is ignored."""
        with closing(self._connect()) as db, db:
            return db.execute(f"INSERT INTO auto_forecasts({','.join(row)}) VALUES({','.join(':' + k for k in row)}) "
                              'ON CONFLICT(game_id) DO NOTHING', row).rowcount == 1

    def close(self, game_id, start, observed, line):
        """Keep the latest line seen before the start, per market: an empty one never erases a number."""
        with closing(self._connect()) as db, db:
            db.execute('INSERT INTO auto_closing VALUES(?,?,?,?,?,?) ON CONFLICT(game_id) DO UPDATE SET '
                       'start_utc=excluded.start_utc,observed_utc=excluded.observed_utc,'
                       'line_total=COALESCE(excluded.line_total,auto_closing.line_total),'
                       'line_margin=COALESCE(excluded.line_margin,auto_closing.line_margin) WHERE excluded.observed_utc>auto_closing.observed_utc',
                       (game_id, start, observed, line['book'], line['total'], line['margin']))

    def keep_roster(self, row):
        """One row per game and stage; a later attempt replaces it only with the official report it lacked."""
        with closing(self._connect()) as db, db:
            db.execute('INSERT INTO auto_rosters(game_id,stage,start_utc,observed_utc,official_code,official_report_utc,espn_code,players,margin_shift) '
                       'VALUES(:game_id,:stage,:start_utc,:observed_utc,:official_code,:official_report_utc,:espn_code,:players,:margin_shift) '
                       'ON CONFLICT(game_id,stage) DO UPDATE SET start_utc=excluded.start_utc,observed_utc=excluded.observed_utc,'
                       'official_code=excluded.official_code,official_report_utc=excluded.official_report_utc,espn_code=excluded.espn_code,'
                       "players=excluded.players,margin_shift=excluded.margin_shift WHERE auto_rosters.official_code!='READ' "
                       "AND (excluded.official_code='READ' OR auto_rosters.margin_shift IS NULL)", row)

    def rosters(self):
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute('SELECT * FROM auto_rosters ORDER BY start_utc,game_id,stage')]

    def rows(self):
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                'SELECT f.*,c.observed_utc closing_utc,c.line_total closing_total,c.line_margin closing_margin '
                'FROM auto_forecasts f LEFT JOIN auto_closing c USING(game_id) ORDER BY f.start_utc,f.game_id')]


def scoreboard_lines(receipt, now):
    """{game id: {book id: {book, total, margin}}} of games not started yet. ``margin`` is the home margin."""
    games = {}
    for quote in observe_espn(receipt, now_utc=now)['quotes']:
        p = quote['payload']
        line = games.setdefault(p['provider_fixture_id'], {}).setdefault(
            p['bookmaker_id'], dict(book=p['bookmaker_id'], total=None, margin=None))
        if p['market'] == 'TOTAL':
            line['total'] = p['line']
        else:
            line['margin'] = -p['line'] or 0.0
    return games


def team_names(document):
    return {str(e['id']): {t['homeAway']: str(t['team'].get('abbreviation') or t['team'].get('displayName') or t['team']['id'])[:40]
                           for t in e['competitions'][0]['competitors']} for e in document['events']}


def first_line(books):
    """The first book with both markets, else the first with one."""
    return next((b for b in books.values() if None not in (b['total'], b['margin'])), next(iter(books.values()), None))


def official_score(fetcher, game, now):
    """(home, away) from the production score function on the production history; nothing is archived."""
    from verified_analysis import project_scores
    from verified_history import nba_history
    year, games = season_of(game['day']) - 1, {}
    for team in (game['home'], game['away']):
        for row in nba_history(fetcher, team, year, now)[0]:
            if games.setdefault(row['canonical_id'], row) != row:
                raise ValueError('CONFLICTING_TEAM_HISTORY_SOURCES')
    prediction, _ = project_scores(list(games.values()), game['home'], game['away'], [], [], game['start'])
    return prediction['home'], prediction['away']


class AutoAnalysis:
    def __init__(self, store, notebook, fetcher, *, clock=time.time, pause=time.sleep, score=official_score,
                 busy=lambda: _USER_ANALYSES[0] > 0):
        self.store, self.notebook, self.clock, self.score = store, notebook, clock, score
        self._fetcher, self._pause, self._busy = fetcher, pause, busy
        self.refused_until = 0
        self.next_forecast, self.retry, self.closed_at = 0, {}, {}
        self.saved = {r['game_id']: r['book'] for r in notebook.rows()}
        self.last = dict(at=None, error=None)
        self.roster = None                         # hybrid_engine.roster_watch.RosterWatch, NBA only

    def wait(self, seconds=REQUEST_PAUSE_SECONDS):
        self._pause(seconds)
        for _ in range(YIELD_SECONDS):
            if not self._busy():
                break
            self._pause(1)

    def fetch(self, provider, url):
        """One request at a time, after any /analyze the user is waiting for. A refusal stops every request."""
        self.wait()
        receipt = self._fetcher(provider, url)
        if receipt.get('status') in REFUSALS:
            self.refused_until = int(self.clock()) + max(RETRY_SECONDS, receipt.get('retry_after_seconds') or 0)
        elif self.roster is not None and '/summary?event=' in url and receipt.get('status') == 'DOCUMENT_RECEIVED':
            self.roster.remember(receipt['document'])
        return receipt

    def _scoreboard(self, day, now):
        receipt = self.fetch('ESPN', SCOREBOARD.format(day.strftime('%Y%m%d')))
        if receipt.get('status') != 'DOCUMENT_RECEIVED':
            raise ValueError(str(receipt.get('status') or 'SOURCE_RECEIPT_INVALID'))
        return receipt, scoreboard_lines(receipt, max(now, receipt['ingested_at_utc']))

    def _boards(self, games, now):
        """{day: (receipt, {game id: {book id: line}})} for the days of these games."""
        return {day: self._scoreboard(day, now) for day in sorted({g['day'] for g in games})}

    def _names(self, game, receipt):
        return team_names(receipt['document'])[game['id']]

    def tick(self):
        """Closing lines that are due, then at most one new forecast."""
        now = int(self.clock())
        if now < self.refused_until:
            return None
        games = [g for g in self.store.schedule() if g['score'] is None and now < g['start'] <= now + LEAD_SECONDS]
        ending = [g for g in games if g['id'] in self.saved and g['start'] - now <= CLOSE_SECONDS
                  and now - self.closed_at.get(g['id'], 0) >= CLOSE_EVERY_SECONDS]
        waiting = [] if now < self.next_forecast else [
            g for g in games if g['id'] not in self.saved and g['start'] - now > LATEST_SECONDS
            and self.retry.get(g['id'], 0) <= now]
        absent = self.roster.due(games, self.saved, now) if self.roster is not None else []
        if not ending and not waiting and not absent:
            return None
        boards = self._boards(ending + waiting, now)
        for game in ending:
            receipt, lines = boards[game['day']]
            books = lines.get(game['id'], {})
            line = books.get(self.saved[game['id']]) if self.saved[game['id']] else first_line(books)
            if line and receipt['observed_at_utc'] < game['start']:
                self.notebook.close(game['id'], game['start'], receipt['observed_at_utc'], line)
            self.closed_at[game['id']] = now
        for game, stage in absent:
            self.roster.read(game, stage, self.store.schedule())
        self.next_forecast = now + IDLE_SECONDS if waiting else self.next_forecast
        for game in sorted(waiting, key=lambda g: (g['start'], g['id'])):
            receipt, lines = boards[game['day']]
            line = first_line(lines.get(game['id'], {}))
            try:
                rating = self.store.forecast(game['id'], game['start'], game['home'], game['away'], now)
            except ValueError:
                rating = None
            patient = game['start'] - now > WAIT_FOR_LINE_SECONDS
            if patient and (rating is None or line is None or None in (line['total'], line['margin'])):
                continue
            self.next_forecast = now + NEXT_GAME_SECONDS
            try:
                self._forecast(game, line or {}, rating or {}, self._names(game, receipt))
                if self.roster is not None:
                    self.roster.read(game, 'TAHMIN', self.store.schedule())
            except Exception:
                self.retry[game['id']] = now + RETRY_SECONDS      # the other games go first
                raise
            break
        return dict(closing=len(ending), waiting=len(waiting))

    def _forecast(self, game, line, rating, names):
        home, away = self.score(self.fetch, game, int(self.clock()))
        created = int(self.clock())
        if created >= game['start']:
            raise ValueError('AUTO_FORECAST_AFTER_START')
        from verified_analysis import MODEL_DIGEST
        self.notebook.add(dict(
            game_id=game['id'], day=game['day'].isoformat(), start_utc=game['start'], created_utc=created,
            home=game['home'], away=game['away'], home_name=names['home'], away_name=names['away'],
            model_digest=MODEL_DIGEST, model_home=home, model_away=away, rating_home=rating.get('home'),
            rating_away=rating.get('away'), book=line.get('book'), line_total=line.get('total'), line_margin=line.get('margin')))
        self.saved[game['id']] = line.get('book')

    def step(self):
        """One tick; a failure is kept for the report and never stops the loop."""
        try:
            done = self.tick()
            if done is not None:
                self.last = dict(at=int(self.clock()), error=None)
        except Exception as exc:
            code = str(exc) if isinstance(exc, ValueError) and str(exc).isascii() and str(exc).isupper() and len(str(exc)) < 80 else type(exc).__name__
            LOG.warning('auto analysis failed: %s', code)
            self.last = dict(at=int(self.clock()), error=code)
            # Ten minutes without forecasts after any failure; closing lines, one page each, are still tried
            # unless the source itself refused (``refused_until``: half an hour or longer, no request at all).
            self.next_forecast = max(self.next_forecast, int(self.clock()) + RETRY_SECONDS // 3)


async def run(app, fetcher=None):
    """Start once the güç modeli has read the results; then one step a minute."""
    if fetcher is None:
        from season_archive_collect import fetch_document as fetcher
    worker, europe = None, {}
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            store = app.bot_data.get('strength_store')
            if worker is None and store is not None:
                notebook = Notebook(archive_path())
                await asyncio.to_thread(notebook.prepare)
                worker = app.bot_data['auto_analysis'] = await asyncio.to_thread(AutoAnalysis, store, notebook, fetcher)
                # Kadro kaydı: the official injury report and ESPN's list. ZEYNAL_ROSTER_WATCH=0 turns it off.
                if os.getenv('ZEYNAL_ROSTER_WATCH', '1') != '0':
                    from hybrid_engine.roster_watch import RosterWatch
                    worker.roster = await asyncio.to_thread(RosterWatch, notebook, worker.fetch, worker.wait)
                from hybrid_engine.europe_auto import workers
                europe = app.bot_data['auto_europe'] = await asyncio.to_thread(workers, notebook, fetcher)
            for each in (worker, *europe.values()):
                if each is not None:
                    await asyncio.to_thread(each.step)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('auto analysis unavailable: %s', type(exc).__name__)
