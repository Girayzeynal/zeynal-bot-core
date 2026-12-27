"""API-Basketball diagnostic line: request, cache, HTTP, data, fixture match, cost, source status.

Telemetry of one /analyze reply only: the provider receipts, the bridge report, the forecast
and the sealed snapshot are unchanged, and nothing is logged outside an /analyze scope.
"""
import asyncio
from copy import deepcopy
import importlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from core.team_identity import digest
from hybrid_engine import provider_call_log as log
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge
from hybrid_engine.universal_premium_ui import present
import tests.test_provider_bridge as bridge_fixtures
import tests.test_universal_production_premium_ui as ui_fixtures

NOW = bridge_fixtures.NOW
SNAPSHOT = bridge_fixtures.SNAPSHOT
KEY = bridge_fixtures.SECRET
LEAGUES = 'https://v1.basketball.api-sports.io/leagues?name=NBA'


def sports_receipt(url, document, remaining=None, http=200):
    r = dict(status='DOCUMENT_RECEIVED', http_status=http, document=document, provider='API_BASKETBALL',
             source_url=url, observed_at_utc=NOW, ingested_at_utc=NOW, document_sha256=digest(document), quota={})
    if remaining is not None:
        r['quota'] = {'x-ratelimit-requests-remaining': remaining, 'x-ratelimit-requests-limit': 100}
    return r


class Scoped(TestCase):
    def setUp(self):
        self.token = log.begin()
        self.addCleanup(self.close)
        self.state = None

    def close(self):
        if self.token is not None:
            self.state = log.finish(self.token)
            self.token = None
        return self.state


class AccessOutcomeTests(Scoped):
    def access(self, getter, **kw):
        return ProviderAccess({'API_BASKETBALL': KEY}, getter=getter, clock=lambda: NOW, **kw)

    def test_a_sent_request_then_a_cache_hit(self):
        sent = []

        def getter(provider, url, key, *, timeout):
            sent.append(url)
            return sports_receipt(url, dict(errors=[], results=1, response=[dict(id=12, name='NBA')]), remaining=87)
        access = self.access(getter)
        first = access.get('API_BASKETBALL', '/leagues', dict(name='NBA'), ttl=3600)
        second = access.get('API_BASKETBALL', '/leagues', dict(name='NBA'), ttl=3600)
        self.assertEqual(len(sent), 1)
        self.assertEqual(first, second)
        self.assertEqual(set(first), {'status', 'http_status', 'document', 'provider', 'source_url',
                                      'observed_at_utc', 'ingested_at_utc', 'document_sha256', 'quota'})
        calls = self.close()['calls']
        self.assertEqual([(c['path'], c['outcome'], c['requests_sent']) for c in calls],
                         [('/leagues', 'REQUESTED', 1), ('/leagues', 'CACHE_HIT', 0)])
        self.assertEqual(calls[0]['http_status'], 200)
        self.assertEqual(calls[0]['results'], 1)
        self.assertEqual(calls[0]['provider_remaining'], 87)
        self.assertFalse(calls[0]['provider_errors'])

    def test_http_200_with_provider_errors_is_marked(self):
        def getter(provider, url, key, *, timeout):
            return sports_receipt(url, dict(errors={'plan': 'Free plans do not have access to this season.'},
                                            results=0, response=[]))
        self.access(getter).get('API_BASKETBALL', '/games', dict(league=12, season='2026-2027'))
        call = self.close()['calls'][0]
        self.assertTrue(call['provider_errors'])
        self.assertEqual(call['results'], 0)

    def test_refused_calls_are_not_requests(self):
        def failing(provider, url, key, *, timeout):
            return dict(status='RATE_LIMITED', http_status=429, retry_after_seconds=60)
        access = self.access(failing)
        access.get('API_BASKETBALL', '/leagues', dict(name='NBA'))           # sent, fails, starts a cooldown
        access.get('API_BASKETBALL', '/games', dict(league=12))              # refused by the cooldown
        ProviderAccess({}, getter=failing).get('API_BASKETBALL', '/leagues')  # no key: refused
        budget = self.access(lambda p, u, k, *, timeout: sports_receipt(u, dict(errors=[], results=0)), max_calls=1)
        budget.get('API_BASKETBALL', '/leagues', dict(name='NBA'))
        budget.get('API_BASKETBALL', '/games', dict(league=12))              # over the local daily budget
        calls = self.close()['calls']
        self.assertEqual([(c['outcome'], c['status'], c['requests_sent']) for c in calls], [
            ('REQUESTED', 'RATE_LIMITED', 1), ('NOT_REQUESTED', 'PROVIDER_COOLDOWN', 0),
            ('NOT_REQUESTED', 'KEY_NOT_AVAILABLE_IN_TEST_PROCESS', 0),
            ('REQUESTED', 'DOCUMENT_RECEIVED', 1), ('NOT_REQUESTED', 'LOCAL_DAILY_REQUEST_BUDGET', 0)])
        self.assertEqual(calls[0]['http_status'], 429)

    def test_an_approved_fallback_counts_as_a_second_request(self):
        answers = [dict(status='AUTHENTICATION_FAILED', http_status=401, provider_error_code='INVALID_KEY')]

        def getter(provider, url, key, *, timeout):
            return answers.pop(0) if answers else sports_receipt(url, dict(errors=[], results=1))
        access = ProviderAccess({'API_BASKETBALL': KEY}, fallback_keys={'API_BASKETBALL': KEY + 'B'},
                                getter=getter, clock=lambda: NOW)
        access.get('API_BASKETBALL', '/leagues', dict(name='NBA'))
        self.assertEqual(self.close()['calls'][0]['requests_sent'], 2)

    def test_nothing_is_logged_outside_an_analysis(self):
        self.close()
        access = self.access(lambda p, u, k, *, timeout: sports_receipt(u, dict(errors=[], results=1)))
        self.assertEqual(access.get('API_BASKETBALL', '/leagues', dict(name='NBA'))['status'], 'DOCUMENT_RECEIVED')
        self.assertIsNone(log._state.get())

    def test_log_is_bounded(self):
        access = self.access(lambda p, u, k, *, timeout: sports_receipt(u, dict(errors=[], results=1)), max_calls=99)
        for i in range(40):
            access.get('API_BASKETBALL', '/games', dict(id=i))
        self.assertEqual(len(self.close()['calls']), log.MAX_CALLS)


