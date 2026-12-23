"""/accuracy names the stored records above the payload limit; read only, nothing skipped."""
import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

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
    """One real NBA fixture, one snapshot per digest; digests in ``big`` carry a ~600 KB section."""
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
            p['evidence_diagnostics'] = dict(market=dict(iddaa_failure=dict(blob='x' * 600_000)), roster={})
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
        self.assertEqual(report['count'], 1)
        r = report['records'][0]
        self.assertEqual((r['league'], r['model_digest'], r['home'], r['away']),
                         ('NBA', '2' * 64, 'Synthetic Home', 'Synthetic Away'))
        self.assertGreater(r['snapshot_bytes'], MAX_PAYLOAD_BYTES)
        top = r['snapshot_sections'][0]
        self.assertEqual(top['name'], 'evidence_diagnostics')
        self.assertEqual(top['children'][0]['name'], 'market')
        text = render_oversized(report)
        self.assertIn('Boyut sınırını aşan kayıt: 1 (sınır 512 KB; salt okunur tanı, kayıtlar değiştirilmedi veya atlanmadı)',
                      text)
        self.assertIn('NBA · Synthetic Home – Synthetic Away · fixture ', text)
        self.assertIn('sürüm 22222222', text)
        self.assertRegex(text, r'en büyük tahmin bölümleri: evidence_diagnostics \d+ KB \(market \d+ KB')

    def test_accuracy_failure_message_carries_the_diagnostic(self):
        path = ledger(self.dir / 'b.sqlite', ['1', '2'], big={'2'})
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        text = '\n'.join(sent)
        self.assertIn('Hata: REPORT_PAYLOAD_LIMIT', text)
        self.assertIn('Boyut sınırını aşan kayıt: 1', text)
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
        self.assertEqual((report['count'], report['records']), (0, []))
        self.assertEqual(render_oversized(report), '')
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
        self.assertNotIn('Boyut sınırını aşan', '\n'.join(sent))

    def test_listing_is_bounded_and_says_how_many_are_hidden(self):
        chars = list('123456')
        path = ledger(self.dir / 'e.sqlite', chars, big=set(chars))
        report = oversized_records(RuntimeLedgerReports(path), limit=5)
        self.assertEqual(report['count'], 6)
        self.assertEqual(len(report['records']), 5)
        self.assertIn('… gösterilmeyen 1 kayıt', render_oversized(report))

    def test_missing_archive(self):
        class Missing:
            path = Path('/nonexistent/x.sqlite')
        self.assertEqual(oversized_records(Missing())['status'], 'ARCHIVE_UNAVAILABLE')
        self.assertEqual(render_oversized(oversized_records(Missing())), '')
