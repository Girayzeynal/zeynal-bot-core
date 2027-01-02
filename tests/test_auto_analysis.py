"""Otomatik analiz defteri (shadow): same score as /analyze, no paid source, nothing in the archive."""
import ast
import asyncio
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from core.team_identity import digest
from hybrid_engine import auto_analysis as aa, auto_scorecard as ac
from hybrid_engine.strength_rating import et_day
from live_analysis_ledger import LiveAnalysisLedger
from tests.test_observed_markets import receipt as quoted
from tests.test_release_integration import nba_fetcher
from tests.test_season_archive_audit import NOW
from verified_analysis import MODEL_DIGEST, VerifiedAnalyzeService

ROOT = Path(__file__).resolve().parents[1]
START = NOW + 8 * 3600
GAME = str(quoted()['document']['events'][0]['id'])


class Store:
    """The güç modeli's schedule with one or more games that have not started."""
    def __init__(self, *starts, missing=()):
        self.games = [dict(id=GAME if i == 0 else f'40199{i}', day=et_day(s), start=s, home='1', away='2', neutral=False, score=None)
                      for i, s in enumerate(starts)]
        self.missing, self.loaded = list(missing), True

    def schedule(self):
        return deepcopy(self.games)

    def missing_days(self, before):
        return self.missing

    def forecast(self, *args):
        if not self.loaded:
            raise ValueError('STRENGTH_RESULTS_NOT_LOADED')
        return dict(home=112.0, away=104.0, unfinished=0)


class Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path, self.now, self.total, self.status, self.urls = Path(tmp.name) / aa.FILE_NAME, NOW, 210.5, None, []
        clock = patch('time.time', side_effect=lambda: self.now); clock.start(); self.addCleanup(clock.stop)
        self.store, self.scored = Store(START), []

    def source(self, provider, url):
        self.urls.append(url)
        if self.status:
            return dict(status=self.status)
        r = quoted(self.total)
        event = r['document']['events'][0]
        event['date'] = datetime.fromtimestamp(self.store.games[0]['start'], timezone.utc).isoformat()
        for i, game in enumerate(self.store.games[1:], 1):
            other = dict(deepcopy(event), id=f'40199{i}')
            other['competitions'][0]['id'] = other['id']
            r['document']['events'].append(other)
        r.update(source_url=url, observed_at_utc=self.now, ingested_at_utc=self.now, document_sha256=digest(r['document']))
        return r

    def worker(self, **kw):
        notebook = aa.Notebook(self.path); notebook.prepare()

        def score(fetch, game, now):
            self.scored.append(game['id'])
            return 115.0, 100.0
        return aa.AutoAnalysis(self.store, notebook, self.source, clock=lambda: self.now, **dict(dict(score=score, pause=lambda s: None), **kw))


