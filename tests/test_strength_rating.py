"""Güç modeli (shadow): no look-ahead, no write, no effect on the sealed forecast."""
import ast
import asyncio
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.strength_rating as sr
import hybrid_engine.strength_scorecard as sc
from hybrid_engine.universal_premium_ui import present
from tests.test_archive_inventory import Base, payload_for
from tests.test_live_evaluation import quote
from tests.test_season_archive_audit import START

ROOT = Path(__file__).resolve().parents[1]
D0 = date(2026, 11, 2)


def game(i, day, home, away, score=(110, 110), neutral=False):
    return dict(id=str(i), day=D0 + timedelta(days=day), start=i, home=str(home), away=str(away), neutral=neutral, score=score)


def forecasts(games, **kw):
    return sr.replay(sr.fresh_state(), games, kw or None)[0]


class ReplayTests(TestCase):
    def test_a_result_reaches_only_later_days(self):
        games = [game(1, 0, 1, 2), game(2, 0, 1, 3), game(3, 1, 1, 4), game(4, 2, 1, 5)]
        changed = [dict(g, score=(160, 80)) if g['id'] == '3' else g for g in games]
        a, b = forecasts(games), forecasts(changed)
        for i in '123':
            self.assertEqual(a[i], b[i])
        self.assertGreater(b['4']['home'], a['4']['home'])
        self.assertEqual(a, forecasts(list(reversed(games))))

    def test_the_same_result_is_worth_more_against_a_stronger_opponent(self):
        base = [game(i, i * 2, 3, 5, (140, 100)) for i in range(1, 8)]        # 3 is strong, 5 is weak
        games = base + [game(50, 20, 1, 3), game(51, 20, 2, 5)]                # 1 draws with 3, 2 draws with 5
        f = forecasts(games + [game(60, 24, 1, 2, None, neutral=True)])['60']
        self.assertGreater(f['home'] - f['away'], 1)

    def test_home_court_and_back_to_back(self):
        f = forecasts([game(1, 0, 1, 2, None), game(2, 1, 1, 3, None), game(3, 5, 7, 8, None, neutral=True)])
        self.assertAlmostEqual(f['1']['home'] - f['1']['away'], sr.START_HOME)
        self.assertEqual(f['2']['back_to_back'], (True, False))
        self.assertAlmostEqual(f['2']['home'] - f['2']['away'], sr.START_HOME + sr.PARAMETERS['back_to_back'])
        self.assertAlmostEqual(f['3']['home'], f['3']['away'])

    def test_last_season_is_carried_in_part_and_uncertainty_shrinks_with_games(self):
        old = [dict(game(i, 0, 1, 2, (130, 100)), day=date(2026, 1, i)) for i in range(1, 20, 2)]
        f = forecasts(old + [game(50, 0, 1, 2, None, neutral=True)])
        same_season = forecasts(old + [dict(game(50, 0, 1, 2, None, neutral=True), day=date(2026, 1, 21))])
        self.assertGreater(f['50']['home'] - f['50']['away'], 1)
        self.assertLess(f['50']['home'] - f['50']['away'], same_season['50']['home'] - same_season['50']['away'])
        self.assertGreater(f['50']['margin_sd'], same_season['50']['margin_sd'])

    def test_win_probability(self):
        self.assertEqual(sr.win_probability(0, 13), 0.5)
        self.assertAlmostEqual(sr.win_probability(13, 13) + sr.win_probability(-13, 13), 1)
        self.assertAlmostEqual(sr.win_probability(13, 13), 0.8413, 4)


class SeedTests(TestCase):
    def test_the_shipped_seed_reproduces_the_measured_error(self):
        state, games, through = sr.load_seed()
        self.assertEqual((state['season'], state['day']), (2026, date(2026, 4, 12)))
        self.assertEqual((len(games), through, max(g['day'] for g in games)), (496, date(2026, 12, 30), through))
        self.assertEqual(len({g['id'] for g in games}), 496)
        self.assertTrue(all(sr.season_of(g['day']) == 2027 and sr.et_day(g['start']) == g['day'] for g in games))
        found = sr.replay(state, games)[0]
        margin = [abs(found[g['id']]['home'] - found[g['id']]['away'] - g['score'][0] + g['score'][1]) for g in games]
        total = [abs(found[g['id']]['home'] + found[g['id']]['away'] - sum(g['score'])) for g in games]
        self.assertAlmostEqual(sum(margin) / 496, EXPECTED_MARGIN, 2)
        self.assertAlmostEqual(sum(total) / 496, EXPECTED_TOTAL, 2)

    def test_a_seed_with_other_parameters_is_refused(self):
        with patch.dict(sr.PARAMETERS, team_drift=1.0), self.assertRaisesRegex(ValueError, 'STRENGTH_SEED_PARAMETERS_DIFFER'):
            sr.load_seed()