class BridgeTests(Scoped):
    def setUp(self):
        super().setUp()
        clock = patch('time.time', return_value=NOW); clock.start(); self.addCleanup(clock.stop)
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.fake = bridge_fixtures.FakeProvider()

    def bridge(self, name='evidence', keys=None):
        access = ProviderAccess({'THE_ODDS_API': KEY, 'API_BASKETBALL': KEY} if keys is None else keys,
                                getter=self.fake, clock=lambda: NOW)
        return ProviderBridge(access, Path(self.tmp.name) / name, clock=lambda: NOW)

    def test_a_crosschecked_fixture_and_its_four_requests(self):
        bridge = self.bridge()
        bridge.collect(deepcopy(SNAPSHOT))
        line = log.render_api_basketball(self.close())
        self.assertEqual(line, 'API-Basketball tanısı: kaynak durumu PREMATCH_FIXTURE_CROSSCHECKED · '
                               'maç eşleşmesi EŞLEŞTİ (dayanak: tek aday, lig no birebir, başlama saati birebir, '
                               'ev/deplasman takım adı (takım kimliği eşlenmedi), durum NS) · '
                               'istatistik sezon kontrolü DOĞRULANDI · /leagues İSTEK HTTP 200 belge alındı (sonuç sayısı yok) · '
                               '/games İSTEK HTTP 200 belge alındı (sonuç sayısı yok) · '
                               '/statistics İSTEK HTTP 200 belge alındı (sonuç sayısı yok) · '
                               '/statistics İSTEK HTTP 200 belge alındı (sonuç sayısı yok) · '
                               'bu analizde gönderilen HTTP isteği 4 (sağlayıcı kota tüketimi ölçülmedi) · '
                               'sağlayıcı kalan bildirmedi · COST_UNKNOWN')

    def test_a_second_analysis_reuses_the_cached_requests(self):
        bridge = self.bridge()
        bridge.collect(deepcopy(SNAPSHOT))
        self.close(); self.token = log.begin()
        bridge.collect(deepcopy(SNAPSHOT))
        line = log.render_api_basketball(self.close())
        self.assertIn('/leagues ÖNBELLEK (yaş 0 sn) belge alındı', line)
        self.assertNotIn('HTTP 200', line)                                  # no request was made now
        self.assertIn('bu analizde gönderilen HTTP isteği 0 (sağlayıcı kota tüketimi ölçülmedi)', line)
        self.assertNotIn('COST_UNKNOWN', line)

    def test_an_ambiguous_fixture_is_reported_as_not_matched(self):
        self.fake.games *= 2
        self.bridge().collect(deepcopy(SNAPSHOT))
        line = log.render_api_basketball(self.close())
        self.assertIn('kaynak durumu EXACT_FIXTURE_MATCH_REQUIRED · maç eşleşmesi EŞLEŞMEDİ (2 aday) · '
                      'istatistik sezon kontrolü DOĞRULANMADI', line)

    def test_no_key_means_no_request(self):
        self.bridge(keys={}).collect(deepcopy(SNAPSHOT))
        self.assertEqual(log.render_api_basketball(self.close()),
                         'API-Basketball tanısı: kaynak durumu KEY_NOT_AVAILABLE_IN_TEST_PROCESS · '
                         'maç eşleşmesi SORGULANAMADI · istatistik sezon kontrolü DOĞRULANMADI · bu analizde gönderilen HTTP isteği 0 (sağlayıcı kota tüketimi ölçülmedi)')
        self.assertFalse(self.fake.calls)

    def test_the_bridge_report_and_forecast_are_unchanged_by_logging(self):
        self.close()
        plain = self.bridge('plain').collect(deepcopy(SNAPSHOT))
        self.fake = bridge_fixtures.FakeProvider()
        self.token = log.begin()
        logged = self.bridge('logged').collect(deepcopy(SNAPSHOT))
        self.assertEqual(json.dumps(plain, sort_keys=True, default=str), json.dumps(logged, sort_keys=True, default=str))