class NotebookTests(Base):
    def test_one_forecast_then_the_last_line_before_the_start(self):
        w = self.worker()
        w.step()
        row = w.notebook.rows()[0]
        self.assertEqual((row['game_id'], row['model_home'], row['rating_home'], row['line_total'], row['line_margin'], row['closing_utc']),
                         (GAME, 115.0, 112.0, 210.5, 3.5, None))
        self.assertEqual((row['created_utc'], row['model_digest'], w.last['error']), (NOW, MODEL_DIGEST, None))
        requests = len(self.urls)
        for self.now in (NOW + 3600, START - 3600):                        # saved and no closing due: not one request
            w.step()
        self.assertEqual((len(self.urls), len(self.scored)), (requests, 1))
        for before, self.total in ((800, 212.5), (690, 213.5), (60, 214.5)):
            self.now = START - before
            w.step()
        self.now = START + 5
        w.step()
        row = w.notebook.rows()[0]
        self.assertEqual((row['closing_total'], row['closing_utc'], row['line_total']), (214.5, START - 60, 210.5))
        self.assertEqual(len(self.urls), requests + 3)

    def test_a_restart_repeats_nothing(self):
        self.worker().step()
        again = self.worker()
        self.now += 3600
        again.step()
        self.assertEqual(self.scored, [GAME])
        self.assertFalse(again.notebook.add(dict(again_row(again), model_home=1.0)))
        self.assertEqual(again.notebook.rows()[0]['model_home'], 115.0)

    def test_missing_line_or_rating_is_waited_for_until_the_last_hour(self):
        self.store.loaded = False
        w = self.worker()
        w.step()
        self.assertEqual(self.scored, [])
        self.now = START - aa.WAIT_FOR_LINE_SECONDS
        w.step()
        self.assertIsNone(w.notebook.rows()[0]['rating_home'])

    def test_outside_the_window_nothing_is_asked(self):
        w = self.worker()
        for self.now in (START - aa.LEAD_SECONDS - 1, START - aa.LATEST_SECONDS, START, START + 60):
            w.step()
        self.assertEqual((self.urls, self.scored), ([], []))

    def test_a_refused_source_is_left_alone_and_a_broken_game_does_not_block_the_next(self):
        self.status = 'SOURCE_RATE_LIMITED'
        w = self.worker()
        with self.assertLogs(aa.LOG, 'WARNING'):
            w.step()
        self.assertEqual(w.last['error'], 'SOURCE_RATE_LIMITED')
        self.now += aa.RETRY_SECONDS - 1; w.step()
        self.assertEqual(len(self.urls), 1)
        self.status, self.store = None, Store(START, START)
        tried = []

        def score(fetch, game, now):
            tried.append(game['id'])
            if game['id'] == GAME:
                raise ValueError('INSUFFICIENT_VERIFIED_HISTORY')
            return 1.0, 2.0
        w = self.worker(score=score)
        w.notebook.add = lambda row: None
        with self.assertLogs(aa.LOG, 'WARNING'):
            w.step()
        self.assertEqual(w.last['error'], 'INSUFFICIENT_VERIFIED_HISTORY')
        self.now += aa.RETRY_SECONDS // 3
        w.step()
        self.assertEqual(tried, [GAME, '401991'])

    def test_closing_lines_stop_on_a_refusal_but_not_on_a_broken_connection(self):
        w = self.worker(); w.step()
        for self.status, requests in (('SOURCE_NETWORK_ERROR', 3), ('SOURCE_RATE_LIMITED', 1)):
            self.urls.clear()
            for self.now in (START - 800, START - 740, START - 680):
                with self.assertLogs(aa.LOG, 'WARNING') if not w.refused_until else self.subTest():
                    w.step()
            self.assertEqual(len(self.urls), requests)

    def test_a_running_analyze_goes_first_but_not_for_ever(self):
        waits, running = [], [True, True, False]
        w = self.worker(pause=waits.append, busy=lambda: running.pop(0) if running else False)
        w.step()
        self.assertEqual(waits[:3], [aa.REQUEST_PAUSE_SECONDS, 1, 1]); self.assertEqual(len(w.notebook.rows()), 1)
        waits.clear()
        self.worker(pause=waits.append, busy=lambda: True).fetch('ESPN', 'u')
        self.assertEqual(sum(waits), aa.YIELD_SECONDS + aa.REQUEST_PAUSE_SECONDS)

    def test_the_file_itself_refuses_numbers_from_after_the_start(self):
        w = self.worker(); w.step()
        row = again_row(w)
        with self.assertRaises(sqlite3.IntegrityError):
            w.notebook.add(dict(row, game_id='x', created_utc=row['start_utc']))
        with self.assertRaises(sqlite3.IntegrityError):
            w.notebook.close(GAME, START, START, dict(book='b', total=1.0, margin=1.0))

    def test_the_closing_line_stays_with_the_same_bookmaker(self):
        w = self.worker(); w.step()
        w.saved[GAME] = 'another-book'
        self.now = START - 300
        w.step()
        self.assertIsNone(w.notebook.rows()[0]['closing_utc'])


def again_row(worker):
    return {k: v for k, v in worker.notebook.rows()[0].items() if not k.startswith('closing_')}


