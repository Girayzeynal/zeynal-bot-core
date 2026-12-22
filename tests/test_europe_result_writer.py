"""Europe verified-result writer: identifier-only source selection, fail-closed writes.

Two layers:
* WriterTests call IdentityGuardedLiveAnalysisLedger.reconcile directly, which is
  the exact method verified_analysis.py calls for Europe (`self.ledger.reconcile`).
* AnalyzeChainTests run the real VerifiedAnalyzeService.analyze('EUROLEAGUE', ...)
  with synthetic native sources, so the result is written by the production call
  site and then read back through the registered LedgerReports._result replay.
All sources are synthetic; nothing here touches /data or a production ledger.
"""
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import inspect
import json
import sqlite3
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from core.team_identity import digest
import live_analysis_ledger as lal
from live_analysis_ledger import LiveAnalysisLedger
from identity_guarded_ledger import IdentityGuardedLiveAnalysisLedger
from ledger_reports import LedgerReports
from season_archive_inventory import archive_catalog
from hybrid_engine import europe_result_writer
from hybrid_engine.europe_result_writer import reconcile_europe
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import NOW, nba
from tests.test_universal_analysis import fetcher, games

YEAR = 2026


def europe_document(id_value=None, with_id=False):
    doc = games('E')
    if with_id:
        for row in doc['data']:
            row['id'] = id_value
    return doc


def europe_bundle(document):
    with patch('time.time', return_value=NOW):
        return archive_catalog(deepcopy(document), provider='EUROLEAGUE_LIVE', competition_code='E',
                               season_start_year=YEAR, observed_at_utc=NOW - 2, ingested_at_utc=NOW - 1)


def completed(bundle, identifier):
    return next(g for g in bundle['payload']['fixtures']
                if identifier in g['provider_fixture_ids'] and g['completed'])


def commit_snapshot(path, fixture, **changes):
    """Archive one pre-tipoff EuroLeague snapshot for a fixture that later completed."""
    start = fixture['start_ts_utc']
    payload = live_payload(start)
    payload.update(league='EUROLEAGUE', season=f'{YEAR}/{YEAR + 1}', fixture_id=fixture['canonical_id'],
                   scope='REGULATION_ONLY', model_digest='0' * 64, model_version='SYNTHETIC_ONLY',
                   provider_fixture_ids=list(fixture['provider_fixture_ids']), fixture_start_utc=start,
                   input_clocks=[dict(observed_at_utc=start - 102, ingested_at_utc=start - 101)])
    payload['home'] = dict(provider_id=fixture['home_team_id'])
    payload['away'] = dict(provider_id=fixture['away_team_id'])
    for key, value in changes.items():
        payload[key] = value
    with patch('time.time', return_value=start - 100):
        saved, _ = LiveAnalysisLedger(path).commit(payload)
    return saved


