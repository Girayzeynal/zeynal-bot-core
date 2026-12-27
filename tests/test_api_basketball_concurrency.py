"""Two /analyze requests at once never see each other's API-Basketball diagnostics.

A (NBA) and B (EuroLeague) start together, get different provider answers and finish in
both orders; each reply carries only its own source status, match basis and calls.
"""
import asyncio
from copy import deepcopy
import importlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from core.team_identity import digest
from hybrid_engine import provider_call_log as log
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge
import tests.test_provider_bridge as bridge_fixtures

NOW = bridge_fixtures.NOW
SNAPSHOT = bridge_fixtures.SNAPSHOT
KEY = bridge_fixtures.SECRET


def receipt(url, document):
    return dict(status='DOCUMENT_RECEIVED', http_status=200, document=document, provider='API_BASKETBALL',
                source_url=url, observed_at_utc=NOW, ingested_at_utc=NOW, document_sha256=digest(document), quota={})


def load_main():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:SYNTHETIC_ONLY'}):
        return importlib.import_module('main')


class ConcurrentAnalyzeCommandTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main = load_main()
        self.delivered = {}
        delivery = patch.object(self.main, 'reply_analysis', AsyncMock(
            side_effect=lambda u, c, report, s: self.delivered.__setitem__(report['snapshot']['who'], report)))
        delivery.start()
        self.addCleanup(delivery.stop)

    def release(self, who, wait_for, done):
        """analyze() whose market step records only after the other request has recorded."""
        def market_step():
            assert wait_for is None or wait_for.wait(5), 'the other analysis never recorded'
            if who == 'A':
                log.record_call('API_BASKETBALL', '/games', 'REQUESTED', 1,
                                receipt('https://v1.basketball.api-sports.io/games?a', dict(errors=[], results=1)))
                log.record_source('API_BASKETBALL', dict(status='PREMATCH_FIXTURE_CROSSCHECKED'),
                                  team_basis='NORMALIZED_TEAM_NAME')
            else:
                log.record_call('API_BASKETBALL', '/leagues', 'CACHE_HIT', 0,
                                receipt('https://v1.basketball.api-sports.io/leagues?b', dict(errors=[], results=1)),
                                cache_age_seconds=77)
                log.record_source('API_BASKETBALL', dict(status='EXACT_FIXTURE_MATCH_REQUIRED', matching_events=2),
                                  team_basis='OFFICIAL_CLUB_CATALOG')
            done.set()

        async def analyze(league, day, home, away):
            await asyncio.to_thread(market_step)
            return dict(status='ANALYSIS_OK', html='x', snapshot=dict(who=who, prediction={}))
        return SimpleNamespace(analyze=analyze)

    async def command(self, release, text):
        message = SimpleNamespace(text=text, reply_text=AsyncMock())
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={'verified_analysis_service': release}))
        await self.main.analyze_command(SimpleNamespace(message=message), ctx)

    async def run_both(self, first):
        a_done, b_done = threading.Event(), threading.Event()
        # The later one waits until the first has recorded into its own log.
        a = self.release('A', None if first == 'A' else b_done, a_done)
        b = self.release('B', None if first == 'B' else a_done, b_done)
        await asyncio.gather(self.command(a, '/analyze NBA 2026-11-11 SH vs Synthetic Bears'),
                             self.command(b, '/analyze EUROLEAGUE 2026-11-11 Paris Basketball vs Fenerbahce Beko'))
        return self.delivered['A']['live_provider_diagnostic'], self.delivered['B']['live_provider_diagnostic']

    async def check(self, first):
        line_a, line_b = await self.run_both(first)
        self.assertIn('kaynak durumu PREMATCH_FIXTURE_CROSSCHECKED', line_a)
        self.assertIn('takım adı (takım kimliği eşlenmedi)', line_a)
        self.assertIn('/games İSTEK HTTP 200 veri 1', line_a)
        self.assertIn('gönderilen HTTP isteği 1', line_a)
        for foreign in ('EXACT_FIXTURE_MATCH_REQUIRED', 'kulüp kataloğu', '/leagues', 'yaş 77'):
            self.assertNotIn(foreign, line_a)
        self.assertIn('kaynak durumu EXACT_FIXTURE_MATCH_REQUIRED', line_b)
        self.assertIn('EŞLEŞMEDİ (2 aday)', line_b)
        self.assertIn('/leagues ÖNBELLEK (yaş 77 sn) veri 1', line_b)
        self.assertIn('gönderilen HTTP isteği 0', line_b)
        for foreign in ('PREMATCH_FIXTURE_CROSSCHECKED', 'takım adı', '/games', 'HTTP 200'):
            self.assertNotIn(foreign, line_b)
        self.assertIsNone(log._state.get())

    async def test_a_records_first(self):
        await self.check('A')

    async def test_b_records_first(self):
        await self.check('B')


class ConcurrentBridgeTests(IsolatedAsyncioTestCase):
    """The real bridge and one shared ProviderAccess, two fixtures collected at the same time."""

    def setUp(self):
        clock = patch('time.time', return_value=NOW); clock.start(); self.addCleanup(clock.stop)
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)

    async def collect_both(self, first):
        fake = bridge_fixtures.FakeProvider()
        gate = {'A': threading.Event(), 'B': threading.Event()}
        other = {'A': 'B', 'B': 'A'}

        def getter(provider, url, key, *, timeout):
            return fake(provider, url, key, timeout=timeout)
        access = ProviderAccess({'THE_ODDS_API': KEY, 'API_BASKETBALL': KEY}, getter=getter, clock=lambda: NOW)
        matched = deepcopy(SNAPSHOT)
        unmatched = deepcopy(SNAPSHOT)
        unmatched['fixture_start_utc'] += 3600                     # no API-Basketball game at this second

        async def one(who, snapshot):
            token = log.begin()
            try:
                def run():
                    if who != first:
                        assert gate[other[who]].wait(10)
                    ProviderBridge(access, Path(self.tmp.name) / who, clock=lambda: NOW).collect(snapshot)
                    gate[who].set()
                await asyncio.to_thread(run)
            finally:
                state = log.finish(token)
            return log.render_api_basketball(state)
        return await asyncio.gather(one('A', matched), one('B', unmatched))

    async def check(self, first):
        line_a, line_b = await self.collect_both(first)
        self.assertIn('maç eşleşmesi EŞLEŞTİ', line_a)
        self.assertNotIn('EŞLEŞMEDİ', line_a)
        self.assertIn('maç eşleşmesi EŞLEŞMEDİ (0 aday)', line_b)
        self.assertNotIn('EŞLEŞTİ', line_b)
        self.assertNotIn('/statistics', line_b)                     # only A reached the statistics step
        self.assertEqual(line_a.count('/statistics'), 2)

    async def test_a_collects_first(self):
        await self.check('A')

    async def test_b_collects_first(self):
        await self.check('B')