EXPECTED_MARGIN, EXPECTED_TOTAL = 11.2379, 14.2923


def event(i, start, home, away, score=None, *, state=None, kind='STD', season_type=2, periods=None):
    done = score is not None
    side = lambda name, team, n: dict(homeAway=name, team=dict(id=str(team)), score=str(n or 0), linescores=[
        dict(value=float(v), period=q + 1) for q, v in enumerate(periods or ([n - 75, 25, 25, 25] if done else []))])
    values = score or (None, None)
    return dict(id=str(i), season=dict(type=season_type), competitions=[dict(
        date=start.strftime('%Y-%m-%dT%H:%MZ'), type=dict(abbreviation=kind), neutralSite=False,
        status=dict(type=dict(completed=done, state=state or ('post' if done else 'pre'))),
        competitors=[side('home', home, values[0]), side('away', away, values[1])])])


def at(year, month, day, hour=0):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


class ScoreboardTests(TestCase):
    def test_regular_games_only_with_regulation_points_and_new_york_day(self):
        rows = sr.parse_scoreboard(dict(events=[
            event(1, at(2027, 1, 2), 8, 19, (110, 105)), event(2, at(2027, 1, 2), 1, 2, state='post'),       # postponed
            event(3, at(2027, 1, 2), 3, 4, kind='CC'), event(4, at(2027, 1, 2), 3, 4, season_type=3), event(5, at(2027, 1, 2), 5, 6)]))
        self.assertEqual([(r['id'], r['day'], r['score']) for r in rows],
                         [('1', date(2027, 1, 1), (110, 105)), ('5', date(2027, 1, 1), None)])
        overtime = event(1, at(2027, 1, 2), 8, 19, (110, 110), periods=[30, 25, 25, 20, 10])
        self.assertEqual(sr.parse_scoreboard(dict(events=[overtime]))[0]['score'], (100, 100))
        self.assertEqual([r['final'] for r in rows] + [sr.parse_scoreboard(dict(events=[overtime]))[0]['final']], [(110, 105), None, (110, 110)])

    def test_contradictory_rows_are_refused(self):
        for bad in (event(1, at(2027, 1, 2), 8, 8), event(1, at(2027, 1, 2), 8, 99),
                    event(1, at(2027, 1, 2), 8, 19, (110, 105), periods=[25, 25, 25, 25]),
                    event(1, at(2027, 1, 2), 8, 19, (110, 110), periods=[55, 55])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sr.parse_scoreboard(dict(events=[bad]))


NOW = at(2027, 1, 2, 18).timestamp()                                      # 2 January, 13:00 in New York


class Source:
    """Scoreboards by New York day; counts the requests."""
    def __init__(self, days, fail=()):
        self.days, self.fail, self.urls = days, fail, []

    def __call__(self, provider, url):
        self.urls.append(url)
        day = url.split('dates=')[1][:8]
        if day in self.fail:
            return dict(status='SOURCE_RATE_LIMITED', http_status=429)
        return dict(status='DOCUMENT_RECEIVED', document=dict(events=self.days.get(day, [])))


def days():
    return {'20261231': [event(900, at(2027, 1, 1), 8, 19, (120, 100))], '20270101': [event(901, at(2027, 1, 2), 8, 5, (110, 105))],
            '20270102': [event(902, at(2027, 1, 3), 8, 19)], '20270103': [event(903, at(2027, 1, 4), 8, 20)]}


class StoreTests(TestCase):
    def setUp(self):
        self.store, self.pause = sr.Store(), lambda seconds: None

    def forecast(self, i=902, start=at(2027, 1, 3), home='8', away='19'):
        return self.store.forecast(str(i), int(start.timestamp()), home, away, NOW)

    def test_days_after_the_seed_are_read_once_when_final(self):
        source = Source(days())
        with self.assertRaisesRegex(ValueError, 'STRENGTH_RESULTS_NOT_LOADED'):
            self.forecast()
        self.assertTrue(self.store.refresh(source, NOW, self.pause))
        self.assertEqual([u.split('dates=')[1][:8] for u in source.urls], ['20261231', '20270101', '20270102', '20270103'])
        found = self.forecast()
        self.assertEqual((found['back_to_back'], found['unfinished'], found['schedule_known']), ((True, False), 0, True))
        self.assertEqual(self.forecast(903, at(2027, 1, 4), away='20')['back_to_back'], (True, False))    # tonight's game counts
        source.urls.clear()
        self.store.refresh(source, NOW, self.pause)
        self.assertEqual([u.split('dates=')[1][:8] for u in source.urls], ['20270102', '20270103'])

    def test_a_failed_request_stops_the_round_and_gives_no_forecast(self):
        source = Source(days(), fail=('20270101',))
        self.assertFalse(self.store.refresh(source, NOW, self.pause))
        self.assertEqual((len(source.urls), self.store.error), (2, 'SOURCE_RATE_LIMITED'))
        with self.assertRaisesRegex(ValueError, 'STRENGTH_RESULTS_NOT_LOADED'):
            self.forecast()
        broken = days(); broken['20270101'][0]['competitions'][0]['competitors'][0]['score'] = '999'
        self.assertFalse(self.store.refresh(Source(broken), NOW, self.pause))
        self.assertEqual(self.store.error, 'STRENGTH_SCOREBOARD_INVALID_VALUEERROR')
        self.assertTrue(self.store.refresh(Source(days()), NOW, self.pause))
        self.assertIsNone(self.store.error)
        self.forecast()

    def test_a_new_result_changes_the_forecast_and_a_late_result_is_reported(self):
        late = days(); late['20270101'] = [event(901, at(2027, 1, 2), 8, 5)]
        self.store.refresh(Source(late), NOW, self.pause)
        before = self.forecast()
        self.assertEqual(before['unfinished'], 1)
        self.store.refresh(Source(days()), NOW, self.pause)
        after = self.forecast()
        self.assertEqual(after['unfinished'], 0)
        self.assertNotEqual(before['home'], after['home'])

    def test_fixture_identity_and_far_fixtures(self):
        self.store.refresh(Source(days()), NOW, self.pause)
        with self.assertRaisesRegex(ValueError, 'STRENGTH_FIXTURE_CONFLICT'):
            self.forecast(away='20')
        with self.assertRaisesRegex(ValueError, 'STRENGTH_FIXTURE_NOT_ON_SCOREBOARD'):
            self.forecast(999)
        self.assertFalse(self.forecast(999, at(2027, 1, 9))['schedule_known'])
        self.assertNotIn('999', self.store.forecasts())


def snapshot():
    return dict(league='NBA', provider_fixture_ids=['902'], fixture_start_utc=int(at(2027, 1, 3).timestamp()),
                home=dict(provider_id='8'), away=dict(provider_id='19'), prediction=dict(home=108.0, away=111.0),
                market_snapshot=[quote(line=213.5), quote(market='HOME_HANDICAP', line=-6.5, handicap_orientation_verified=True)])


class BlockTests(TestCase):
    def setUp(self):
        self.store = sr.Store()
        self.store.refresh(Source(days()), NOW, lambda seconds: None)

    def test_three_numbers_side_by_side_and_an_unchanged_snapshot(self):
        value = snapshot(); before = deepcopy(value)
        text = sr.block(self.store, value, NOW)
        self.assertEqual(value, before)
        self.assertIn('resmî tahmin değildir', text)
        self.assertRegex(text, r'Ev farkı · piyasa \+6,5 · güç [+−]\d+,\d · mühürlü model −3,0')
        self.assertRegex(text, r'Toplam · piyasa 213,5 · güç \d{3},\d \(uzatma payı dahil\) · mühürlü model 219,0')
        values = {}
        self.assertEqual(sr.block(self.store, value, NOW, values=values), text)
        self.assertIn(f"güç {sr._num(values['margin'], sign=True)} ·", text)
        self.assertIn('üst üste maç: ev sahibi', text)
        self.assertIn('sakatlıklar hesapta yok', text)

    def test_without_lines_without_results_and_for_other_leagues(self):
        text = sr.block(self.store, dict(snapshot(), market_snapshot=[]), NOW)
        self.assertNotIn('piyasa', text.replace('piyasa çizgisi yok', ''))
        self.assertIn('piyasa çizgisi yok', text)
        self.assertIn('henüz okunmadı', sr.block(sr.Store(), snapshot(), NOW))
        self.assertIsNone(sr.block(self.store, dict(snapshot(), league='EUROCUP'), NOW))
        self.assertIsNone(sr.block(None, snapshot(), NOW))

    def test_the_block_follows_the_five_cards_and_never_an_archived_one(self):
        from tests.test_api_basketball_diagnostic import PresentationTests as Sample
        report = dict(status='ANALYSIS_OK', html='x', snapshot=Sample.snapshot(None))
        plain = present(report, {}, 1)['html_parts']
        shown = present(dict(report, strength_block='⚖️ GÜÇ'), {}, 1)['html_parts']
        self.assertEqual('\n\n'.join(shown), '\n\n'.join(plain) + '\n\n⚖️ GÜÇ')
        archived = dict(report, status='ABSTAIN', archived_snapshot=True, strength_block='⚖️ GÜÇ')
        self.assertNotIn('GÜÇ', ''.join(present(archived, {}, 1)['html_parts']))


class AnalyzeTests(IsolatedAsyncioTestCase):
    async def deliver(self, store, result):
        from tests.test_second_source_shadow import load_main
        main, sent = load_main(), []

        async def analyze(*args):
            return deepcopy(result)
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data=dict(
            verified_analysis_service=SimpleNamespace(analyze=analyze), **({'strength_store': store} if store else {}))))
        message = SimpleNamespace(text='/analyze NBA 2027-01-03 Detroit Pistons vs Minnesota', reply_text=AsyncMock())
        with patch.object(main, 'reply_analysis', AsyncMock(side_effect=lambda u, c, report, s: sent.append(report))):
            await main.analyze_command(SimpleNamespace(message=message), ctx)
        return sent[0]

    async def test_the_forecast_is_delivered_unchanged_with_or_without_the_block(self):
        result = dict(status='ANALYSIS_OK', new_record=False, html='x', snapshot=snapshot())
        plain = await self.deliver(None, result)
        self.assertNotIn('strength_block', plain)
        with patch.object(sr, 'block', return_value='GÜÇ'):
            shown = await self.deliver(object(), result)
        self.assertEqual(shown, dict(plain, strength_block='GÜÇ'))
        def told(*args, values, **kwargs):
            values.update(margin=1.5, absence=None)
            return 'GÜÇ'
        with patch.object(sr, 'block', told):
            shown = await self.deliver(object(), result)
        self.assertEqual(shown, dict(plain, strength_block='GÜÇ', strength_values=dict(margin=1.5, absence=None)))
        with patch.object(sr, 'block', side_effect=RuntimeError('boom')):
            self.assertEqual(await self.deliver(object(), result), plain)
        refused = await self.deliver(object(), dict(status='ABSTAIN', html='Analiz kaydedilmedi.'))
        self.assertNotIn('strength_block', refused)

    async def test_the_loop_survives_failures_and_stops_when_cancelled(self):
        app, waits = SimpleNamespace(bot_data={}), []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 4:
                raise asyncio.CancelledError
        answers = iter([RuntimeError('boom'), False, True])

        def refresh(self, fetcher):
            value = next(answers)
            if isinstance(value, Exception):
                raise value
            return value
        with patch.object(sr.asyncio, 'sleep', sleep), patch.object(sr.Store, 'refresh', refresh), self.assertLogs(sr.LOG, 'WARNING'):
            with self.assertRaises(asyncio.CancelledError):
                await sr.run(app, fetcher=object())
        self.assertEqual(waits, [sr.START_DELAY_SECONDS, sr.RETRY_SECONDS, sr.RETRY_SECONDS, sr.POLL_SECONDS])
        self.assertIsInstance(app.bot_data['strength_store'], sr.Store)


