"""Automatic notebook and reports for EuroLeague and EuroCup: same rules as the NBA, other sources."""
import ast
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.auto_analysis as aa
import hybrid_engine.auto_scorecard as ac
import hybrid_engine.europe_auto as ea
import hybrid_engine.europe_strength as es
from hybrid_engine import iddaa_bulletin as ib
import hybrid_engine.strength_scorecard as sc
from verified_analysis import MODEL_DIGEST

ROOT = Path(__file__).resolve().parents[1]
START = int(datetime(2027, 1, 7, 19, 30, tzinfo=timezone.utc).timestamp())
DAY = 86400
NAMES = dict(MAD='Real Madrid', OLY='Olympiacos Piraeus')


def row(code, i, start, home, away, score=None, phase='RS'):
    def side(club, n):
        quarters = [n - 60, 20, 20, 20] if n else [0] * 4
        return dict(club=dict(code=club, name=NAMES.get(club, club), abbreviatedName=club.title()), score=n or 0,
                    partials=dict({f'partials{q + 1}': v for q, v in enumerate(quarters)}, extraPeriods={}))
    points = score or (None, None)
    return dict(identifier=f'{code}2026_{i}', season=dict(code=f'{code}2026'), played=score is not None, gameStatus='Confirmed',
                utcDate=datetime.fromtimestamp(start, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), isNeutralVenue=False,
                phaseType=dict(code=phase), local=side(home, points[0]), road=side(away, points[1]))


def season(code='E', before=6, **last):
    rows = [row(code, i, START - (30 - 3 * i) * DAY, *(('MAD', 'OLY') if i % 2 else ('OLY', 'MAD')), (85, 78 + i)) for i in range(before)]
    return rows + [row(code, 50, START, 'MAD', 'OLY', **last)]


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Source:
    def __init__(self, rows):
        self.rows, self.urls, self.status = rows, [], 'DOCUMENT_RECEIVED'

    def __call__(self, provider, url):
        self.urls.append((provider, url))
        return dict(status=self.status, document=dict(total=len(self.rows), data=self.rows))


def line(total=160.5, margin=4.5):
    return {'E2026_50': {ea.BOOK: dict(book=ea.BOOK, total=total, margin=margin)}}


class WorkerTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.notebook = aa.Notebook(Path(tmp.name) / aa.FILE_NAME)
        self.notebook.prepare()
        self.clock, self.answer = Clock(START - 5 * 3600), line()

    def worker(self, rows=None, league='EUROLEAGUE', busy=lambda: False):
        self.source = Source(rows or season())

        def lines(bulletin, name, games, fetcher, clock):
            if isinstance(self.answer, Exception):
                raise self.answer
            self.asked = [g['id'] for g in games]
            return int(clock()), self.answer
        return ea.EuropeAnalysis(league, self.notebook, self.source, None, clock=self.clock, lines=lines, pause=lambda s: None,
                                 score=lambda fetcher, game, now: (88.0, 80.0), busy=busy)

    def test_forecast_once_then_the_last_line_before_the_start(self):
        w = self.worker()
        w.step()
        self.assertEqual(w.last, dict(at=self.clock.now, error=None))
        self.assertEqual(self.asked, ['E2026_50'])
        for left, number in ((800, 161.5), (300, 163.5), (-5, 170.5)):
            self.clock.now, self.answer = START - left, line(number, None)
            w.step()
        r, = self.notebook.rows()
        self.assertEqual((r['home_name'], r['away_name'], r['book'], r['line_total'], r['line_margin'], r['model_digest']),
                         ('Mad', 'Oly', 'IDDAA', 160.5, 4.5, MODEL_DIGEST))
        self.assertEqual((r['model_home'], r['closing_total'], r['closing_utc']), (88.0, 163.5, START - 300))
        self.assertIsNotNone(r['rating_home'])
        self.assertEqual(aa.league_of(r['game_id']), 'EUROLEAGUE')
        # one schedule request per half hour, no matter how often the loop comes by
        self.assertEqual(len(self.source.urls), 2)

    def test_an_empty_line_never_erases_the_last_number(self):
        w = self.worker()
        w.step()
        for left, answer in ((700, line(161.5, 5.5)), (400, line(162.5, None))):
            self.clock.now, self.answer = START - left, answer
            w.step()
        r, = self.notebook.rows()
        self.assertEqual((r['closing_total'], r['closing_margin']), (162.5, 5.5))

    def test_a_missing_line_is_waited_for_until_the_last_hour(self):
        w = self.worker()
        self.answer = {}
        w.step()
        self.assertEqual(self.notebook.rows(), [])
        self.clock.now = START - 3000
        w.step()
        r, = self.notebook.rows()
        self.assertEqual((r['book'], r['line_total']), (None, None))

    def test_a_broken_bulletin_is_reported_and_does_not_stop_the_forecast(self):
        w = self.worker()
        self.clock.now, self.answer = START - 3000, ib.SourceError('Kaynak yanıtı geçersiz')
        with self.assertLogs(ea.LOG, 'WARNING'):
            w.step()
        self.assertEqual(len(self.notebook.rows()), 1)
        self.assertIn('okunamadı: SourceError', ac.build_europe(w, 'EUROLEAGUE', self.clock.now))
        self.answer = line()
        self.clock.now = START - 800
        w.step()
        self.assertIsNone(w.line_error)
        self.assertEqual(self.notebook.rows()[0]['closing_total'], 160.5)

    def test_early_season_and_play_off_games_are_left_out(self):
        for rows in (season(before=5), season(phase='PO')):
            w = self.worker(rows)
            w.step()
            self.assertEqual((w.store.schedule(), self.notebook.rows()), ([], []))

    def test_a_failing_schedule_is_asked_again_after_ten_minutes(self):
        w = self.worker()
        self.source.status = 'SOURCE_HTTP_ERROR'
        for _ in range(5):
            with self.assertLogs(aa.LOG, 'WARNING'):
                w.step()
            self.clock.now += 60
        self.assertEqual(len(self.source.urls), 1)
        self.assertEqual(w.last['error'], 'STRENGTH_RESULTS_NOT_LOADED')
        self.source.status, self.clock.now = 'DOCUMENT_RECEIVED', self.clock.now + 600
        w.step()
        self.assertEqual(len(self.notebook.rows()), 1)

    def test_leagues_share_the_file_and_not_the_reports(self):
        cup = season('U')
        w = self.worker(cup, 'EUROCUP')
        self.answer = {'U2026_50': line()['E2026_50']}
        w.step()
        self.assertEqual(self.source.urls[0][1], es.CATALOG.format('U', 2026))
        league = self.worker()
        done = SimpleNamespace(current=lambda now: [dict(id='U2026_50', score=(90, 80))])
        self.assertIn('Kaydedilen maç: 0', ac.build_europe(league, 'EUROLEAGUE', START + 9000, done))
        text = ac.build_europe(w, 'EUROCUP', START + 9000, done)
        self.assertIn('OTOMATİK KARNE · EUROCUP', text)
        self.assertIn('Kaydedilen maç: 1 · biten: 1', text)
        self.assertIn('yalnızca sınanıyor', text)
        nba = SimpleNamespace(missing_days=lambda before: [], schedule=lambda: [])
        self.assertIn('Kaydedilen maç: 0', ac.build(w, nba, START + 9000))