class RenderTests(TestCase):
    def test_nothing_recorded_means_no_line(self):
        self.assertIsNone(log.render_api_basketball(dict(calls=[], sources={})))
        self.assertIsNone(log.render_api_basketball(None))
        only_odds = dict(calls=[dict(provider='THE_ODDS_API', path='/odds', outcome='REQUESTED',
                                     requests_sent=1, status='DOCUMENT_RECEIVED')], sources={})
        self.assertIsNone(log.render_api_basketball(only_odds))

    def test_reported_remaining_and_reused_restriction(self):
        token = log.begin()
        try:
            log.record_call('API_BASKETBALL', '/games', 'REQUESTED', 1,
                            sports_receipt('u', dict(errors=['plan'], results=0), remaining=12))
            log.record_source('API_BASKETBALL', dict(status='PROVIDER_ERRORS_REPORTED',
                              error_codes=['PLAN_OR_SUBSCRIPTION_RESTRICTION_REPORTED', 'SEASON_ERROR_REPORTED'],
                              coverage_cache='UNCHANGED_SEASON_RESTRICTION_REUSED'))
        finally:
            state = log.finish(token)
        self.assertEqual(log.render_api_basketball(state),
                         'API-Basketball tanısı: kaynak durumu PROVIDER_ERRORS_REPORTED '
                         '(PLAN_OR_SUBSCRIPTION_RESTRICTION_REPORTED, SEASON_ERROR_REPORTED) · '
                         'maç eşleşmesi SORGULANAMADI · istatistik sezon kontrolü DOĞRULANMADI · son 1 saatteki plan/sezon kısıtı yeniden kullanıldı · '
                         '/games İSTEK HTTP 200 veri 0 sağlayıcı hata bildirdi · '
                         'bu analizde gönderilen HTTP isteği 1 (sağlayıcı kota tüketimi ölçülmedi) · '
                         'sağlayıcının bildirdiği kalan 12')

    def test_unsafe_values_never_reach_the_line(self):
        token = log.begin()
        try:
            log.record_call('API_BASKETBALL', '/games?team=<b>', 'REQUESTED', 1, dict(status='<script>'))
            log.record_call('api basketball', '/games', 'REQUESTED', 1, {})
            log.record_call('API_BASKETBALL', '/games', 'MAYBE', 1, {})
            log.record_source('API_BASKETBALL', dict(status='x<y', error_codes=['<b>', 'OK_CODE']))
        finally:
            state = log.finish(token)
        line = log.render_api_basketball(state)
        self.assertNotIn('<', line)
        self.assertEqual(len(state['calls']), 1)
        self.assertIn('? İSTEK veri yok (UNKNOWN)', line)
        self.assertIn('kaynak durumu UNKNOWN (OK_CODE)', line)


