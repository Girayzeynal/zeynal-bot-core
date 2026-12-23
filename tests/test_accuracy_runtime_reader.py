"""/accuracy reads stored {home, away} period lists through the unpinned runtime reader.

Production 23 Dec 2026: every NBA snapshot stores quarters as {home: [4], away: [4]};
the pinned reader passes that dict to the pinned metrics, which need a 4x2 matrix,
and /accuracy NBA failed with TypeError at live_metrics.py:63. The runtime reader
reshapes only; native-final validation is inherited unchanged.
"""
import ast
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from ledger_reports import LedgerReports, render_accuracy
from live_analysis_ledger import LiveAnalysisLedger
from prediction_ledger import PredictionLedger, PredictionRecord
from season_archive_inventory import archive_catalog
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START

ROOT = Path(__file__).resolve().parents[1]
DICT_PERIODS = dict(quarters=dict(home=[27.5, 27.0, 28.0, 27.5], away=[25.0, 24.5, 25.5, 25.0]),
                    halves=dict(home=[54.5, 55.5], away=[49.5, 50.5]))
MATRIX_PERIODS = dict(quarters=[[27.5, 25.0], [27.0, 24.5], [28.0, 25.5], [27.5, 25.0]],
                      halves=[[54.5, 49.5], [55.5, 50.5]])


def ledger(path, periods=None, models=1):
    PredictionLedger(str(path)).record_prediction(PredictionRecord('legacy', 'NBA', START - 9999, 100, 100, None))
    store = LiveAnalysisLedger(path)
    with patch('time.time', return_value=NOW):
        bundle = archive_catalog({'events': [nba()]}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)
    g = bundle['payload']['fixtures'][0]
    for i in range(models):
        p = live_payload(START)
        p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest=str(i) * 64,
                 model_version='SYNTHETIC_V' + str(i),
                 input_clocks=[dict(observed_at_utc=START - 102, ingested_at_utc=START - 101)])
        p['prediction'] = dict(home=110.0, away=100.0, **(periods or {}))
        p['home']['official_name'] = 'Synthetic Home'
        p['away']['official_name'] = 'Synthetic Away'
        with patch('time.time', return_value=START - 100 + i):
            store.commit(p)
    with patch('time.time', return_value=NOW):
        store.reconcile(bundle, trusted_sha256=bundle['sha256'])
    return path


def comparable(report):
    """Everything the report shows; the runtime-only carried field is set aside."""
    out = dict(report)
    out['forecasts'] = [{k: v for k, v in f.items() if k != 'uncorrected_quarters'} for f in report['forecasts']]
    return json.loads(json.dumps(out, sort_keys=True, default=str))


class ReaderEquivalenceTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_production_shape_reproduces_the_pinned_reader_type_error(self):
        path = ledger(self.dir / 'dict.sqlite', DICT_PERIODS)
        with self.assertRaises(TypeError):
            LedgerReports(path).read('NBA')

    def test_runtime_reader_on_production_shape_equals_pinned_reader_on_matrix_shape(self):
        dict_path = ledger(self.dir / 'dict.sqlite', DICT_PERIODS)
        matrix_path = ledger(self.dir / 'matrix.sqlite', MATRIX_PERIODS)
        runtime = RuntimeLedgerReports(dict_path).read('NBA')
        pinned = LedgerReports(matrix_path).read('NBA')
        self.assertEqual(runtime['status'], 'VERIFIED_LIVE_REPORT')
        # The two archives store different bytes, so only their snapshot seals differ.
        left, right = comparable(runtime), comparable(pinned)
        differing = {k for a, b in zip(left['forecasts'], right['forecasts']) for k in a if a[k] != b.get(k)}
        self.assertEqual(differing, {'snapshot_sha256'})
        for report in (left, right):
            for f in report['forecasts']:
                f.pop('snapshot_sha256')
        self.assertEqual(left, right)
        group = runtime['groups'][0]
        self.assertEqual(group['n'], 1)
        self.assertIn('periods', group['details'])          # period metrics now computed

    def test_runtime_reader_equals_pinned_reader_where_the_pinned_reader_already_works(self):
        for name, periods in (('matrix', MATRIX_PERIODS), ('none', None)):
            with self.subTest(storage=name):
                path = ledger(self.dir / (name + '.sqlite'), periods, models=2)
                self.assertEqual(comparable(RuntimeLedgerReports(path).read('NBA')),
                                 comparable(LedgerReports(path).read('NBA')))

    def test_stored_forecast_values_are_not_changed_only_reshaped(self):
        path = ledger(self.dir / 'dict.sqlite', DICT_PERIODS)
        f = RuntimeLedgerReports(path).read('NBA')['forecasts'][0]
        self.assertEqual(f['prediction'], [110.0, 100.0])
        self.assertEqual(f['predicted_quarters'], MATRIX_PERIODS['quarters'])
        self.assertEqual(f['predicted_halves'], MATRIX_PERIODS['halves'])

    def test_native_final_validation_is_inherited_unchanged(self):
        self.assertIs(RuntimeLedgerReports._result, LedgerReports._result)
        path = ledger(self.dir / 'dict.sqlite', DICT_PERIODS)
        with sqlite3.connect(path) as db:
            db.execute('DROP TRIGGER analysis_result_no_update')
            raw = db.execute('SELECT payload FROM verified_analysis_results').fetchone()[0]
            p = json.loads(raw)
            p['actual'][0] = 999
            db.execute('UPDATE verified_analysis_results SET payload=?,sha256=?', (json.dumps(p), digest(p)))
        with self.assertRaisesRegex(ValueError, 'NATIVE_SCORE_CONFLICT'):
            RuntimeLedgerReports(path).read('NBA')

    def test_reads_do_not_modify_the_archive(self):
        path = ledger(self.dir / 'dict.sqlite', DICT_PERIODS)
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        for _ in range(3):
            RuntimeLedgerReports(path).read('NBA')
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_rendered_report_shows_period_metrics_and_keeps_labels(self):
        path = ledger(self.dir / 'dict.sqlite', DICT_PERIODS)
        text = render_accuracy(RuntimeLedgerReports(path).read('NBA'))
        self.assertIn('DOĞRULANMIŞ CANLI PERFORMANS', text)
        self.assertIn('Takım/periyot MAE', text)
        self.assertIn('NOT_CALIBRATED', text)


