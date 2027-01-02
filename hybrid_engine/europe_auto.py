"""Otomatik analiz defteri for EuroLeague and EuroCup (shadow): the NBA notebook's rules on other sources.

Approval: FAZ ONAY — NBA işlerinin EuroLeague ve EuroCup karşılığı (02.01.2027). Everything of
hybrid_engine/auto_analysis.py applies: one row per game at most ten hours before the start, the last line
before the start, its own small file, nothing sealed or sent. Only the sources differ:

* Schedule, results and history: the official season catalog, one free request per league every half hour.
* Lines: the public İddaa bulletin, matched and read by the code of /analyze (exact start, official club
  names, a handicap only when the bulletin proves whose it is). No odds credit is used.
"""
import logging
import time

from hybrid_engine import europe_strength as es
from hybrid_engine.auto_analysis import LEAD_SECONDS, AutoAnalysis

LOG = logging.getLogger(__name__)
BOOK = 'IDDAA'
MIN_HISTORY = 6                                    # the production score function needs six games per club
SCHEDULE_SECONDS = 1800
SCHEDULE_RETRY_SECONDS = 600
LINE_RETRY_SECONDS = 300
BULLETIN_SECONDS = 10


def season_name(year):
    return f'{year}/{year + 1}'


class Schedule:
    """What AutoAnalysis needs of a results store: the regular-season games it can forecast."""

    def __init__(self, league, fetcher, clock=time.time):
        self.store = es.Store(fetcher, league, SCHEDULE_SECONDS, SCHEDULE_RETRY_SECONDS)
        self.clock = clock

    def schedule(self):
        now, played = self.clock(), {}
        games = self.store.current(now)
        season = es.season_of(es.utc_day(now))
        for g in games:
            if g['regular'] and g['score'] is not None and es.season_of(g['day']) == season:
                for side in ('home', 'away'):
                    played[g[side]] = played.get(g[side], 0) + 1
        return [g for g in games if g['regular'] and g['score'] is None
                and min(played.get(g['home'], 0), played.get(g['away'], 0)) >= MIN_HISTORY]

    def forecast(self, game_id, start, home, away, now):
        return self.store.forecast(game_id, start, home, away, now)


def official_score(league):
    """The production score function on the production history of one league; nothing is archived."""
    def score(fetcher, game, now):
        from season_archive_inventory import archive_catalog
        from verified_analysis import project_scores
        from verified_history import checked_fetch
        code, year = es.LEAGUES[league]['code'], es.season_of(game['day'])
        receipt = checked_fetch(fetcher, 'EUROLEAGUE_LIVE', es.CATALOG.format(code, year))
        catalog = archive_catalog(receipt['document'], provider='EUROLEAGUE_LIVE', season_start_year=year, competition_code=code,
                                  observed_at_utc=receipt['observed_at_utc'], ingested_at_utc=receipt['ingested_at_utc'],
                                  regular_season_filter=True)
        history = [g for g in catalog['payload']['fixtures'] if g['completed'] and g['periods'] is not None and g['start_ts_utc'] < now]
        prediction, _ = project_scores(history, game['home'], game['away'], [], [], game['start'])
        return prediction['home'], prediction['away']
    return score