def result_rows(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute('SELECT league,fixture_id,payload,sha256 FROM verified_analysis_results '
                          'ORDER BY fixture_id').fetchall()


def verified_by_registered_reader(path, snapshot):
    """Run the registered native-final replay (LedgerReports._result) on the stored row."""
    rows = [r for r in result_rows(path) if r[1] == snapshot['fixture_id']]
    if len(rows) != 1:
        raise AssertionError(f'expected one result row, found {len(rows)}')
    _, _, raw, pin = rows[0]
    with patch('time.time', return_value=NOW):
        return LedgerReports(path)._result(raw, pin, snapshot)


class WriterTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'europe.sqlite'

    def reconcile(self, bundle, ledger=None):
        ledger = ledger or IdentityGuardedLiveAnalysisLedger(self.path)
        with patch('time.time', return_value=NOW):
            return ledger.reconcile(bundle, trusted_sha256=bundle['sha256'])

    def test_valid_source_writes_one_replayable_row(self):
        bundle = europe_bundle(europe_document())
        fixture = completed(bundle, 'E2026_2')
        snapshot = commit_snapshot(self.path, fixture)
        self.assertEqual(self.reconcile(bundle), 1)
        stored = json.loads(result_rows(self.path)[0][2])
        self.assertEqual([v['identifier'] for v in stored['source_fixture']], ['E2026_2'])
        self.assertEqual(stored['source_fixture_sha256'], digest(stored['source_fixture']))
        self.assertEqual(verified_by_registered_reader(self.path, snapshot)['actual'], stored['actual'])

    def test_id_key_no_longer_shadows_identifier(self):
        for label, value in (('none', None), ('numeric', 987654), ('text', 'unrelated-id')):
            with self.subTest(id=label):
                path = Path(self.tmp.name) / f'variant-{label}.sqlite'
                bundle = europe_bundle(europe_document(value, with_id=True))
                snapshot = commit_snapshot(path, completed(bundle, 'E2026_2'))
                self.assertEqual(self.reconcile(bundle, IdentityGuardedLiveAnalysisLedger(path)), 1)
                stored = json.loads(result_rows(path)[0][2])
                self.assertEqual([v['identifier'] for v in stored['source_fixture']], ['E2026_2'])
                verified_by_registered_reader(path, snapshot)

    def test_registered_reconcile_still_shows_the_original_defect(self):
        # Documents the root cause this writer avoids; the pinned file is unchanged.
        bundle = europe_bundle(europe_document(None, with_id=True))
        snapshot = commit_snapshot(self.path, completed(bundle, 'E2026_2'))
        self.assertEqual(self.reconcile(bundle, LiveAnalysisLedger(self.path)), 1)
        self.assertEqual(json.loads(result_rows(self.path)[0][2])['source_fixture'], [])
        with self.assertRaisesRegex(ValueError, 'REPORT_NATIVE_FINAL_REQUIRED'):
            verified_by_registered_reader(self.path, snapshot)

    def test_empty_source_selection_writes_nothing(self):
        bundle = europe_bundle(europe_document())
        commit_snapshot(self.path, completed(bundle, 'E2026_2'))
        real = lal.validate_catalog

        def stripped(catalog, *, trusted_sha256):
            payload = deepcopy(real(catalog, trusted_sha256=trusted_sha256))
            for row in payload['raw']['data']:
                row['identifier'] = 'NOT_' + row['identifier']
            return payload

        with patch.object(europe_result_writer.lal, 'validate_catalog', side_effect=stripped):
            with self.assertRaisesRegex(ValueError, 'RESULT_SOURCE_FIXTURE_MISSING'):
                self.reconcile(bundle)
        self.assertEqual(result_rows(self.path), [])

    def test_source_that_does_not_replay_to_the_fixture_writes_nothing(self):
        bundle = europe_bundle(europe_document())
        commit_snapshot(self.path, completed(bundle, 'E2026_2'))
        real = lal.validate_catalog

        def altered(catalog, *, trusted_sha256):
            payload = deepcopy(real(catalog, trusted_sha256=trusted_sha256))
            row = next(v for v in payload['raw']['data'] if v['identifier'] == 'E2026_2')
            row['local']['partials']['partials1'] += 5
            row['local']['score'] += 5
            return payload

        with patch.object(europe_result_writer.lal, 'validate_catalog', side_effect=altered):
            with self.assertRaisesRegex(ValueError, 'RESULT_SOURCE_REPLAY_CONFLICT'):
                self.reconcile(bundle)
        self.assertEqual(result_rows(self.path), [])

    def test_wrong_team_identity_writes_nothing(self):
        bundle = europe_bundle(europe_document())
        fixture = completed(bundle, 'E2026_2')
        commit_snapshot(self.path, fixture, home=dict(provider_id='WRONG_CLUB'))
        with self.assertRaisesRegex(ValueError, 'RESULT_FIXTURE_CONFLICT'):
            self.reconcile(bundle)
        self.assertEqual(result_rows(self.path), [])

    def test_repeated_call_is_idempotent(self):
        bundle = europe_bundle(europe_document())
        commit_snapshot(self.path, completed(bundle, 'E2026_2'))
        self.assertEqual(self.reconcile(bundle), 1)
        before = result_rows(self.path)
        self.assertEqual(self.reconcile(bundle), 0)
        self.assertEqual(result_rows(self.path), before)

    def test_one_bad_fixture_rolls_back_the_whole_call(self):
        bundle = europe_bundle(europe_document())
        commit_snapshot(self.path, completed(bundle, 'E2026_2'))
        commit_snapshot(self.path, completed(bundle, 'E2026_3'))
        real = lal.validate_catalog

        def one_missing(catalog, *, trusted_sha256):
            payload = deepcopy(real(catalog, trusted_sha256=trusted_sha256))
            for row in payload['raw']['data']:
                if row['identifier'] == 'E2026_3':
                    row['identifier'] = 'NOT_E2026_3'
            return payload

        with patch.object(europe_result_writer.lal, 'validate_catalog', side_effect=one_missing):
            with self.assertRaisesRegex(ValueError, 'RESULT_SOURCE_FIXTURE_MISSING'):
                self.reconcile(bundle)
        self.assertEqual(result_rows(self.path), [])

    def test_existing_row_is_never_updated_or_repaired(self):
        bundle = europe_bundle(europe_document(None, with_id=True))
        commit_snapshot(self.path, completed(bundle, 'E2026_2'))
        self.assertEqual(self.reconcile(bundle, LiveAnalysisLedger(self.path)), 1)
        legacy = result_rows(self.path)
        self.assertEqual(self.reconcile(bundle), 0)
        self.assertEqual(result_rows(self.path), legacy)

    def test_espn_catalog_keeps_the_registered_reconcile(self):
        event = nba()
        with patch('time.time', return_value=NOW):
            bundle = archive_catalog({'events': [event]}, provider='ESPN',
                                     observed_at_utc=NOW - 2, ingested_at_utc=NOW - 1)
        ledger = IdentityGuardedLiveAnalysisLedger(self.path)
        with patch.object(LiveAnalysisLedger, 'reconcile', autospec=True, return_value=0) as registered, \
                patch('hybrid_engine.europe_result_writer.reconcile_europe',
                      side_effect=AssertionError('ESPN must not use the Europe writer')):
            self.assertEqual(self.reconcile(bundle, ledger), 0)
        registered.assert_called_once_with(ledger, bundle, trusted_sha256=bundle['sha256'])

    def test_writer_refuses_non_europe_provider(self):
        with patch('time.time', return_value=NOW):
            bundle = archive_catalog({'events': [nba()]}, provider='ESPN',
                                     observed_at_utc=NOW - 2, ingested_at_utc=NOW - 1)
            with self.assertRaisesRegex(ValueError, 'EUROPE_WRITER_PROVIDER_REFUSED'):
                reconcile_europe(LiveAnalysisLedger(self.path), bundle, trusted_sha256=bundle['sha256'])

    def test_production_factory_uses_the_guarded_ledger(self):
        from verified_analysis import production_service
        self.assertIn('IdentityGuardedLiveAnalysisLedger(', inspect.getsource(production_service))


def with_id_on_games(source, value):
    """Wrap the synthetic fetcher so every native Europe game also carries an `id` key."""
    def fetch(provider, url):
        r = source(provider, url)
        doc = r.get('document')
        if isinstance(doc, dict) and isinstance(doc.get('data'), list):
            doc = deepcopy(doc)
            for row in doc['data']:
                if isinstance(row, dict) and 'identifier' in row:
                    row['id'] = value
            r = dict(r, document=doc, document_sha256=digest(doc))
        return r
    return fetch


class AnalyzeChainTests(IsolatedAsyncioTestCase):
    """Real VerifiedAnalyzeService.analyze -> verified_analysis.py Europe reconcile call."""

    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'live.sqlite'
        self.fixture = completed(europe_bundle(europe_document()), 'E2026_2')
        self.snapshot = commit_snapshot(self.path, self.fixture)
        clock.start()
        self.addCleanup(clock.stop)

    async def analyze(self, source):
        from verified_analysis import VerifiedAnalyzeService
        service = VerifiedAnalyzeService(IdentityGuardedLiveAnalysisLedger(self.path), source)
        return await service.analyze('EUROLEAGUE', '2026-11-11', 'Paris Basketball', 'Fenerbahçe Beko')

    async def test_analyze_writes_replayable_result_through_europe_writer(self):
        with patch('hybrid_engine.europe_result_writer.reconcile_europe',
                   wraps=reconcile_europe) as writer:
            r = await self.analyze(fetcher())
        self.assertEqual(r['status'], 'ANALYSIS_OK', r.get('html'))
        self.assertGreaterEqual(writer.call_count, 1)
        rows = [row for row in result_rows(self.path) if row[1] == self.fixture['canonical_id']]
        self.assertEqual(len(rows), 1)
        stored = json.loads(rows[0][2])
        self.assertEqual([v['identifier'] for v in stored['source_fixture']], ['E2026_2'])
        verified_by_registered_reader(self.path, self.snapshot)

    async def test_analyze_with_id_key_on_native_games_still_stores_the_source(self):
        r = await self.analyze(with_id_on_games(fetcher(), None))
        self.assertEqual(r['status'], 'ANALYSIS_OK', r.get('html'))
        rows = [row for row in result_rows(self.path) if row[1] == self.fixture['canonical_id']]
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(json.loads(rows[0][2])['source_fixture'], [])
        verified_by_registered_reader(self.path, self.snapshot)

    async def test_repeated_analyze_does_not_duplicate_results(self):
        await self.analyze(fetcher())
        before = result_rows(self.path)
        r = await self.analyze(fetcher())
        self.assertEqual(r['status'], 'ANALYSIS_OK', r.get('html'))
        self.assertEqual(result_rows(self.path), before)