class PresentationTests(TestCase):
    LINE = ('API-Basketball tanısı: kaynak durumu PREMATCH_FIXTURE_CROSSCHECKED · maç eşleşmesi EŞLEŞTİ · '
            'bu analizde gönderilen istek 0')

    def snapshot(self):
        snapshot = ui_fixtures.UniversalProductionPremiumUITests('test_all_league_ids_use_same_presentation_contract').snapshot('NBA')
        snapshot['evidence_diagnostics'] = {'market': {
            'stage': 'MARKET_QUOTES', 'status': 'VERIFIED_PREMATCH_QUOTES', 'provider_status': 'LOCAL_DAILY_REQUEST_BUDGET',
            'provider_failures': [dict(provider='THE_ODDS_API', status='LOCAL_DAILY_REQUEST_BUDGET',
                                       error_code='LOCAL_DAILY_CREDIT_SHARE')],
            'source_summary': {'sources': ['IDDAA'], 'source_count': 1}, 'iddaa_status': 'IDDAA_QUOTES_VERIFIED'}}
        return snapshot

    def sections(self, report):
        cache = {}
        result = present(report, cache, 123, 'timeline')
        return result, next(iter(cache.values()))['sections']

    def test_the_line_sits_under_the_provider_diagnosis_and_nothing_else_changes(self):
        snapshot = self.snapshot()
        before = deepcopy(snapshot)
        plain, plain_sections = self.sections({'status': 'ANALYSIS_OK', 'snapshot': snapshot, 'html': 'x'})
        shown, shown_sections = self.sections({'status': 'ANALYSIS_OK', 'snapshot': snapshot, 'html': 'x',
                                               'live_provider_diagnostic': self.LINE})
        self.assertEqual(snapshot, before)
        market = shown_sections['market'].splitlines()
        odds = next(i for i, l in enumerate(market) if l.startswith('THE_ODDS_API:'))
        self.assertEqual(market[odds + 1], self.LINE)
        self.assertEqual([l for l in market if l != self.LINE], plain_sections['market'].splitlines())
        self.assertEqual({k: v for k, v in shown_sections.items() if k != 'market'},
                         {k: v for k, v in plain_sections.items() if k != 'market'})
        self.assertEqual(shown['html_parts'], plain['html_parts'])            # the five summary cards

    def test_an_archived_snapshot_never_shows_a_live_line(self):
        report = {'status': 'ABSTAIN', 'archived_snapshot': True, 'snapshot': self.snapshot(), 'html': 'x',
                  'live_provider_diagnostic': self.LINE}
        _, sections = self.sections(report)
        self.assertNotIn(self.LINE, sections['market'])

    def test_markup_in_the_line_is_escaped(self):
        _, sections = self.sections({'status': 'ANALYSIS_OK', 'snapshot': self.snapshot(), 'html': 'x',
                                     'live_provider_diagnostic': 'API-Basketball tanısı: <b>x</b>'})
        self.assertIn('API-Basketball tanısı: &lt;b&gt;x&lt;/b&gt;', sections['market'])


def load_main():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:SYNTHETIC_ONLY'}):
        return importlib.import_module('main')


class AnalyzeCommandTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main = load_main()
        self.delivered = []
        delivery = patch.object(self.main, 'reply_analysis',
                                AsyncMock(side_effect=lambda u, c, report, s: self.delivered.append(report)))
        delivery.start()
        self.addCleanup(delivery.stop)

    def release(self, result, provider_step=True):
        def market_step():
            if provider_step:
                log.record_call('API_BASKETBALL', '/leagues', 'CACHE_HIT', 0, sports_receipt(LEAGUES, dict(errors=[], results=1)))
                log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED'))

        async def analyze(league, day, home, away):
            await asyncio.to_thread(market_step)                              # as the market step runs
            return deepcopy(result)
        return SimpleNamespace(analyze=analyze)

    async def run_command(self, release):
        message = SimpleNamespace(text='/analyze NBA 2026-11-11 SH vs Synthetic Bears', reply_text=AsyncMock())
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={'verified_analysis_service': release}))
        await self.main.analyze_command(SimpleNamespace(message=message), ctx)
        self.assertIsNone(log._state.get())                                    # closed after the request

    async def test_a_successful_analysis_carries_the_line_and_an_unchanged_snapshot(self):
        result = dict(status='ANALYSIS_OK', html='<b>Skor</b>', snapshot=dict(prediction=dict(home=110, away=101)))
        await self.run_command(self.release(result))
        report = self.delivered[0]
        self.assertEqual(report['live_provider_diagnostic'],
                         'API-Basketball tanısı: kaynak durumu PREMATCH_FIXTURE_CROSSCHECKED · maç eşleşmesi EŞLEŞTİ '
                         '(dayanak: tek aday, lig no birebir, başlama saati birebir, ev/deplasman takım eşleşmesi, '
                         'durum NS) · istatistik sezon kontrolü DOĞRULANMADI · /leagues ÖNBELLEK veri 1 · bu analizde gönderilen HTTP isteği 0 (sağlayıcı kota tüketimi ölçülmedi)')
        self.assertEqual(report['snapshot'], result['snapshot'])
        self.assertEqual({k: v for k, v in report.items() if k != 'live_provider_diagnostic'},
                         dict(result, requested_league='NBA'))

    async def test_no_line_when_the_step_did_not_run_or_the_analysis_abstained(self):
        result = dict(status='ANALYSIS_OK', html='<b>Skor</b>', snapshot=dict(prediction=dict(home=110, away=101)))
        await self.run_command(self.release(result, provider_step=False))          # e.g. a cached forecast
        self.assertNotIn('live_provider_diagnostic', self.delivered[-1])
        await self.run_command(self.release(dict(status='ABSTAIN', html='Analiz kaydedilmedi.')))
        self.assertNotIn('live_provider_diagnostic', self.delivered[-1])


