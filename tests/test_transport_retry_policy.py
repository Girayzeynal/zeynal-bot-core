"""Bounded retry of transient source failures inside /analyze, and an honest User-Agent."""
from unittest import TestCase
from unittest.mock import Mock, patch

import analysis_failure_diagnostics as diagnostics
from analysis_failure_diagnostics import (MAX_RETRIES_PER_ANALYSIS, RETRY_WINDOW_SECONDS, begin_analysis_diagnostics,
                                          finish_analysis_diagnostics, render_failure, wrap_transport)
import season_archive_collect

SCOREBOARD = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261226'
SUMMARY = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event='
OK = dict(status='DOCUMENT_RECEIVED', document={'events': []})   # a valid scoreboard with no games


class Source:
    """Answers each URL from a queue of receipts and records every call."""
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, provider, url):
        self.calls.append(url)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class Scoped(TestCase):
    def setUp(self):
        pause = patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0))
        pause.start()
        self.addCleanup(pause.stop)
        self.token = begin_analysis_diagnostics()
        self.addCleanup(self.close)
        self.rows = None

    def close(self):
        if self.token is not None:
            self.rows = finish_analysis_diagnostics(self.token)
            self.token = None


class RetryPolicyTests(Scoped):
    def test_transient_failures_are_retried_once(self):
        for receipt in (dict(status='SOURCE_NETWORK_ERROR', transport_error_type='ReadTimeout'),
                        dict(status='SOURCE_TOTAL_TIMEOUT'),
                        *(dict(status='SOURCE_HTTP_ERROR', http_status=code) for code in (502, 503, 504))):
            with self.subTest(receipt=receipt):
                self.close(); self.token = begin_analysis_diagnostics()
                source = Source(receipt)
                self.assertIs(wrap_transport(source)('ESPN', SCOREBOARD), receipt)
                self.assertEqual(source.calls, [SCOREBOARD, SCOREBOARD])           # once, not more
                self.close()
                self.assertEqual(self.rows[-1]['retry'], 'RETRIED')

    def test_denied_limited_missing_or_broken_responses_are_never_retried(self):
        for receipt in (dict(status='SOURCE_ACCESS_DENIED', http_status=401),
                        dict(status='SOURCE_ACCESS_DENIED', http_status=403),
                        dict(status='SOURCE_RATE_LIMITED', http_status=429),
                        dict(status='SOURCE_HTTP_ERROR', http_status=404),
                        dict(status='SOURCE_HTTP_ERROR', http_status=500),
                        dict(status='SOURCE_INVALID_JSON'), dict(status='SOURCE_BODY_LIMIT')):
            with self.subTest(receipt=receipt):
                self.close(); self.token = begin_analysis_diagnostics()
                source = Source(receipt)
                wrap_transport(source)('ESPN', SCOREBOARD)
                self.assertEqual(source.calls, [SCOREBOARD])
                self.close()
                self.assertNotIn('retry', self.rows[-1])

    def test_an_exception_is_not_retried(self):
        source = Source(RuntimeError('boom'))
        with self.assertRaises(RuntimeError):
            wrap_transport(source)('ESPN', SCOREBOARD)
        self.assertEqual(source.calls, [SCOREBOARD])

    def test_a_successful_retry_returns_the_document_and_records_no_failure(self):
        source = Source(dict(status='SOURCE_NETWORK_ERROR'), OK)
        self.assertIs(wrap_transport(source)('ESPN', SCOREBOARD), OK)
        self.close()
        self.assertEqual(self.rows, [])

    def test_at_most_three_retries_per_analysis(self):
        source = Source(dict(status='SOURCE_NETWORK_ERROR'))
        wrapped = wrap_transport(source)
        for event in range(5):
            wrapped('ESPN', SUMMARY + str(event))
        self.assertEqual(len(source.calls), 5 + MAX_RETRIES_PER_ANALYSIS)
        self.close()
        self.assertEqual([r['retry'] for r in self.rows],
                         ['RETRIED'] * 3 + ['SKIPPED_RETRY_BUDGET'] * 2)

    def test_no_retry_after_the_time_window(self):
        clock = [1000.0]
        with patch.object(diagnostics.time, 'monotonic', lambda: clock[0]):
            self.close(); self.token = begin_analysis_diagnostics()
            source = Source(dict(status='SOURCE_NETWORK_ERROR'))
            wrapped = wrap_transport(source)
            clock[0] += RETRY_WINDOW_SECONDS                                      # still inside
            wrapped('ESPN', SUMMARY + '1')
            clock[0] += 1                                                         # past the window
            wrapped('ESPN', SUMMARY + '2')
            self.close()
        self.assertEqual(source.calls, [SUMMARY + '1'] * 2 + [SUMMARY + '2'])
        self.assertEqual([r['retry'] for r in self.rows], ['RETRIED', 'SKIPPED_TIME_WINDOW'])

    def test_a_europe_source_is_retried_but_not_recorded_as_espn(self):
        source = Source(dict(status='SOURCE_NETWORK_ERROR'), OK)
        self.assertIs(wrap_transport(source)('EUROLEAGUE_LIVE', 'https://api-live.euroleague.net/x'), OK)
        self.assertEqual(len(source.calls), 2)
        self.close()
        self.assertEqual(self.rows, [])

    def test_the_window_matches_the_documented_freshness_arithmetic(self):
        from providers.season_participants import CACHE_SECONDS
        self.assertEqual(RETRY_WINDOW_SECONDS, 120)
        self.assertLess(RETRY_WINDOW_SECONDS + CACHE_SECONDS + 15 + 34, 300)      # leaves a margin


