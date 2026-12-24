"""/accuracy names the stored records above the payload limit; read only, nothing skipped."""
import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.ledger_report_diagnostics as diag
from hybrid_engine.ledger_report_diagnostics import (MAX_PAYLOAD_BYTES, accuracy_command, oversized_records,
                                                      render_oversized)
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from prediction_ledger import PredictionLedger, PredictionRecord
from season_archive_inventory import archive_catalog
from tests.test_accuracy_runtime_reader import context, update
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START


def ledger(path, digests, big=()):
    """One real NBA fixture, one snapshot per digest; digests in ``big`` carry a ~1.1 MB section."""
    PredictionLedger(str(path)).record_prediction(PredictionRecord('legacy', 'NBA', START - 9999, 100, 100, None))
    store = LiveAnalysisLedger(path)
    with patch('time.time', return_value=NOW):
        bundle = archive_catalog({'events': [nba()]}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)
    g = bundle['payload']['fixtures'][0]
    for i, char in enumerate(digests):
        p = live_payload(START)
        p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest=char * 64,
                 model_version='SYNTHETIC_V' + char,
                 input_clocks=[dict(observed_at_utc=START - 300, ingested_at_utc=START - 299)])
        p['prediction'] = dict(home=110.0, away=100.0)
        p['home']['official_name'] = 'Synthetic Home'
        p['away']['official_name'] = 'Synthetic Away'
        if char in big:
            # Above the runtime reader's 1 MB per-record limit (the diagnostic follows the reader's limit).
            p['evidence_diagnostics'] = dict(market=dict(iddaa_failure=dict(blob='x' * 1_100_000)), roster={})
        with patch('time.time', return_value=START - 200 + i):
            store.commit(p)
    with patch('time.time', return_value=NOW):
        store.reconcile(bundle, trusted_sha256=bundle['sha256'])
    return path


class OversizedTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_names_the_record_its_size_and_largest_sections(self):
        path = ledger(self.dir / 'a.sqlite', ['1', '2'], big={'2'})
        report = oversized_records(RuntimeLedgerReports(path))
        self.assertEqual((report['snapshot_count'], report['result_count']), (1, 0))
        r = report['snapshots'][0]
        self.assertEqual((r['league'], r['model_digest'], r['home'], r['away']),
                         ('NBA', '2' * 64, 'Synthetic Home', 'Synthetic Away'))
        self.assertGreater(r['bytes'], MAX_PAYLOAD_BYTES)
        top = r['sections'][0]
        self.assertEqual(top['name'], 'evidence_diagnostics')
        self.assertEqual(top['children'][0]['name'], 'market')
        text = render_oversized(report)
        self.assertIn('Boyut sınırını aşan kayıt (sınır 1024 KB; salt okunur tanı, kayıtlar değiştirilmedi veya '
                      'atlanmadı): tahmin kaydı 1 · sonuç kaydı 0', text)
        self.assertIn('Tahmin · NBA · Synthetic Home – Synthetic Away · fixture ', text)
        self.assertIn('sürüm 22222222', text)
        self.assertRegex(text, r'en büyük bölümler: evidence_diagnostics \d+ KB \(market \d+ KB')

    def test_accuracy_failure_message_carries_the_diagnostic(self):
        path = ledger(self.dir / 'b.sqlite', ['1', '2'], big={'2'})
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        text = '\n'.join(sent)
        self.assertIn('Hata: REPORT_PAYLOAD_LIMIT', text)
        self.assertIn('tahmin kaydı 1 · sonuç kaydı 0', text)
        self.assertIn('evidence_diagnostics', text)

    def test_archive_is_unchanged(self):
        path = ledger(self.dir / 'c.sqlite', ['1', '2'], big={'2'})
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        for _ in range(2):
            oversized_records(RuntimeLedgerReports(path))
            asyncio.run(accuracy_command(update([]), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_no_oversized_records_adds_nothing(self):
        path = ledger(self.dir / 'd.sqlite', ['1'])
        report = oversized_records(RuntimeLedgerReports(path))
        self.assertEqual((report['snapshot_count'], report['result_count'], report['snapshots']), (0, 0, []))
        self.assertEqual(render_oversized(report), '')
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        self.assertNotIn('Boyut sınırını aşan', '\n'.join(sent))

    def test_listing_is_bounded_and_says_how_many_are_hidden(self):
        chars = list('123456')
        path = ledger(self.dir / 'e.sqlite', chars, big=set(chars))
        report = oversized_records(RuntimeLedgerReports(path), limit=5)
        self.assertEqual(report['snapshot_count'], 6)
        self.assertEqual(len(report['snapshots']), 5)
        self.assertIn('… gösterilmeyen 1 tahmin kaydı', render_oversized(report))

    def test_missing_archive(self):
        class Missing:
            path = Path('/nonexistent/x.sqlite')
        self.assertEqual(oversized_records(Missing())['status'], 'ARCHIVE_UNAVAILABLE')
        self.assertEqual(render_oversized(oversized_records(Missing())), '')


def raw_archive(path, snapshots, results):
    """Minimal read schema for diagnostic edge cases (test-only database, never production)."""
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE live_analysis_snapshots (league TEXT,fixture_id TEXT,model_digest TEXT,'
                   'created_utc INTEGER,payload TEXT,sha256 TEXT,PRIMARY KEY(league,fixture_id,model_digest))')
        db.execute('CREATE TABLE verified_analysis_results (league TEXT,fixture_id TEXT,scope TEXT,payload TEXT,'
                   'sha256 TEXT,PRIMARY KEY(league,fixture_id,scope))')
        for fixture, digest_, text in snapshots:
            db.execute('INSERT INTO live_analysis_snapshots VALUES (?,?,?,?,?,?)', ('NBA', fixture, digest_, 1, text, 'x'))
        for fixture, text in results:
            db.execute('INSERT INTO verified_analysis_results VALUES (?,?,?,?,?)',
                       ('NBA', fixture, 'REGULATION_ONLY', text, 'x'))
    return path


class Reader:
    def __init__(self, path):
        self.path = path


class EdgeCaseTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_result_shared_by_several_versions_is_counted_once(self):
        big = json.dumps(dict(periods=dict(blob='y' * 600_000)))
        path = raw_archive(self.dir / 'r.sqlite', [('F1', 'a' * 64, '{}'), ('F1', 'b' * 64, '{}')], [('F1', big)])
        report = oversized_records(Reader(path))
        self.assertEqual((report['snapshot_count'], report['result_count']), (0, 1))
        self.assertEqual(len(report['results']), 1)
        text = render_oversized(report)
        self.assertIn('tahmin kaydı 0 · sonuç kaydı 1', text)
        self.assertRegex(text, r'Sonuç · NBA · fixture F1 · \d+ KB \| en büyük bölümler: periods')

    def test_malformed_team_fields_and_json_do_not_raise(self):
        blob = 'z' * 600_000
        rows = [('F1', 'a' * 64, json.dumps(dict(home=['x'], away='y', blob=blob))),
                ('F2', 'b' * 64, json.dumps(dict(home=dict(official_name=5), away=None, blob=blob))),
                ('F3', 'c' * 64, '{not json' + blob)]
        report = oversized_records(Reader(raw_archive(self.dir / 'm.sqlite', rows, [])))
        self.assertEqual(report['snapshot_count'], 3)
        self.assertEqual([(r['home'], r['away']) for r in report['snapshots']], [(None, None)] * 3)
        self.assertEqual(report['snapshots'][2]['sections_note'], 'JSON çözülemedi')
        text = render_oversized(report)
        self.assertIn('fixture F3 · sürüm cccccccc', text)
        self.assertIn('JSON çözülemedi', text)

    def test_records_above_the_load_limit_are_sized_but_not_opened(self):
        rows = [('F1', 'a' * 64, json.dumps(dict(blob='q' * 600_000)))]
        with patch.object(diag, 'OVERSIZED_LOAD_LIMIT', MAX_PAYLOAD_BYTES + 1):
            report = oversized_records(Reader(raw_archive(self.dir / 'l.sqlite', rows, [])))
        r = report['snapshots'][0]
        self.assertEqual((r['sections'], r['sections_note']), ([], 'bölüm incelemesi güvenlik sınırını aştı'))
        self.assertIn('bölüm incelemesi güvenlik sınırını aştı', render_oversized(report))

    def test_only_the_listing_limit_is_fetched(self):
        rows = [(f'F{i}', 'a' * 64, json.dumps(dict(blob='w' * 530_000))) for i in range(8)]
        path = raw_archive(self.dir / 'n.sqlite', rows, [])
        seen = []
        real = diag._sections_or_reason

        def spy(raw):
            seen.append(1)
            return real(raw)
        with patch.object(diag, '_sections_or_reason', spy):
            report = oversized_records(Reader(path), limit=5)
        self.assertEqual((report['snapshot_count'], len(report['snapshots']), len(seen)), (8, 5, 5))
