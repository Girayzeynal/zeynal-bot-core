"""Participant snapshots must not spend the 300 s freshness limit of /analyze on cache age."""
import importlib
import inspect
import os
from unittest import TestCase
from unittest.mock import Mock, patch

import providers.season_participants as participants
from providers.season_participants import CACHE_SECONDS, SeasonParticipantProvider, bind_uncached_participants
from tests.test_season_archive_audit import NOW
from tests.test_team_identity import documents
from verified_analysis import VerifiedAnalyzeService

URLS = {r['source_url'] for r in documents().values()}


def load_main():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:SYNTHETIC_ONLY'}):
        return importlib.import_module('main')


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def live_transport(clock):
    """A transport whose receipts are observed at the current (patched) time."""
    def fetch(provider, url):
        receipt = next(r for r in documents(at=clock.now).values() if r['source_url'] == url)
        return dict(receipt, observed_at_utc=clock.now, ingested_at_utc=clock.now)
    return Mock(side_effect=fetch)


def without_clocks(value):
    if isinstance(value, dict):
        return {k: without_clocks(v) for k, v in value.items() if not k.endswith('_utc')}
    if isinstance(value, list):
        return [without_clocks(v) for v in value]
    return value


def oldest_pin(snapshot):
    return min(p['observed_at_utc'] for p in snapshot['payload']['source_pins'].values())


class CacheWindowTests(TestCase):
    def test_the_cache_window_is_sixty_seconds(self):
        self.assertEqual(CACHE_SECONDS, 60)

    def test_reused_up_to_sixty_seconds_then_fetched_again(self):
        clock = Clock(NOW)
        transport = live_transport(clock)
        provider = SeasonParticipantProvider(transport)
        with patch('time.time', clock):
            first = provider.load('EUROLEAGUE', 2026)
            self.assertEqual(transport.call_count, 2)                       # season + clubs
            clock.now = NOW + CACHE_SECONDS
            self.assertEqual(provider.load('EUROLEAGUE', 2026), first)       # still the same snapshot
            self.assertEqual(transport.call_count, 2)
            clock.now = NOW + CACHE_SECONDS + 1
            again = provider.load('EUROLEAGUE', 2026)
        self.assertEqual(transport.call_count, 4)
        self.assertEqual(oldest_pin(again), NOW + CACHE_SECONDS + 1)
        # Same teams; only the observation-bound clock fields (valid_from_utc and the like) move.
        self.assertEqual(without_clocks(again['payload']['participants']), without_clocks(first['payload']['participants']))
        self.assertNotEqual(again['payload']['participants'], first['payload']['participants'])

    def test_a_cache_hit_is_a_copy_not_the_cached_object(self):
        clock = Clock(NOW)
        provider = SeasonParticipantProvider(live_transport(clock))
        with patch('time.time', clock):
            provider.load('EUROLEAGUE', 2026)
            hit = provider.load('EUROLEAGUE', 2026)                         # served from the cache
            hit['payload']['participants'].clear()
            self.assertTrue(provider.load('EUROLEAGUE', 2026)['payload']['participants'])


class BindingTests(TestCase):
    def service(self, clock):
        service = VerifiedAnalyzeService(None, release_sha='0' * 40)
        self.addCleanup(service._roster_evidence_tmp.cleanup)
        self.addCleanup(service._market_evidence_tmp.cleanup)
        service.transport = live_transport(clock)
        return service

    def test_bound_provider_uses_the_raw_transport_and_never_the_service_cache(self):
        clock = Clock(NOW)
        service = self.service(clock)
        provider = bind_uncached_participants(service)
        self.assertIs(service.identity.participants, provider)
        self.assertIs(provider.fetcher, service.transport)
        with patch('time.time', clock), patch.object(service, 'fetch', side_effect=AssertionError('service cache used')):
            provider.load('EUROLEAGUE', 2026)
        self.assertFalse(URLS & {url for _, url in service.cache})

    def test_unbound_rebuild_reuses_old_receipts_bound_rebuild_does_not(self):
        """Why the binding is needed: the service's 240 s document cache outlives the 60 s window."""
        for bound, expected in ((False, NOW), (True, NOW + 100)):
            with self.subTest(bound=bound):
                clock = Clock(NOW)
                service = self.service(clock)
                if bound:
                    bind_uncached_participants(service)
                with patch('time.time', clock):
                    service.identity.participants.load('EUROLEAGUE', 2026)
                    clock.now = NOW + 100                          # past 60 s, inside the service's 240 s
                    rebuilt = service.identity.participants.load('EUROLEAGUE', 2026)
                self.assertEqual(oldest_pin(rebuilt), expected)

    def test_build_app_binds_after_the_diagnostics_wrapper(self):
        source = inspect.getsource(load_main().build_app)
        wrap = source.index('analysis_service.transport=wrap_transport(analysis_service.transport)')
        bind = source.index('bind_uncached_participants(analysis_service)')
        self.assertLess(wrap, bind)

    def test_the_binding_replaces_only_the_participant_provider(self):
        clock = Clock(NOW)
        service = self.service(clock)
        identity, transport, cache = service.identity, service.transport, service.cache
        bind_uncached_participants(service)
        self.assertIs(service.identity, identity)
        self.assertIs(service.transport, transport)
        self.assertIs(service.cache, cache)
        self.assertIsInstance(service.identity.participants, participants.SeasonParticipantProvider)