class SameModelTests(IsolatedAsyncioTestCase):
    async def test_the_number_is_the_one_analyze_seals_and_no_paid_source_is_asked(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            ledger, fetch = LiveAnalysisLedger(Path(tmp) / 'ledger.sqlite'), nba_fetcher()
            sealed = (await VerifiedAnalyzeService(ledger, fetch).analyze('NBA', '2026-11-11', 'SH', 'Synthetic Bears'))['snapshot']
            game = dict(id=sealed['provider_fixture_ids'][0], day=et_day(sealed['fixture_start_utc']), start=sealed['fixture_start_utc'],
                        home=sealed['home']['provider_id'], away=sealed['away']['provider_id'])
            fetch.reset_mock()
            with patch('hybrid_engine.provider_access.shared_provider_access', side_effect=AssertionError('NO PAID SOURCE')):
                home, away = aa.official_score(fetch, game, NOW)
            self.assertEqual((home, away), (sealed['prediction']['home'], sealed['prediction']['away']))
            self.assertEqual({c.args[0] for c in fetch.call_args_list}, {'ESPN'})

    async def test_the_loop_waits_for_the_rating_and_survives_failures(self):
        with TemporaryDirectory() as tmp:
            app, waits, steps = SimpleNamespace(bot_data={}), [], []

            async def sleep(seconds):
                waits.append(seconds)
                if len(waits) == 2:
                    app.bot_data['strength_store'] = Store(START)
                if len(waits) == 5:
                    raise asyncio.CancelledError
            with patch.object(aa.asyncio, 'sleep', sleep), patch.object(aa.AutoAnalysis, 'step', lambda self: steps.append(1)), \
                    patch.dict('os.environ', PREDICTION_LEDGER_DB=str(Path(tmp) / 'missing' / 'ledger.sqlite')), self.assertLogs(aa.LOG, 'WARNING'):
                with self.assertRaises(asyncio.CancelledError):
                    await aa.run(app, fetcher=object())
            self.assertEqual(steps, [])
            app, waits = SimpleNamespace(bot_data={}), []
            with patch.object(aa.asyncio, 'sleep', sleep), patch.object(aa.AutoAnalysis, 'step', lambda self: steps.append(1)), \
                    patch.dict('os.environ', PREDICTION_LEDGER_DB=str(Path(tmp) / 'ledger.sqlite')):
                with self.assertRaises(asyncio.CancelledError):
                    await aa.run(app, fetcher=object())
            self.assertEqual(len(steps), 9)                  # three rounds of NBA, EuroLeague and EuroCup
            self.assertEqual(set(app.bot_data['auto_europe']), {'EUROLEAGUE', 'EUROCUP'})
            self.assertEqual([p.name for p in Path(tmp).iterdir()], [aa.FILE_NAME])


def stored(i, *, model=(115, 100), rating=(110, 100), first=(210.5, 3.5), last=(211.5, 5.5), digest_=MODEL_DIGEST, start=None):
    day = date(2027, 1, 3 + i % 20)
    return dict(game_id=f'g{i}', day=day.isoformat(), start_utc=start or NOW - 9999, created_utc=NOW - 99999, home_name='UTA', away_name='BOS',
                home='1', away='2', model_digest=digest_, model_home=model[0], model_away=model[1], rating_home=rating and rating[0],
                rating_away=rating and rating[1], book='b', line_total=first[0], line_margin=first[1],
                closing_utc=last and NOW - 10000, closing_total=last and last[0], closing_margin=last and last[1])


class ScorecardTests(TestCase):
    def report(self, rows, scores, last=None):
        joined = ac.joined(rows, [dict(id=k, score=v) for k, v in scores.items()], MODEL_DIGEST)
        return ac.render(joined, len(rows) - len(joined), NOW, last)

    def test_errors_and_movement(self):
        text = self.report([stored(i) for i in range(40)], {f'g{i}': (108, 102) for i in range(40)})
        total, margin = text.split('HANDİKAP')
        # result 210 / +6: official 215 / +15, rating 210 / +10, first 210.5 / +3.5, last 211.5 / +5.5
        self.assertIn('40 maç: resmî 5,00 · güç 0,00 · ilk çizgi 0,50 · son çizgi 1,50', total)
        self.assertIn('40 maç: resmî 9,00 · güç 4,00 · ilk çizgi 2,50 · son çizgi 0,50', margin)
        self.assertIn('güç modeli (40 maç): modele doğru 40, tersine 0; ortalama +2,00 [+2,00 ile +2,00] → çizgi modele doğru kayıyor', margin)
        self.assertIn('güç modeli (40 maç): modele doğru 40', total)       # 210 + overtime 1.27 is above 210.5
        away = self.report([stored(i, last=(209.5, 1.5)) for i in range(40)], {})
        self.assertIn('tersine 40; ortalama -2,00 [-2,00 ile -2,00] → çizgi modelden uzaklaşıyor', away)
        self.assertIn('hüküm yok', self.report([stored(i) for i in range(29)], {}))

    def test_overtime_other_versions_gaps_and_upcoming_games(self):
        rows = [stored(0), stored(1), stored(2, last=None), stored(3, digest_='x' * 64), stored(4, rating=None, first=(None, None), last=None, start=NOW + 3600)]
        text = self.report(rows, {'g0': (100, 100), 'g1': (108, 102), 'g2': (108, 102)}, dict(at=NOW, error='SOURCE_RATE_LIMITED'))
        self.assertIn('Kaydedilen maç: 4 · biten: 3 · son çizgisi yakalanan: 2/3', text)
        self.assertIn('hesaba katılmayan: 1 maç', text); self.assertIn('HATA: SOURCE_RATE_LIMITED', text)
        self.assertIn('Ortalama hata, 1 maç', text)
        self.assertIn('UTA–BOS: çizgi ? / ? · resmî +15,0 / 215,0 · güç ? / ?', text)
        empty = self.report([], {})
        self.assertIn('tek başına kâr kanıtı değildir', empty); self.assertIn('Henüz kayıt yok', empty); self.assertIn('0/0', empty)

    def test_command(self):
        def run(**data):
            reply = AsyncMock()
            update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=42))
            with patch.dict('os.environ', {'ZEYNAL_RESULT_SETTLEMENT_USER_IDS': '42'}):
                asyncio.run(ac.telegram_command(update, SimpleNamespace(application=SimpleNamespace(bot_data=data))))
            return '\n'.join(c.args[0] for c in reply.await_args_list)
        worker = SimpleNamespace(notebook=SimpleNamespace(rows=lambda: [stored(1)]), last=dict(at=None, error=None))
        self.assertIn('hazır değil', run(strength_store=Store()))
        self.assertIn('OTOMATİK KARNE · NBA', run(auto_analysis=worker, strength_store=Store()))
        self.assertIn('henüz okunmadı', run(auto_analysis=worker, strength_store=Store(missing=['d'])))


