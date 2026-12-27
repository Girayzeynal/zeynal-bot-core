"""Second-source shadow comparison (ESPN vs balldontlie), stage 1: memory only.

The balldontlie side is a real response (tests/fixtures/balldontlie_games_20261220_23_26.json,
games of 2026-12-20, 23 and 26). The ESPN side is built in ESPN's summary shape from the same
games, with ESPN's own abbreviations (GS, NO, NY, SA, UTAH, WSH) in the team directory.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from hybrid_engine import second_source_shadow as shadow
from hybrid_engine.universal_premium_ui import present

FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'balldontlie_games_20261220_23_26.json').read_text())
ESPN_ABBREVIATION = {'GSW': 'GS', 'NOP': 'NO', 'NYK': 'NY', 'SAS': 'SA', 'UTA': 'UTAH', 'WAS': 'WSH'}
SUMMARY = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event='
DIRECTORY = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams?limit=100'
CUTOFF = int(datetime(2026, 12, 27, 5, tzinfo=timezone.utc).timestamp())


def espn_id(code):
    return str(100 + shadow.BDL_TEAMS[code][0])


def espn_event(game):
    return str(401900000 + game['id'] % 100000)


def game(home, away, date):
    return next(g for g in FIXTURE['data'] if g['home_team']['abbreviation'] == home and
                g['visitor_team']['abbreviation'] == away and g['date'] == date)


def directory():
    return {'sports': [{'leagues': [{'slug': 'nba', 'teams': [
        {'team': {'id': espn_id(code), 'displayName': name, 'abbreviation': ESPN_ABBREVIATION.get(code, code)}}
        for code, (_, name) in shadow.BDL_TEAMS.items()]}]}]}


def summary(g, change=None):
    """ESPN summary shape for a balldontlie game; change(doc) may alter it."""
    def side(prefix, home_away):
        periods = [g[f'{prefix}_q{i}'] for i in range(1, 5)] + [g[f'{prefix}_ot{i}'] for i in range(1, 4)
                                                                 if g.get(f'{prefix}_ot{i}') is not None]
        return {'homeAway': home_away, 'team': {'id': espn_id(g[f'{prefix}_team']['abbreviation'])},
                'score': str(g[f'{prefix}_team_score']), 'linescores': [{'displayValue': str(p)} for p in periods]}
    start = g['datetime'][:16] + 'Z'
    doc = {'header': {'id': espn_event(g), 'season': {'year': 2027, 'type': 2}, 'competitions': [{
        'id': espn_event(g), 'date': start, 'status': {'type': {'completed': True, 'state': 'post', 'name': 'STATUS_FINAL'}},
        'competitors': [side('home', 'home'), side('visitor', 'away')]}]}}
    if change:
        change(doc)
    return doc


def received(document):
    return {'status': 'DOCUMENT_RECEIVED', 'document': document}


def load(*games, changes=None):
    shadow.capture('ESPN', DIRECTORY, received(directory()))
    for g in games:
        shadow.capture('ESPN', SUMMARY + espn_event(g), received(summary(g, (changes or {}).get(g['id']))))


def snapshot(home, away, home_games, away_games):
    return {'league': 'NBA', 'season': '2026/2027', 'prediction_generated_at_utc': CUTOFF,
            'home': {'provider_id': espn_id(home)}, 'away': {'provider_id': espn_id(away)},
            'history': {'home': {'provider_game_ids': [[espn_event(g)] for g in home_games]},
                        'away': {'provider_game_ids': [[espn_event(g)] for g in away_games]}}}


class FakeApi:
    """Answers like balldontlie: filters the real response by team_ids[] and the date range."""
    def __init__(self, data=None, status=200, raw=None, meta=None, delay=0.0, error=None):
        self.data, self.status, self.raw, self.meta, self.delay, self.error = data, status, raw, meta, delay, error
        self.calls = []

    def __call__(self, url, key):
        self.calls.append((url, key))
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        if self.raw is not None or self.status != 200:
            return self.status, self.raw
        query = parse_qs(urlsplit(url).query)
        teams = {int(t) for t in query['team_ids[]']}
        rows = [g for g in (self.data if self.data is not None else FIXTURE['data'])
                if {g['home_team']['id'], g['visitor_team']['id']} & teams and
                query['start_date'][0] <= g['date'] <= query['end_date'][0]]
        return 200, json.dumps({'data': rows, 'meta': self.meta or {'per_page': 100}}).encode()


class Reset(TestCase):
    def setUp(self):
        with shadow._lock:
            shadow._games.clear(); shadow._teams.clear(); shadow._counts.clear()
        clock = patch('time.time', return_value=CUTOFF + 60); clock.start(); self.addCleanup(clock.stop)

    def run_compare(self, snap, api=None, key='SYNTHETIC_KEY'):
        self.api = api or FakeApi()
        return shadow.compare(snap, getter=self.api, api_key=key)


# DET at home against CHI: DET used 3 games, CHI used 2, the 26 Dec game is shared.
DET = [game('BOS', 'DET', '2026-12-20'), game('ATL', 'DET', '2026-12-23'), game('CHI', 'DET', '2026-12-26')]
CHI = [game('MIA', 'CHI', '2026-12-23'), game('CHI', 'DET', '2026-12-26')]
BOS = [game('BOS', 'DET', '2026-12-20'), game('BOS', 'POR', '2026-12-23')]          # 23 Dec went to overtime
POR = [game('BOS', 'POR', '2026-12-23'), game('WAS', 'POR', '2026-12-26')]


class MatchingTests(Reset):
    def test_every_team_maps_through_espn_name_and_abbreviation(self):
        load()
        for code in shadow.BDL_TEAMS:
            with self.subTest(code=code):
                self.assertEqual(shadow.team_code(espn_id(code)), code)

    def test_a_name_or_abbreviation_that_does_not_match_is_not_mapped(self):
        doc = directory()
        teams = doc['sports'][0]['leagues'][0]['teams']
        teams[0]['team']['displayName'] = 'Atlanta Flames'                   # wrong name, right code
        teams[1]['team']['abbreviation'] = 'BRK'                             # unknown abbreviation
        shadow.capture('ESPN', DIRECTORY, received(doc))
        self.assertIsNone(shadow.team_code(teams[0]['team']['id']))
        self.assertIsNone(shadow.team_code(teams[1]['team']['id']))
        self.assertIsNone(shadow.team_code('999'))

    def test_the_same_games_agree(self):
        load(*DET, *CHI)
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI))
        self.assertEqual(result['label'], 'TWO_PIPELINES_AGREE', result)
        self.assertEqual((result['expected'], result['matched'], result['agreed'], result['overtime']), (4, 4, 4, 0))
        self.assertEqual(len(self.api.calls), 1)
        query = parse_qs(urlsplit(self.api.calls[0][0]).query)
        self.assertEqual(sorted(query['team_ids[]']), ['5', '9'])
        self.assertEqual((query['seasons[]'], query['start_date'], query['end_date'], query['per_page']),
                         (['2026'], ['2026-12-19'], ['2026-12-27'], ['100']))

    def test_a_fixture_team_that_cannot_be_mapped_sends_no_request(self):
        load(*DET, *CHI)
        snap = snapshot('DET', 'CHI', DET, CHI)
        snap['home']['provider_id'] = 'unknown'
        result = self.run_compare(snap)
        self.assertEqual(result['label'], 'FIXTURE_NOT_VERIFIED')
        self.assertIn(('FIXTURE_TEAM_NOT_MAPPED', None), result['fixture_issues'])
        self.assertEqual(self.api.calls, [])

    def test_a_missing_espn_record_or_second_source_game_is_not_verified(self):
        load(*DET[1:], *CHI)                                                  # 20 Dec summary never captured
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI))
        self.assertEqual(result['label'], 'FIXTURE_NOT_VERIFIED')
        self.assertIn(('ESPN_RECORD_MISSING', espn_event(DET[0])), result['fixture_issues'])
        load(*DET, *CHI)
        without = [g for g in FIXTURE['data'] if g['id'] != DET[1]['id']]
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI), FakeApi(without))
        self.assertIn(('SECOND_SOURCE_GAME_MISSING', espn_event(DET[1])), result['fixture_issues'])
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI), FakeApi(without, meta={'next_cursor': 7, 'per_page': 100}))
        self.assertIn(('PAGE_LIMIT', espn_event(DET[1])), result['fixture_issues'])

    def test_the_two_game_sets_must_be_the_same(self):
        # ESPN's DET list leaves out the 23 Dec game the second source counts (e.g. an NBA Cup
        # knockout game counted differently): the sets differ.
        load(*DET, *CHI)
        result = self.run_compare(snapshot('DET', 'CHI', [DET[0], DET[2]], CHI))
        self.assertEqual(result['label'], 'FIXTURE_NOT_VERIFIED', result)
        self.assertIn(('GAME_SET_DIFFERS', 'DET'), result['fixture_issues'])

    def test_unfinished_games_are_never_compared(self):
        live = game('LAC', 'MEM', '2026-12-26')                               # 2nd quarter in the response
        self.assertEqual(live['status'], '2nd Qtr')
        load(live, *POR)
        result = self.run_compare(snapshot('MEM', 'POR', [live], POR))
        self.assertIn(('SECOND_SOURCE_GAME_MISSING', espn_event(live)), result['fixture_issues'])


class ScoreTests(Reset):
    def test_a_quarter_difference_is_a_conflict_with_both_values(self):
        def change(doc):
            doc['header']['competitions'][0]['competitors'][0]['linescores'][2] = {'displayValue': '29'}
        load(*DET, *CHI, changes={DET[0]['id']: change})
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI))
        self.assertEqual(result['label'], 'TWO_PIPELINES_CONFLICT')
        self.assertEqual(result['conflicts'][0], dict(event_id=espn_event(DET[0]), home='BOS', away='DET', date='2026-12-20',
                                                      side='home', period='3. çeyrek', espn=29, second=26))
        line = shadow.render(result)
        self.assertIn('2026-12-20 BOS–DET 3. çeyrek ev: ESPN 29 / balldontlie 26', line)

    def test_a_conflict_outranks_a_fixture_problem(self):
        def change(doc):
            doc['header']['competitions'][0]['competitors'][1]['score'] = '116'
        load(*DET[1:], *CHI, changes={DET[2]['id']: change})                   # one record missing, one differs
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI))
        self.assertTrue(result['fixture_issues'])
        self.assertEqual(result['label'], 'TWO_PIPELINES_CONFLICT')

    def test_overtime_is_compared_but_never_counted_as_agreement(self):
        load(*BOS, *POR)
        result = self.run_compare(snapshot('BOS', 'POR', BOS, POR))
        self.assertEqual(result['label'], 'TWO_PIPELINES_AGREE', result)
        self.assertEqual((result['expected'], result['matched'], result['agreed'], result['overtime']), (3, 3, 2, 1))
        self.assertIn('uzatmalı 1 maç başarıya katılmadı', shadow.render(result))

    def test_an_overtime_difference_is_a_conflict(self):
        def change(doc):
            doc['header']['competitions'][0]['competitors'][0]['linescores'][4] = {'displayValue': '16'}
        load(*BOS, *POR, changes={BOS[1]['id']: change})
        result = self.run_compare(snapshot('BOS', 'POR', BOS, POR))
        self.assertEqual(result['label'], 'TWO_PIPELINES_CONFLICT')
        self.assertIn(dict(event_id=espn_event(BOS[1]), home='BOS', away='POR', date='2026-12-23', side='home',
                           period='1. uzatma', espn=16, second=17), result['conflicts'])

    def test_agreement_needs_every_expected_game_matched_even_without_a_recorded_issue(self):
        # Every unmatched game records an issue today; this guard keeps AGREE closed if one ever does not.
        result = shadow._finish(dict(label=None, reason=None, expected=4, matched=3, agreed=3, overtime=0,
                                     conflicts=[], fixture_issues=[]))
        self.assertEqual(result['label'], 'FIXTURE_NOT_VERIFIED')

    def test_overtime_alone_is_never_agreement(self):
        ot = BOS[1]
        load(ot)
        result = self.run_compare(snapshot('BOS', 'POR', [ot], [ot]))
        self.assertEqual(result['label'], 'FIXTURE_NOT_VERIFIED')
        self.assertIn(('NO_REGULATION_GAME_COMPARED', None), result['fixture_issues'])


class RequestTests(Reset):
    def check_unavailable(self, api, reason):
        load(*DET, *CHI)
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI), api)
        self.assertEqual((result['label'], result['reason']), ('SECOND_SOURCE_UNAVAILABLE', reason))
        self.assertEqual(len(api.calls), 1)                                   # one attempt, no retry

    def test_failures_are_unavailable_and_never_retried(self):
        for api, reason in [(FakeApi(status=401), 'HTTP_401'), (FakeApi(status=403), 'HTTP_403'),
                            (FakeApi(status=429), 'HTTP_429'), (FakeApi(status=500), 'HTTP_500'),
                            (FakeApi(raw=b'{not json'), 'INVALID_JSON'),
                            (FakeApi(error=OSError('reset')), 'NETWORK_ERROR'),
                            (FakeApi(raw=b'{"rows": []}'), 'UNEXPECTED_SHAPE')]:
            with self.subTest(reason=reason):
                self.check_unavailable(api, reason)

    def test_an_oversized_body_is_unavailable(self):
        self.check_unavailable(_Oversized(), 'BODY_TOO_LARGE')

    def test_the_request_has_a_hard_three_second_limit(self):
        self.assertEqual(shadow.REQUEST_LIMIT_SECONDS, 3.0)
        load(*DET, *CHI)
        api = FakeApi(delay=5.0)
        start = _real_monotonic()
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI), api)
        elapsed = _real_monotonic() - start
        self.assertEqual((result['label'], result['reason']), ('SECOND_SOURCE_UNAVAILABLE', 'TIMEOUT'))
        self.assertLess(elapsed, 3.6)
        self.assertGreaterEqual(elapsed, 2.9)

    def test_no_key_means_no_request(self):
        load(*DET, *CHI)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('BALLDONTLIE_API_KEY', None)
            api = FakeApi()
            result = shadow.compare(snapshot('DET', 'CHI', DET, CHI), getter=api)
        self.assertEqual((result['label'], result['reason']), ('SECOND_SOURCE_UNAVAILABLE', 'KEY_NOT_CONFIGURED'))
        self.assertEqual(api.calls, [])

    def test_the_key_is_sent_only_in_the_authorization_header_and_never_shown(self):
        load(*DET, *CHI)
        api = FakeApi()
        result = shadow.compare(snapshot('DET', 'CHI', DET, CHI), getter=api, api_key='SECRET_KEY_123')
        url, key = api.calls[0]
        self.assertEqual(key, 'SECRET_KEY_123')
        self.assertNotIn('SECRET_KEY_123', url)
        self.assertNotIn('SECRET_KEY_123', shadow.render(result))


_real_monotonic = time.monotonic


class _Oversized(FakeApi):
    def __call__(self, url, key):
        self.calls.append((url, key))
        return 200, None                                                       # _http_get returns None past 2 MB


class SafetyTests(Reset):
    def test_never_raises_and_ignores_other_leagues(self):
        for snap in (None, {}, {'league': 'EUROLEAGUE'}, {'league': 'NBA'}, {'league': 'NBA', 'history': 'x'}):
            with self.subTest(snap=snap):
                self.assertIsNone(shadow.compare(snap, getter=FakeApi(), api_key='k'))
        broken = {'league': 'NBA', 'history': {'home': {'provider_game_ids': [['1']]}}, 'home': 5}
        result = shadow.compare(broken, getter=FakeApi(), api_key='k')
        self.assertIn(result['label'], shadow.LABELS)
        self.assertIsNone(shadow.shadow_line({'league': 'EUROLEAGUE'}))

    def test_the_snapshot_and_the_receipts_are_never_changed(self):
        receipt = received(summary(DET[0]))
        before = deepcopy(receipt)
        shadow.capture('ESPN', SUMMARY + espn_event(DET[0]), receipt)
        self.assertEqual(receipt, before)
        load(*DET, *CHI)
        snap = snapshot('DET', 'CHI', DET, CHI)
        frozen = deepcopy(snap)
        self.run_compare(snap)
        self.assertEqual(snap, frozen)

    def test_only_completed_espn_summaries_from_espn_are_kept(self):
        def unfinished(doc):
            doc['header']['competitions'][0]['status']['type']['completed'] = False
        shadow.capture('ESPN', SUMMARY + espn_event(DET[0]), received(summary(DET[0], unfinished)))
        shadow.capture('EUROLEAGUE_LIVE', SUMMARY + espn_event(DET[1]), received(summary(DET[1])))
        shadow.capture('ESPN', SUMMARY + espn_event(DET[2]), {'status': 'SOURCE_HTTP_ERROR'})
        shadow.capture('ESPN', SUMMARY + 'x', received(summary(DET[2])))
        self.assertEqual(shadow._games, {})

    def test_the_process_tally_counts_labels_and_says_it_is_memory_only(self):
        load(*DET, *CHI)
        self.run_compare(snapshot('DET', 'CHI', DET, CHI))
        result = self.run_compare(snapshot('DET', 'CHI', DET, CHI), FakeApi(status=429))
        self.assertEqual(shadow.counts(), {'TWO_PIPELINES_CONFLICT': 0, 'FIXTURE_NOT_VERIFIED': 0,
                                           'SECOND_SOURCE_UNAVAILABLE': 1, 'TWO_PIPELINES_AGREE': 1})
        line = shadow.render(result)
        self.assertTrue(line.startswith('İkinci kaynak karşılaştırması (balldontlie, gölge; bağımsız doğrulama değildir): '
                                        'SECOND_SOURCE_UNAVAILABLE'))
        self.assertIn('bu süreçte (yalnızca bellek, yeniden başlatmada sıfırlanır): CONFLICT 0 · FIXTURE_NOT_VERIFIED 0 · '
                      'UNAVAILABLE 1 · AGREE 1', line)


class ConcurrencyTests(Reset):
    def test_concurrent_comparisons_keep_their_own_results(self):
        load(*DET, *CHI, *BOS, *POR)
        gate_a, gate_b = threading.Event(), threading.Event()

        class Gated(FakeApi):
            def __init__(self, wait, done, **kw):
                super().__init__(**kw); self.wait, self.done = wait, done

            def __call__(self, url, key):
                if self.wait is not None:
                    assert self.wait.wait(5)
                try:
                    return super().__call__(url, key)
                finally:
                    self.done.set()
        for first in ('A', 'B'):
            with self.subTest(first=first):
                gate_a.clear(); gate_b.clear()
                api_a = Gated(None if first == 'A' else gate_b, gate_a)
                api_b = Gated(None if first == 'B' else gate_a, gate_b, status=429)
                results = {}

                def run(name, snap, api):
                    results[name] = shadow.compare(snap, getter=api, api_key='k')
                threads = [threading.Thread(target=run, args=('A', snapshot('DET', 'CHI', DET, CHI), api_a)),
                           threading.Thread(target=run, args=('B', snapshot('BOS', 'POR', BOS, POR), api_b))]
                for t in threads: t.start()
                for t in threads: t.join(10)
                self.assertEqual(results['A']['label'], 'TWO_PIPELINES_AGREE')
                self.assertEqual((results['A']['expected'], results['A']['agreed']), (4, 4))
                self.assertEqual((results['B']['label'], results['B']['reason']), ('SECOND_SOURCE_UNAVAILABLE', 'HTTP_429'))
                self.assertEqual(results['B']['expected'], 3)


class PresentationTests(Reset):
    LINE = 'İkinci kaynak karşılaştırması (balldontlie, gölge; bağımsız doğrulama değildir): TWO_PIPELINES_AGREE'

    def sections(self, report):
        import tests.test_api_basketball_diagnostic as c2
        cache = {}
        report = dict(report, snapshot=report.get('snapshot') or c2.PresentationTests.snapshot(None))
        result = present(report, cache, 123, 'timeline')
        return result, next(iter(cache.values()))['sections']

    def test_the_line_sits_under_the_delivering_sources_and_nothing_else_changes(self):
        plain, plain_sections = self.sections({'status': 'ANALYSIS_OK', 'html': 'x'})
        shown, sections = self.sections({'status': 'ANALYSIS_OK', 'html': 'x', 'second_source_diagnostic': self.LINE})
        audit = sections['audit'].splitlines()
        at = next(i for i, l in enumerate(audit) if l.startswith('Veri veren kaynaklar:'))
        self.assertEqual(audit[at + 1], self.LINE)
        self.assertEqual([l for l in audit if l != self.LINE], plain_sections['audit'].splitlines())
        self.assertEqual({k: v for k, v in sections.items() if k != 'audit'},
                         {k: v for k, v in plain_sections.items() if k != 'audit'})
        self.assertEqual(shown['html_parts'], plain['html_parts'])

    def test_archived_snapshots_never_show_it_and_markup_is_escaped(self):
        _, sections = self.sections({'status': 'ABSTAIN', 'archived_snapshot': True, 'html': 'x',
                                     'second_source_diagnostic': self.LINE})
        self.assertNotIn(self.LINE, sections['audit'])
        _, sections = self.sections({'status': 'ANALYSIS_OK', 'html': 'x', 'second_source_diagnostic': '<b>x</b>'})
        self.assertIn('&lt;b&gt;x&lt;/b&gt;', sections['audit'])


def load_main():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:SYNTHETIC_ONLY'}):
        return importlib.import_module('main')


class AnalyzeCommandTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with shadow._lock:
            shadow._games.clear(); shadow._teams.clear(); shadow._counts.clear()
        clock = patch('time.time', return_value=CUTOFF + 60); clock.start(); self.addCleanup(clock.stop)
        self.main = load_main()
        self.delivered = []
        delivery = patch.object(self.main, 'reply_analysis',
                                AsyncMock(side_effect=lambda u, c, report, s: self.delivered.append(report)))
        delivery.start(); self.addCleanup(delivery.stop)
        key = patch.dict(os.environ, {'BALLDONTLIE_API_KEY': 'SYNTHETIC_KEY'}); key.start(); self.addCleanup(key.stop)
        load(*DET, *CHI, *BOS, *POR)

    def release(self, result):
        async def analyze(league, day, home, away):
            return deepcopy(result)
        return SimpleNamespace(analyze=analyze)

    async def command(self, release, text='/analyze NBA 2026-12-27 Detroit Pistons vs Chicago Bulls'):
        message = SimpleNamespace(text=text, reply_text=AsyncMock())
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={'verified_analysis_service': release}))
        await self.main.analyze_command(SimpleNamespace(message=message), ctx)
        return message

    async def test_a_new_forecast_carries_the_line_and_an_unchanged_snapshot(self):
        snap = snapshot('DET', 'CHI', DET, CHI)
        result = dict(status='ANALYSIS_OK', new_record=True, html='x', snapshot=snap)
        with patch.object(shadow, '_http_get', FakeApi()):
            await self.command(self.release(result))
        report = self.delivered[0]
        self.assertTrue(report['second_source_diagnostic'].startswith(
            'İkinci kaynak karşılaştırması (balldontlie, gölge; bağımsız doğrulama değildir): TWO_PIPELINES_AGREE'))
        self.assertEqual(report['snapshot'], snap)
        self.assertEqual({k: v for k, v in report.items() if k != 'second_source_diagnostic'},
                         dict(result, requested_league='NBA'))

    async def test_a_failing_second_source_still_delivers_the_forecast(self):
        result = dict(status='ANALYSIS_OK', new_record=True, html='x', snapshot=snapshot('DET', 'CHI', DET, CHI))
        for api in (FakeApi(status=401), FakeApi(error=RuntimeError('boom')), FakeApi(delay=5.0)):
            with self.subTest(api=api.status):
                self.delivered.clear()
                with patch.object(shadow, '_http_get', api):
                    await self.command(self.release(result))
                self.assertEqual(self.delivered[0]['status'], 'ANALYSIS_OK')
                self.assertIn('SECOND_SOURCE_UNAVAILABLE', self.delivered[0]['second_source_diagnostic'])
        self.delivered.clear()
        with patch.object(shadow, 'shadow_line', side_effect=RuntimeError('unexpected')):
            await self.command(self.release(result))
        self.assertEqual(self.delivered[0]['status'], 'ANALYSIS_OK')
        self.assertNotIn('second_source_diagnostic', self.delivered[0])

    async def test_cached_forecasts_abstentions_and_other_leagues_get_no_line(self):
        api = FakeApi()
        with patch.object(shadow, '_http_get', api):
            await self.command(self.release(dict(status='ANALYSIS_OK', new_record=False, html='x',
                                                 snapshot=snapshot('DET', 'CHI', DET, CHI))))
            await self.command(self.release(dict(status='ABSTAIN', html='Analiz kaydedilmedi.')))
            await self.command(self.release(dict(status='ANALYSIS_OK', new_record=True, html='x',
                                                 snapshot=dict(snapshot('DET', 'CHI', DET, CHI), league='EUROLEAGUE'))),
                               '/analyze EUROLEAGUE 2026-12-27 Paris Basketball vs Fenerbahce Beko')
        self.assertTrue(all('second_source_diagnostic' not in r for r in self.delivered))
        self.assertEqual(api.calls, [])

    async def test_concurrent_commands_keep_their_own_lines(self):
        a = dict(status='ANALYSIS_OK', new_record=True, html='x', snapshot=snapshot('DET', 'CHI', DET, CHI))
        b = dict(status='ANALYSIS_OK', new_record=True, html='x', snapshot=snapshot('BOS', 'POR', BOS, POR))

        def api(url, key):
            teams = sorted(parse_qs(urlsplit(url).query)['team_ids[]'])
            if teams == ['5', '9']:
                time.sleep(0.3)                                               # A answers after B
                return FakeApi()(url, key)
            return 429, None
        with patch.object(shadow, '_http_get', api):
            await asyncio.gather(self.command(self.release(a)),
                                 self.command(self.release(b), '/analyze NBA 2026-12-27 Boston Celtics vs Portland Trail Blazers'))
        lines = {r['snapshot']['home']['provider_id']: r['second_source_diagnostic'] for r in self.delivered}
        self.assertIn('TWO_PIPELINES_AGREE · beklenen 4 maç', lines[espn_id('DET')])
        self.assertIn('SECOND_SOURCE_UNAVAILABLE · beklenen 3 maç', lines[espn_id('BOS')])


class RealChainCaptureTests(IsolatedAsyncioTestCase):
    """The real service and transport wrapper: ESPN summaries are captured read-only, nothing changes."""

    async def test_history_summaries_reach_the_store_and_the_analysis_is_unchanged(self):
        with shadow._lock:
            shadow._games.clear(); shadow._teams.clear()
        from tests.test_season_archive_audit import NOW
        from tests.test_release_integration import nba_fetcher
        from tempfile import TemporaryDirectory
        from live_analysis_ledger import LiveAnalysisLedger
        from verified_analysis import VerifiedAnalyzeService
        from analysis_failure_diagnostics import wrap_transport, begin_analysis_diagnostics, finish_analysis_diagnostics
        import analysis_failure_diagnostics as diagnostics
        with patch('time.time', return_value=NOW), patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0)), \
                TemporaryDirectory() as tmp:
            results = []
            for name, wrap in (('plain', False), ('watched', True)):
                service = VerifiedAnalyzeService(LiveAnalysisLedger(Path(tmp) / f'{name}.sqlite'), nba_fetcher())
                if wrap:
                    service.transport = wrap_transport(service.transport)
                token = begin_analysis_diagnostics()
                try:
                    results.append(await service.analyze('NBA', '2026-11-11', 'SH', 'Synthetic Bears'))
                finally:
                    finish_analysis_diagnostics(token)
        plain, watched = results
        self.assertEqual(watched['status'], 'ANALYSIS_OK')
        for key in ('prediction', 'history', 'source_digest'):
            self.assertEqual(watched['snapshot'][key], plain['snapshot'][key])
        used = {i for side in ('home', 'away') for ids in watched['snapshot']['history'][side]['provider_game_ids'] for i in ids}
        self.assertTrue(used)
        self.assertTrue(used <= set(shadow._games), (used, set(shadow._games)))