class OutsideScopeTests(TestCase):
    def test_no_retry_outside_an_analysis(self):
        source = Source(dict(status='SOURCE_NETWORK_ERROR'))
        wrap_transport(source)('ESPN', SCOREBOARD)
        self.assertEqual(source.calls, [SCOREBOARD])

    def test_finish_closes_the_retry_scope(self):
        token = begin_analysis_diagnostics()
        finish_analysis_diagnostics(token)
        self.assertIsNone(diagnostics._active_scope.get())
        self.assertIsNone(diagnostics._active_failures.get())


class RenderTests(TestCase):
    def test_the_reply_says_whether_and_why_a_retry_happened(self):
        base = dict(provider='ESPN', stage='GAME_SUMMARY', error_code='SOURCE_NETWORK_ERROR')
        self.assertEqual(render_failure(dict(base, retry='RETRIED')),
                         'GAME_SUMMARY | SOURCE_NETWORK_ERROR | yeniden denendi')
        self.assertEqual(render_failure(dict(base, retry='SKIPPED_TIME_WINDOW')),
                         "GAME_SUMMARY | SOURCE_NETWORK_ERROR | yeniden denenmedi: analizin ilk 120 sn'si geçti")
        self.assertEqual(render_failure(dict(base, retry='SKIPPED_RETRY_BUDGET')),
                         'GAME_SUMMARY | SOURCE_NETWORK_ERROR | yeniden denenmedi: analiz başına 3 deneme doldu')
        self.assertEqual(render_failure(base), 'GAME_SUMMARY | SOURCE_NETWORK_ERROR')


class UserAgentTests(TestCase):
    def test_source_requests_keep_the_library_default_user_agent(self):
        # A custom User-Agent (#293) made ESPN answer HTTP 403 to every /analyze on
        # 2026-12-27, so fetch_document sends no headers of its own.
        response = Mock(status_code=403, headers={})
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch('requests.get', return_value=response) as get:
            season_archive_collect.fetch_document('ESPN', 'https://example.invalid/x')
        self.assertNotIn('headers', get.call_args.kwargs)
        self.assertFalse(hasattr(season_archive_collect, 'USER_AGENT'))
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        get.assert_called_once()                                          # fetch_document itself never retries