class HonestyTests(Scoped):
    """The three review points: cache age, what EŞLEŞTİ rests on, and what the cost figure means."""

    def test_a_cache_hit_reports_its_age(self):
        clock = [NOW]
        access = ProviderAccess({'API_BASKETBALL': KEY}, clock=lambda: clock[0],
                                getter=lambda p, u, k, *, timeout: sports_receipt(u, dict(errors=[], results=1)))
        access.get('API_BASKETBALL', '/leagues', dict(name='NBA'), ttl=3600)
        clock[0] += 340
        access.get('API_BASKETBALL', '/leagues', dict(name='NBA'), ttl=3600)
        calls = self.close()['calls']
        self.assertNotIn('cache_age_seconds', calls[0])
        self.assertEqual(calls[1]['cache_age_seconds'], 340)
        self.assertIn('/leagues ÖNBELLEK (yaş 340 sn) veri 1', log.render_api_basketball(self.state))

    def test_the_match_basis_follows_how_team_names_were_bound(self):
        from hybrid_engine.provider_bridge import team_identity_basis
        self.assertEqual(team_identity_basis({'league': 'NBA'}), 'NORMALIZED_TEAM_NAME')
        self.assertEqual(team_identity_basis({'league': 'NBA', 'european_team_catalog': {}}), 'NORMALIZED_TEAM_NAME')
        self.assertEqual(team_identity_basis({'league': 'EUROLEAGUE'}), 'NORMALIZED_TEAM_NAME')
        self.assertEqual(team_identity_basis({'league': 'EUROCUP', 'european_team_catalog': {}}), 'OFFICIAL_CLUB_CATALOG')
        log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED'), team_basis='OFFICIAL_CLUB_CATALOG')
        self.assertIn('ev/deplasman resmî kulüp kataloğu', log.render_api_basketball(self.close()))

    def test_an_unverified_season_field_is_said_plainly(self):
        log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED',
                          statistics=[dict(status='STATISTICS_SEASON_NOT_VERIFIED')]), team_basis='NORMALIZED_TEAM_NAME')
        line = log.render_api_basketball(self.close())
        self.assertIn('istatistik sezon kontrolü DOĞRULANMADI', line)
        self.assertIn('takım kimliği eşlenmedi', line)

    def test_only_a_crosschecked_fixture_gets_a_basis(self):
        log.record_source('API_BASKETBALL', dict(status='EXACT_FIXTURE_MATCH_REQUIRED', matching_events=0),
                          team_basis='NORMALIZED_TEAM_NAME')
        line = log.render_api_basketball(self.close())
        self.assertIn('maç eşleşmesi EŞLEŞMEDİ (0 aday)', line)
        self.assertNotIn('dayanak', line)

    def test_the_cost_figure_never_claims_provider_quota(self):
        access = ProviderAccess({'API_BASKETBALL': KEY}, clock=lambda: NOW,
                                getter=lambda p, u, k, *, timeout: sports_receipt(u, dict(errors=[], results=1), remaining=55))
        access.get('API_BASKETBALL', '/games', dict(league=12))
        line = log.render_api_basketball(self.close())
        self.assertIn('bu analizde gönderilen HTTP isteği 1 (sağlayıcı kota tüketimi ölçülmedi)', line)
        self.assertIn('sağlayıcının bildirdiği kalan 55', line)
        self.assertNotIn('COST_UNKNOWN', line)                    # a reported balance is shown as reported


class SeasonCheckIsNotPartOfTheMatchTests(Scoped):
    """The season check runs before the statistics requests; it never appears inside the match basis."""

    def match_basis(self, line):
        return line.split('maç eşleşmesi ', 1)[1].split(' · ', 1)[0]

    def test_a_passed_season_check_is_reported_outside_the_match(self):
        log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED',
                          statistics=[dict(side='home', status='CURRENT_STATISTICS_ARCHIVED_NOT_MODEL_INPUT')]),
                          team_basis='NORMALIZED_TEAM_NAME')
        line = log.render_api_basketball(self.close())
        self.assertNotIn('sezon', self.match_basis(line))
        self.assertIn(') · istatistik sezon kontrolü DOĞRULANDI · ', line + ' · ')

    def test_a_failed_season_check_is_doğrulanmadı(self):
        log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED',
                          statistics=[dict(status='STATISTICS_SEASON_NOT_VERIFIED')]), team_basis='NORMALIZED_TEAM_NAME')
        line = log.render_api_basketball(self.close())
        self.assertNotIn('sezon', self.match_basis(line))
        self.assertIn('istatistik sezon kontrolü DOĞRULANMADI', line)
        self.assertNotIn('DOĞRULANDI', line)

    def test_a_season_check_that_never_ran_is_doğrulanmadı(self):
        log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED', statistics_requests_made=0),
                          team_basis='NORMALIZED_TEAM_NAME')                # diagnostic-only: no statistics step
        line = log.render_api_basketball(self.close())
        self.assertIn('istatistik sezon kontrolü DOĞRULANMADI', line)

    def test_the_bridge_crosscheck_reports_both_parts_separately(self):
        with patch('time.time', return_value=NOW), TemporaryDirectory() as tmp:
            access = ProviderAccess({'THE_ODDS_API': KEY, 'API_BASKETBALL': KEY},
                                    getter=bridge_fixtures.FakeProvider(), clock=lambda: NOW)
            ProviderBridge(access, Path(tmp) / 'evidence', clock=lambda: NOW).collect(deepcopy(SNAPSHOT))
        line = log.render_api_basketball(self.close())
        self.assertTrue(self.match_basis(line).startswith('EŞLEŞTİ (dayanak: tek aday, lig no birebir'))
        self.assertNotIn('sezon', self.match_basis(line))
        self.assertIn('istatistik sezon kontrolü DOĞRULANDI', line)