def row(i, *, model=10, rating=5, actual=6, line=7, day=None):
    pair = lambda v: dict(total=200 + v, margin=v)
    return dict(fixture_id=f'g{i}', day=day or f'2027-01-{3 + i % 20:02d}', overtime=False, model=pair(model), rating=pair(rating),
                actual=pair(actual), line=pair(line) if line is not None else dict(total=None, margin=None))


class ScorecardTests(Base):
    def test_sections_and_the_minimum_sample(self):
        text = sc.render([row(i) for i in range(40)] + [row(99, day='2026-12-01', line=None)], 2)
        ahead, whole = text.split('Arşivdeki bütün maçlar')
        self.assertIn('(asıl sınav): 40 maç', ahead); self.assertIn(': 41 maç', whole)
        self.assertIn('mühürlü 4,00 · güç 1,00 · piyasa 1,00', ahead)
        self.assertIn('güç − mühürlü: -3,0 [-3,0 ile -3,0] → güç modeli daha yakın', ahead)
        self.assertIn('güç − piyasa: +0,0 [+0,0 ile +0,0] → ayırt edilemiyor', ahead)
        self.assertIn('Güç tahmini olmayan maç: 2', text)
        self.assertIn('hüküm yok', sc.render([row(i) for i in range(29)], 0))
        self.assertIn('0 maç', sc.render([], 0))

    def archive(self):
        self.settle()
        p = payload_for(self.games[1], 'c' * 64)
        p['prediction'].update(home=118, away=110)
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)

    def store(self, missing=()):
        from hybrid_engine import market_scorecard as ms
        report, notes = ms.ScorecardReader(self.path).read('NBA')
        rows = {r['fixture_id']: r for r in ms.rows_from(report, notes)}
        found = {str(f['provider_fixture_ids'][0]): dict(home=100.0, away=90.0, day=date.fromisoformat(rows[f['fixture_id']]['day']))
                 for f in report['forecasts'] if f['fixture_id'] in rows}
        return SimpleNamespace(forecasts=lambda: found, missing_days=lambda before: list(missing)), rows

    def test_the_real_archive_is_read_and_left_as_it_was(self):
        self.archive()
        store, rows = self.store()
        before = self.path.read_bytes()
        text = sc.build(self.path, store)
        games = sum(not r['overtime'] for r in rows.values())
        self.assertGreater(games, 0)
        self.assertIn(f'Arşivdeki bütün maçlar: {games} maç', text)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertIn('henüz okunmadı', sc.build(self.path, self.store(missing=['d'])[0]))

    def test_access(self):
        def run(user_id=42, env='42', **data):
            reply = AsyncMock()
            update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply), effective_user=SimpleNamespace(id=user_id))
            with patch.dict('os.environ', {'ZEYNAL_RESULT_SETTLEMENT_USER_IDS': env}):
                asyncio.run(sc.telegram_command(update, SimpleNamespace(application=SimpleNamespace(bot_data=data))))
            return '\n'.join(c.args[0] for c in reply.await_args_list)
        self.archive()
        ready = dict(accuracy_reports=SimpleNamespace(path=self.path), strength_store=self.store()[0])
        self.assertIn('kapalı', run(env='', **ready)); self.assertIn('yetkiniz yok', run(user_id=7, **ready))
        self.assertIn('hazır değil', run(accuracy_reports=ready['accuracy_reports']))
        self.assertIn('GÜÇ KARNESİ · NBA', run(**ready))
        with patch.object(sc, 'build', side_effect=ValueError('REPORT_READ_DEADLINE')), self.assertLogs(sc.LOG, 'WARNING'):
            self.assertIn('okunamadı (REPORT_READ_DEADLINE)', run(**ready))
        self.assertFalse(sc._RUNNING.locked())


class ContractTests(TestCase):
    def test_nothing_is_written_and_no_sealed_file_knows_the_rating(self):
        for name in ('strength_rating', 'strength_scorecard'):
            tree = ast.parse((ROOT / f'hybrid_engine/{name}.py').read_text())
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            self.assertFalse(names & {'commit', 'execute', 'connect', 'write_text', 'write_bytes', 'open', 'requests', 'environ'})
        for name in ('verified_analysis.py', 'verified_history.py', 'hybrid_engine/period_decision_layer.py', 'live_analysis_ledger.py'):
            self.assertNotIn('strength_', (ROOT / name).read_text())
