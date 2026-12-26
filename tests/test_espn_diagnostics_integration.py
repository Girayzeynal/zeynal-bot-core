"""main.py /analyze integration of request-scoped ESPN transport diagnostics.

Synthetic only: no network, Telegram API, production database or /data.
Diagnostics may only add a sanitized "ESPN tanısı" line to ABSTAIN or failure
replies; a successful analysis report reaches reply_analysis unchanged.
"""
import ast
import asyncio
import importlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import analysis_failure_diagnostics as diagnostics
from analysis_failure_diagnostics import capture_failure, wrap_transport

ROOT = Path(__file__).resolve().parents[1]
SCOREBOARD = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261111&limit=1000'
SUMMARY = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401000123'


def load_main():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:SYNTHETIC_ONLY'}):
        return importlib.import_module('main')


def command(text='/analyze NBA 2026-11-11 SH vs Synthetic Bears'):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    return SimpleNamespace(message=message), message


def context_for(service):
    return SimpleNamespace(application=SimpleNamespace(bot_data={'verified_analysis_service': service}))


def failing_release(url, receipt, result=None, error=None, delay=0.0):
    """A release service whose analyze() goes through a wrapped transport, like self.fetch does."""
    transport = wrap_transport(lambda provider, u: receipt)

    async def analyze(league, day, home, away):
        await asyncio.to_thread(transport, 'ESPN', url)
        if delay:
            await asyncio.sleep(delay)
        if error is not None:
            raise error
        return result
    return SimpleNamespace(analyze=analyze)


class AnalyzeCommandDiagnosticsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pause = patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0)); pause.start(); self.addCleanup(pause.stop)
        self.main = load_main()
        self.delivered = []
        delivery = patch.object(self.main, 'reply_analysis',
                                AsyncMock(side_effect=lambda u, c, report, s: self.delivered.append(report)))
        delivery.start()
        self.addCleanup(delivery.stop)

    def assert_closed(self):
        self.assertIsNone(diagnostics._active_failures.get())

    async def test_abstain_shows_the_failed_stage_once(self):
        release = failing_release(SCOREBOARD, dict(status='SOURCE_NETWORK_ERROR', transport_error_type='ConnectTimeout'),
                                  result=dict(status='ABSTAIN', html='Fikstür doğrulanamadı.'))
        update, _ = command()
        ctx = context_for(release)
        await self.main.analyze_command(update, ctx)
        html = self.delivered[0]['html']
        # A transient network failure is retried once inside the analysis; the label says so.
        self.assertEqual(html, 'Fikstür doğrulanamadı.\nESPN tanısı: FIXTURE_LOOKUP | SOURCE_NETWORK_ERROR | ConnectTimeout'
                               ' | yeniden denendi')
        self.assertEqual(ctx.application.bot_data['last_analysis_failure']['NBA']['stage'], 'FIXTURE_LOOKUP')
        self.assert_closed()

    async def test_service_exception_reply_has_sanitized_stage_and_no_exception_text(self):
        release = failing_release(SUMMARY, dict(status='SOURCE_HTTP_ERROR', http_status=500),
                                  error=RuntimeError('SECRET internal detail'))
        update, message = command()
        await self.main.analyze_command(update, context_for(release))
        text = message.reply_text.await_args.args[0]
        self.assertEqual(text, 'Analiz sırasında dahili bir hata oluştu. Arşiv durumu doğrulanamadı.\n'
                               'ESPN tanısı: GAME_SUMMARY | SOURCE_HTTP_ERROR | HTTP 500')
        self.assertNotIn('SECRET', text)
        self.assertEqual(self.delivered, [])
        self.assert_closed()

    async def test_service_exception_without_espn_failure_keeps_the_original_reply(self):
        release = SimpleNamespace(analyze=AsyncMock(side_effect=RuntimeError('SECRET')))
        update, message = command()
        await self.main.analyze_command(update, context_for(release))
        message.reply_text.assert_awaited_once_with('Analiz sırasında dahili bir hata oluştu. Arşiv durumu doğrulanamadı.')
        self.assert_closed()

    async def test_successful_analysis_reaches_delivery_unchanged(self):
        result = dict(status='ANALYSIS_OK', html='<b>Skor</b>', snapshot=dict(prediction=dict(home=110, away=101)))
        release = failing_release(SCOREBOARD, dict(status='SOURCE_TOTAL_TIMEOUT'), result=dict(result))
        update, message = command()
        ctx = context_for(release)
        await self.main.analyze_command(update, ctx)
        self.assertEqual(self.delivered, [dict(result, requested_league='NBA')])     # nothing else added
        message.reply_text.assert_not_awaited()
        # The partial failure is kept only in the read-only runtime state.
        self.assertEqual(ctx.application.bot_data['last_analysis_failure']['NBA']['error_code'], 'SOURCE_TOTAL_TIMEOUT')
        self.assert_closed()

    async def test_clean_request_clears_the_previous_failure_state(self):
        ctx = context_for(failing_release(SCOREBOARD, dict(status='SOURCE_NETWORK_ERROR'),
                                          result=dict(status='ABSTAIN', html='x')))
        update, _ = command()
        await self.main.analyze_command(update, ctx)
        self.assertIn('NBA', ctx.application.bot_data['last_analysis_failure'])
        ctx.application.bot_data['verified_analysis_service'] = SimpleNamespace(
            analyze=AsyncMock(return_value=dict(status='ABSTAIN', html='y')))
        await self.main.analyze_command(update, ctx)
        self.assertNotIn('NBA', ctx.application.bot_data['last_analysis_failure'])
        self.assertEqual(self.delivered[-1]['html'], 'y')

    async def test_cancellation_closes_the_record(self):
        release = failing_release(SCOREBOARD, dict(status='SOURCE_NETWORK_ERROR'), error=asyncio.CancelledError())
        update, _ = command()
        with self.assertRaises(asyncio.CancelledError):
            await self.main.analyze_command(update, context_for(release))
        self.assert_closed()

    async def test_concurrent_requests_do_not_mix_records(self):
        first = failing_release(SCOREBOARD, dict(status='SOURCE_NETWORK_ERROR', transport_error_type='ConnectTimeout'),
                                result=dict(status='ABSTAIN', html='A'), delay=0.05)
        second = failing_release(SUMMARY, dict(status='SOURCE_ACCESS_DENIED', http_status=403),
                                 result=dict(status='ABSTAIN', html='B'), delay=0.0)
        (u1, _), (u2, _) = command(), command()
        await asyncio.gather(self.main.analyze_command(u1, context_for(first)),
                             self.main.analyze_command(u2, context_for(second)))
        by_html = {r['html'].split('\n')[0]: r['html'] for r in self.delivered}
        self.assertEqual(by_html['A'], 'A\nESPN tanısı: FIXTURE_LOOKUP | SOURCE_NETWORK_ERROR | ConnectTimeout'
                                       ' | yeniden denendi')
        self.assertEqual(by_html['B'], 'B\nESPN tanısı: GAME_SUMMARY | SOURCE_ACCESS_DENIED | HTTP 403')   # never retried
        self.assert_closed()