class Reader:
    def __init__(self, report):
        self.report, self.calls = report, []
        self.path = None

    def read(self, league=None, fixture_id=None):
        self.calls.append((league, fixture_id))
        return self.report


def context(**bot_data):
    return SimpleNamespace(args=[], application=SimpleNamespace(bot_data=bot_data))


def update(sent):
    async def reply_text(text, **kw):
        sent.append(text)
    return SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))


class WiringTests(TestCase):
    def test_accuracy_command_prefers_the_accuracy_reader(self):
        from hybrid_engine.ledger_report_diagnostics import accuracy_command
        report = dict(status='VERIFIED_LIVE_REPORT', groups=[], forecasts=[], unique_fixtures=0, pending=0)
        acc, pinned, sent = Reader(report), Reader(report), []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=acc, ledger_reports=pinned), 'NBA'))
        self.assertEqual(acc.calls, [('NBA', None)])
        self.assertEqual(pinned.calls, [])

    def test_accuracy_command_falls_back_to_the_pinned_reader(self):
        from hybrid_engine.ledger_report_diagnostics import accuracy_command
        report = dict(status='VERIFIED_LIVE_REPORT', groups=[], forecasts=[], unique_fixtures=0, pending=0)
        pinned, sent = Reader(report), []
        asyncio.run(accuracy_command(update(sent), context(ledger_reports=pinned), 'NBA'))
        self.assertEqual(pinned.calls, [('NBA', None)])

    def test_installed_accuracy_reader_is_used_even_if_falsey(self):
        from hybrid_engine import production_parity as parity
        from hybrid_engine.ledger_report_diagnostics import accuracy_command

        class Falsey(Reader):
            def __bool__(self):
                return False
        report = dict(status='VERIFIED_LIVE_REPORT', groups=[], forecasts=[], unique_fixtures=0, pending=0)
        acc, pinned, sent = Falsey(report), Reader(report), []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=acc, ledger_reports=pinned), 'NBA'))
        self.assertEqual((acc.calls, pinned.calls), ([('NBA', None)], []))
        self.assertIs(parity._reader(context(accuracy_reports=acc, ledger_reports=pinned), accuracy=True), acc)

    def test_other_parity_reads_keep_the_pinned_reader(self):
        from hybrid_engine import production_parity as parity
        acc, pinned = object(), object()
        ctx = context(accuracy_reports=acc, ledger_reports=pinned)
        self.assertIs(parity._reader(ctx), pinned)
        self.assertIs(parity._reader(ctx, accuracy=True), acc)
        self.assertIs(parity._reader(context(ledger_reports=pinned), accuracy=True), pinned)

    def test_main_installs_the_runtime_reader_for_accuracy_only(self):
        source = (ROOT / 'main.py').read_text()
        tree = ast.parse(source)
        assigned = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    and any("bot_data['accuracy_reports']" in ast.unparse(t) for t in n.targets)]
        self.assertEqual(assigned, ["app.bot_data['accuracy_reports'] = accuracy_reports()"])
        self.assertIn('from hybrid_engine.runtime_reports import production_reports as accuracy_reports', source)
        self.assertIn("app.bot_data['ledger_reports'] = production_reports()", source)
        self.assertIn('from ledger_reports import accuracy_command, compare_command, production_reports', source)