class AnalyzeFlagTests(IsolatedAsyncioTestCase):
    async def test_the_flag_is_up_only_while_analyze_runs(self):
        from tests.test_second_source_shadow import load_main
        main, seen = load_main(), []
        worker = aa.AutoAnalysis(None, SimpleNamespace(rows=lambda: []), None)

        async def analyze(update, context, track):
            seen.append(worker._busy())
            raise RuntimeError('boom')
        with patch.object(main, '_analyze', analyze), self.assertRaises(RuntimeError):
            await main.analyze_command(None, SimpleNamespace(application=SimpleNamespace(bot_data={})))
        self.assertEqual((seen, worker._busy()), ([True], False))


class ContractTests(TestCase):
    def test_no_archive_no_paid_source_no_message(self):
        source = (ROOT / 'hybrid_engine/auto_analysis.py').read_text()
        imported = {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(imported, {'contextlib', 'pathlib', 'hybrid_engine.observed_markets', 'hybrid_engine.strength_rating',
                                    'verified_analysis', 'verified_history', 'season_archive_collect', 'hybrid_engine.europe_auto', 'hybrid_engine.roster_watch'})
        for word in ('send_message', 'reply_text', 'live_analysis', 'DELETE', 'DROP'):
            self.assertNotIn(word, source)