class RealServiceChainTests(IsolatedAsyncioTestCase):
    """Real VerifiedAnalyzeService, transport wrapped exactly as build_app() does,
    then wrapped by runtime_identity.ObservedAnalysis, driven through analyze_command."""

    async def asyncSetUp(self):
        pause = patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0)); pause.start(); self.addCleanup(pause.stop)
        from tests.test_season_archive_audit import NOW
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.main = load_main()
        self.delivered = []
        delivery = patch.object(self.main, 'reply_analysis',
                                AsyncMock(side_effect=lambda u, c, report, s: self.delivered.append(report)))
        delivery.start()
        self.addCleanup(delivery.stop)

    async def test_fixture_lookup_network_failure_is_reported_with_its_stage(self):
        from live_analysis_ledger import LiveAnalysisLedger
        from verified_analysis import VerifiedAnalyzeService
        from hybrid_engine.runtime_identity import ObservedAnalysis
        from tests.test_universal_analysis import fetcher
        base = fetcher('NBA')
        calls = []

        def source(provider, url):
            calls.append(url)
            if '/scoreboard?' in url:
                return dict(provider=provider, source_url=url, status='SOURCE_NETWORK_ERROR',
                            transport_error_type='ConnectTimeout')
            return base(provider, url)

        service = VerifiedAnalyzeService(LiveAnalysisLedger(Path(self.tmp.name) / 'live.sqlite'), source)
        service.transport = wrap_transport(service.transport)                # as build_app()
        state = {'verified_analysis_service': service}
        observed = ObservedAnalysis(service, state)                          # as runtime_identity.install()
        state['verified_analysis_service'] = observed
        update, message = command()
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data=state))
        await self.main.analyze_command(update, ctx)
        if self.delivered:
            text = self.delivered[0]['html']
            self.assertEqual(self.delivered[0]['status'], 'ABSTAIN')
        else:
            text = message.reply_text.await_args.args[0]
        self.assertIn('ESPN tanısı: FIXTURE_LOOKUP | SOURCE_NETWORK_ERROR | ConnectTimeout', text)
        self.assertIn('| yeniden denendi', text)
        # A failed request is retried at most once, and at most MAX_RETRIES_PER_ANALYSIS times per analysis.
        from collections import Counter
        repeats = Counter(u for u in calls if '/scoreboard?' in u)
        self.assertTrue(all(n <= 2 for n in repeats.values()), repeats)
        self.assertTrue(1 <= sum(n - 1 for n in repeats.values()) <= diagnostics.MAX_RETRIES_PER_ANALYSIS, repeats)
        self.assertIsNone(diagnostics._active_failures.get())


class BuildAppOrderTests(TestCase):
    def test_real_service_transport_is_wrapped_before_runtime_identity(self):
        source = (ROOT / 'main.py').read_text(encoding='utf-8')
        build = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'build_app')
        text = ast.get_source_segment(source, build)
        store = text.index("app.bot_data['verified_analysis_service']=production_service()")
        target = text.index("analysis_service=app.bot_data['verified_analysis_service']")
        wrap = text.index('analysis_service.transport=wrap_transport(analysis_service.transport)')
        observe = text.index('observe_analysis(app.bot_data)')
        self.assertLess(store, target)                 # the real service object, not a later wrapper
        self.assertLess(target, wrap)
        self.assertLess(wrap, observe)                 # before runtime_identity wraps the service
        self.assertEqual(text.count('production_service()'), 1)
        between = text[target:observe]
        self.assertNotIn("app.bot_data['verified_analysis_service']=", between)   # no replacement in between

    def test_wrapper_retries_a_transient_failure_once_and_returns_the_final_receipt(self):
        calls = []
        receipt = dict(status='SOURCE_NETWORK_ERROR')
        wrapped = wrap_transport(lambda provider, url: calls.append(url) or receipt)
        token = diagnostics.begin_analysis_diagnostics()
        try:
            with patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0)):
                self.assertIs(wrapped('ESPN', SCOREBOARD), receipt)
        finally:
            diagnostics.finish_analysis_diagnostics(token)
        self.assertEqual(calls, [SCOREBOARD, SCOREBOARD])

    def test_wrapper_never_retries_a_denied_request_or_outside_an_analysis(self):
        calls = []
        denied = dict(status='SOURCE_ACCESS_DENIED', http_status=403)
        wrapped = wrap_transport(lambda provider, url: calls.append(url) or denied)
        token = diagnostics.begin_analysis_diagnostics()
        try:
            self.assertIs(wrapped('ESPN', SCOREBOARD), denied)
        finally:
            diagnostics.finish_analysis_diagnostics(token)
        flaky = dict(status='SOURCE_NETWORK_ERROR')
        outside = wrap_transport(lambda provider, url: calls.append(url) or flaky)
        self.assertIs(outside('ESPN', SUMMARY), flaky)                     # no /analyze scope: no retry
        self.assertEqual(calls, [SCOREBOARD, SUMMARY])

    def test_capture_outside_an_analysis_is_a_no_op(self):
        self.assertIsNone(diagnostics._active_failures.get())
        capture_failure('ESPN', SCOREBOARD, dict(status='SOURCE_NETWORK_ERROR'))   # e.g. /nba listing
        self.assertIsNone(diagnostics._active_failures.get())