def iddaa_lines(bulletin, league, games, fetcher, clock=time.time):
    """(time the bulletin was read, {game id: {BOOK: {book, total, margin}}}) for games found in the bulletin."""
    from hybrid_engine import iddaa_bulletin as ib
    from hybrid_engine.europe_market_identity import with_official_catalog
    from hybrid_engine.period_decision_layer import market_consensus
    from hybrid_engine.production_markets import iddaa_quotes
    deadline = time.monotonic() + BULLETIN_SECONDS
    code, title = ib.LEAGUES[league]
    _, competitions, _ = bulletin.document(ib.COMPETITIONS, 3600, deadline)
    if [r.get('n') for r in competitions if r.get('i') == code and r.get('si') == '2'] != [title]:
        raise ValueError('IDDAA_LEAGUE_IDENTITY_CONFLICT')
    _, config, _ = bulletin.document(ib.MARKETS, 3600, deadline)

    def board():
        stamp, value, pin = bulletin.document(ib.EVENTS, 45, time.monotonic() + BULLETIN_SECONDS)
        if value.get('isdiff') is not False or not isinstance(value['events'], list):
            raise ValueError('IDDAA_BULLETIN_INCOMPLETE')
        return stamp, [e for e in value['events'] if isinstance(e, dict) and e.get('ci') == code and e.get('sid') == 2
                       and e.get('s') == 0 and all(isinstance(e.get(k), str) and e[k] for k in ('hn', 'an'))], pin
    stamp, events, _ = board()
    starts = {e.get('d') for e in events}
    contexts = {}
    for g in games:
        if g['start'] in starts:
            contexts[g['id']] = with_official_catalog(dict(
                league=league, season=season_name(es.season_of(g['day'])), fixture_id=g['id'], fixture_start_utc=g['start'],
                home_team_id=g['home'], away_team_id=g['away'], home=dict(provider_id=g['home'], official_name=g['names']['home']),
                away=dict(provider_id=g['away'], official_name=g['names']['away'])), fetcher=fetcher, clock=clock)
    if contexts:
        stamp, events, pin = board()                # the club catalog may have taken a while
    lines = {}
    for game_id, ctx in contexts.items():
        found = [e for e in events if ib.matching(e, ctx)]
        if len(found) != 1:
            continue
        event = found[0]
        record = dict(platform='İddaa', league=league, url=ib.EVENTS, observed_at_utc=stamp, fixture_id=game_id, source_sha256=dict(events=pin),
                      events=[dict(id=event.get('i'), home=event['hn'], away=event['an'], start=event['d'],
                                   normalized_markets=ib.normalized_markets(ib.raw_market_rows(event, config['m']), config['m']))])
        target = {k: ctx[k] for k in ('league', 'season', 'fixture_id', 'fixture_start_utc', 'home_team_id', 'away_team_id')}
        try:
            market = market_consensus(iddaa_quotes(record, ctx, target, int(clock())))
        except ValueError:
            continue
        total, margin = market['market_total'], market['market_implied_home_margin']
        if total is not None or margin is not None:
            lines[game_id] = {BOOK: dict(book=BOOK, total=total, margin=margin)}
    return stamp, lines


class EuropeAnalysis(AutoAnalysis):
    def __init__(self, league, notebook, fetcher, bulletin, *, clock=time.time, lines=iddaa_lines, **options):
        self.league, self.bulletin, self.read_lines = league, bulletin, lines
        self.lines_after, self.line_error = 0, None
        options.setdefault('score', official_score(league))
        super().__init__(Schedule(league, self.fetch, clock), notebook, fetcher, clock=clock, **options)

    def _boards(self, games, now):
        """One bulletin for all games due. Without it forecasts go on; the failure is shown by /otomatik_karne."""
        stamp, lines = now, {}
        if now >= self.lines_after:
            try:
                self._wait()
                soon = [g for g in self.store.schedule() if now < g['start'] <= now + LEAD_SECONDS and g['id'] in {x['id'] for x in games}]
                stamp, lines = self.read_lines(self.bulletin, self.league, soon, self.fetch, self.clock)
                self.line_error = None
            except Exception as exc:
                self.lines_after = now + max(LINE_RETRY_SECONDS, int(getattr(exc, 'wait', 0) or 0))
                self.line_error = str(exc) if isinstance(exc, ValueError) and str(exc).isascii() and str(exc).isupper() else type(exc).__name__
                LOG.warning('europe bulletin unavailable: %s', self.line_error)
        return {day: (dict(observed_at_utc=stamp), lines) for day in {g['day'] for g in games}}

    def _names(self, game, receipt):
        return game['short']


def workers(notebook, fetcher):
    """One worker per league; they share one bulletin copy, separate from the one of /analyze."""
    from pathlib import Path
    from tempfile import mkdtemp
    from hybrid_engine.iddaa_bulletin import Bulletin
    bulletin = Bulletin(Path(mkdtemp(prefix='zeynal-auto-iddaa-')))
    return {league: EuropeAnalysis(league, notebook, fetcher, bulletin) for league in es.LEAGUES}