class LineTests(TestCase):
    """The real bulletin functions on a synthetic bulletin."""
    CONFIG = {'2_114': dict(st=2, mt=2, mst=114, n='Toplam Sayı Alt/Üst (Uzt. Dahil) {0}'),
              '1_2': dict(st=2, mt=1, mst=2, n='Maç Sonucu (Uzt. Dahil)')}

    def read(self, title='Euroleague', **change):
        now = START - 3600
        code = ib.LEAGUES['EUROLEAGUE'][0]
        event = dict(dict(i=77, ci=code, sid=2, s=0, d=START, hn='Real Madrid', an='Olympiacos Piraeus', m=[
            dict(i=11, t=2, st=114, s=1, sov='161.5', o=[dict(n='Alt', odd=1.85), dict(n='Üst', odd=1.85)]),
            dict(i=12, t=1, st=2, s=1, o=[dict(n='1', odd=1.50), dict(n='2', odd=2.10)])]), **change)
        docs = {ib.COMPETITIONS: [dict(i=code, si='2', n=title)], ib.MARKETS: dict(m=self.CONFIG), ib.EVENTS: dict(isdiff=False, events=[event])}
        bulletin = SimpleNamespace(document=lambda url, lifetime, deadline: (now, docs[url], 'd' * 64))
        games = es.parse_catalog(dict(total=1, data=[row('E', 50, START, 'MAD', 'OLY')]), 2026)
        return ea.iddaa_lines(bulletin, 'EUROLEAGUE', games, lambda p, u: dict(status='SOURCE_HTTP_ERROR'), lambda: now)

    def test_an_exact_match_gives_the_line(self):
        self.assertEqual(self.read(), (START - 3600, {'E2026_50': {'IDDAA': dict(book='IDDAA', total=161.5, margin=None)}}))

    def test_another_game_time_league_or_a_live_game_gives_nothing(self):
        for change in (dict(hn='Real Betis'), dict(d=START + 900), dict(ci=1), dict(s=1), dict(hn='Olympiacos Piraeus', an='Real Madrid')):
            self.assertEqual(self.read(**change)[1], {})
        with self.assertRaisesRegex(ValueError, 'IDDAA_LEAGUE_IDENTITY_CONFLICT'):
            self.read(title='Başka Lig')


class StrengthCardTests(TestCase):
    def run_command(self, *args, **data):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data=data))
        with patch.dict('os.environ', {'ZEYNAL_RESULT_SETTLEMENT_USER_IDS': '42'}):
            asyncio.run(sc.telegram_command(update, context))
        return '\n'.join(c.args[0] for c in reply.await_args_list)

    def test_league_argument(self):
        ready = dict(accuracy_reports=SimpleNamespace(path='x'))
        with patch.object(sc, 'build_europe', lambda path, league: f'{path} {league}'):
            self.assertEqual(self.run_command('euroleague', **ready), 'x EUROLEAGUE')
        self.assertIn('Kullanım', self.run_command('WNBA', **ready))
        self.assertIn('hazır değil', self.run_command(**ready))

    def test_europe_report(self):
        game = dict(league='EUROCUP', fixture_id='f', model_digest='m', actual=(85, 80), final_with_ot=(85, 80), prediction=(80.0, 80.0),
                    first_archived_at_utc=START - 9, fixture_start_utc=START, provider_fixture_ids=['U2026_50'])
        reader = SimpleNamespace(read=lambda league: (dict(forecasts=[game]), {('EUROCUP', 'f', 'm'): dict(total=None, margin=None)}))
        rating = {'U2026_50': dict(home=84.0, away=80.0, day=es.utc_day(START))}
        with patch.object(sc.ms, 'ScorecardReader', lambda path: reader):
            text = sc.build_europe('x', 'EUROCUP', SimpleNamespace(forecasts=lambda: rating))

            def failed():
                raise ValueError('STRENGTH_RESULTS_NOT_LOADED')
            self.assertIn('okunamadı', sc.build_europe('x', 'EUROCUP', SimpleNamespace(forecasts=failed)))
        self.assertIn('GÜÇ KARNESİ · EUROCUP', text)
        self.assertIn('1 maç: mühürlü 5,00 · güç 1,00', text)
        self.assertIn('geçmiş ölçümü geçemedi', text)


class ContractTests(TestCase):
    def test_eurocup_seed_and_no_paid_or_archive_source(self):
        seed = es.load_seed('EUROCUP')
        self.assertEqual((seed['season'], len(seed['clubs'])), (2025, 86))
        source = (ROOT / 'hybrid_engine/europe_auto.py').read_text()
        names = {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)}
        self.assertFalse(names & {'hybrid_engine.provider_bridge', 'hybrid_engine.provider_access', 'live_analysis_ledger'})
        for word in ('the-odds-api', 'ODDS_API', 'send_message', 'reply_text', 'ProductionMarkets'):
            self.assertNotIn(word, source)
