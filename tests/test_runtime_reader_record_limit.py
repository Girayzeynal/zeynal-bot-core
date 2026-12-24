"""Runtime /accuracy reader: 1 MB per record, every other bound unchanged, fail closed above it.

Seven immutable NBA snapshots archived on 23/24 Dec 2026 are 534-578 KB (quote context
bloat, fixed at the source in #260). The pinned LedgerReports keeps its 512 KB limit.
"""
import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.runtime_reports as rr
from hybrid_engine.ledger_report_diagnostics import accuracy_command, cohort_inventory, oversized_records
from hybrid_engine.runtime_reports import RUNTIME_MAX_PAYLOAD_BYTES, RuntimeLedgerReports
from ledger_reports import MAX_PAYLOAD_BYTES, LedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from prediction_ledger import PredictionLedger, PredictionRecord
from season_archive_inventory import archive_catalog
from tests.test_accuracy_runtime_reader import context, update
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START


def ledger(path, blobs):
    """One real NBA fixture; one snapshot per entry of ``blobs`` (bytes of padding, 0 = none)."""
    PredictionLedger(str(path)).record_prediction(PredictionRecord('legacy', 'NBA', START - 9999, 100, 100, None))
    store = LiveAnalysisLedger(path)
    with patch('time.time', return_value=NOW):
        bundle = archive_catalog({'events': [nba()]}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)
    g = bundle['payload']['fixtures'][0]
    for i, pad in enumerate(blobs):
        char = '123456789'[i]
        p = live_payload(START)
        p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest=char * 64,
                 model_version='SYNTHETIC_V' + char,
                 input_clocks=[dict(observed_at_utc=START - 300, ingested_at_utc=START - 299)])
        p['prediction'] = dict(home=110.0, away=100.0)
        if pad:
            p['evidence_diagnostics'] = dict(market=dict(blob='x' * pad))
        with patch('time.time', return_value=START - 200 + i):
            store.commit(p)
    with patch('time.time', return_value=NOW):
        store.reconcile(bundle, trusted_sha256=bundle['sha256'])
    return path


class RecordLimitTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_limits_are_explicit(self):
        self.assertEqual(MAX_PAYLOAD_BYTES, 512 * 1024)              # pinned reader unchanged
        self.assertEqual(RUNTIME_MAX_PAYLOAD_BYTES, 1024 * 1024)
        self.assertEqual(rr.MAX_READ_BYTES, 48 * 1024 * 1024)
        self.assertEqual(RuntimeLedgerReports.max_record_bytes, RUNTIME_MAX_PAYLOAD_BYTES)

    def test_production_sized_records_are_read_and_measured(self):
        path = ledger(self.dir / 'a.sqlite', [0, 600_000])            # 600 KB: like the seven production records
        report = RuntimeLedgerReports(path).read('NBA')
        self.assertEqual(report['status'], 'VERIFIED_LIVE_REPORT')
        self.assertEqual(sorted(g['model_digest'][0] for g in report['groups']), ['1', '2'])
        self.assertEqual(sum(g['n'] for g in report['groups']), 2)

    def test_pinned_reader_still_rejects_them(self):
        path = ledger(self.dir / 'b.sqlite', [0, 600_000])
        with self.assertRaisesRegex(ValueError, '^REPORT_PAYLOAD_LIMIT$'):
            LedgerReports(path).read('NBA')

    def test_above_one_megabyte_fails_closed(self):
        path = ledger(self.dir / 'c.sqlite', [0, RUNTIME_MAX_PAYLOAD_BYTES + 1])
        with self.assertRaisesRegex(ValueError, '^REPORT_PAYLOAD_LIMIT$'):
            RuntimeLedgerReports(path).read('NBA')

    def test_total_read_and_row_bounds_still_apply(self):
        path = ledger(self.dir / 'd.sqlite', [600_000, 600_000])
        with patch.object(rr, 'MAX_READ_BYTES', 1_000_000):
            with self.assertRaisesRegex(ValueError, '^REPORT_READ_BYTES_LIMIT$'):
                RuntimeLedgerReports(path).read('NBA')
        with patch.object(rr, 'MAX_ROWS', 1):
            with self.assertRaisesRegex(ValueError, '^REPORT_SCAN_LIMIT$'):
                RuntimeLedgerReports(path).read('NBA')

    def test_accuracy_command_reports_instead_of_failing(self):
        path = ledger(self.dir / 'e.sqlite', [0, 600_000])
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        text = '\n'.join(sent)
        self.assertNotIn('REPORT_PAYLOAD_LIMIT', text)
        self.assertIn('DOĞRULANMIŞ CANLI PERFORMANS', text)
        self.assertIn('Sonuçlanmış tahmini olan lig·sürüm çifti: 2', text)

    def test_diagnostics_follow_the_reader_limit(self):
        path = ledger(self.dir / 'f.sqlite', [0, 600_000, RUNTIME_MAX_PAYLOAD_BYTES + 1])
        runtime = oversized_records(RuntimeLedgerReports(path))
        pinned = oversized_records(LedgerReports(path))
        self.assertEqual((runtime['limit_bytes'], runtime['snapshot_count']), (RUNTIME_MAX_PAYLOAD_BYTES, 1))
        self.assertEqual((pinned['limit_bytes'], pinned['snapshot_count']), (MAX_PAYLOAD_BYTES, 2))
        self.assertEqual(runtime['snapshots'][0]['model_digest'], '3' * 64)
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        text = '\n'.join(sent)
        self.assertIn('Hata: REPORT_PAYLOAD_LIMIT', text)
        self.assertIn('sınır 1024 KB', text)
        self.assertIn('tahmin kaydı 1 · sonuç kaydı 0', text)

    def test_inventory_counts_receipts_with_the_reader_limit(self):
        path = ledger(self.dir / 'g.sqlite', [0, 600_000])
        runtime = cohort_inventory(RuntimeLedgerReports(path))['leagues']['NBA']
        pinned = cohort_inventory(LedgerReports(path))['leagues']['NBA']
        self.assertEqual(runtime['invalid_snapshot_records'], 0)
        self.assertEqual(pinned['invalid_snapshot_records'], 1)

    def test_archive_is_unchanged(self):
        path = ledger(self.dir / 'h.sqlite', [0, 600_000])
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        for _ in range(2):
            RuntimeLedgerReports(path).read('NBA')
            asyncio.run(accuracy_command(update([]), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
