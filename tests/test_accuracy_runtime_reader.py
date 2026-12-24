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


# The runtime reader's explicit-exclusion fields; on these archives they must say "complete".
RUNTIME_COMPLETE = dict(exclusions_present=False, excluded_count=0, exclusions=[], report_completeness='COMPLETE')


def comparable(report):
    """Everything the report shows; the runtime-only carried fields are set aside."""
    out = dict(report)
    for key, value in RUNTIME_COMPLETE.items():
        if key in out:
            assert out.pop(key) == value, key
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


class PeriodShapeValidationTests(TestCase):
    """Stored period dicts are reshaped only when exactly well-formed; otherwise fail closed."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_valid_dict_none_and_existing_matrix_behaviour_are_preserved(self):
        from hybrid_engine.runtime_reports import _period_matrix
        self.assertEqual(_period_matrix(DICT_PERIODS['quarters'], 4, 'Q'), MATRIX_PERIODS['quarters'])
        self.assertEqual(_period_matrix(DICT_PERIODS['halves'], 2, 'H'), MATRIX_PERIODS['halves'])
        self.assertIsNone(_period_matrix(None, 4, 'Q'))
        matrix = MATRIX_PERIODS['quarters']
        self.assertIs(_period_matrix(matrix, 4, 'Q'), matrix)                 # untouched, pinned metrics validate

    def test_malformed_dicts_fail_closed_with_a_stable_code(self):
        from hybrid_engine.runtime_reports import _period_matrix
        good = dict(home=[27.5, 27.0, 28.0, 27.5], away=[25.0, 24.5, 25.5, 25.0])
        cases = {
            'missing away': dict(home=good['home']),
            'extra key': dict(good, total=[1, 2, 3, 4]),
            'short list': dict(good, home=good['home'][:3]),
            'long list not truncated': dict(good, away=good['away'] + [1.0]),
            'not a list': dict(good, home='27,27,28,27'),
            'string value': dict(good, home=[27.5, '27', 28.0, 27.5]),
            'boolean value': dict(good, away=[True, 24.5, 25.5, 25.0]),
            'nan': dict(good, home=[float('nan'), 27.0, 28.0, 27.5]),
            'infinite': dict(good, away=[float('inf'), 24.5, 25.5, 25.0]),
            'negative': dict(good, home=[-1.0, 27.0, 28.0, 27.5]),
            'int too large for a float': dict(good, away=[10**10000, 24.5, 25.5, 25.0]),
            'none value': dict(good, away=None),
        }
        for name, value in cases.items():
            with self.subTest(case=name):
                with self.assertRaisesRegex(ValueError, '^REPORT_QUARTER_SHAPE_INVALID$'):
                    _period_matrix(value, 4, 'REPORT_QUARTER_SHAPE_INVALID')
        with self.assertRaisesRegex(ValueError, '^REPORT_HALF_SHAPE_INVALID$'):
            _period_matrix(dict(home=[54.5, 55.5, 1.0], away=[49.5, 50.5]), 2, 'REPORT_HALF_SHAPE_INVALID')
        with self.assertRaisesRegex(ValueError, '^REPORT_HALF_SHAPE_INVALID$'):
            _period_matrix(dict(home=[10**10000, 55.5], away=[49.5, 50.5]), 2, 'REPORT_HALF_SHAPE_INVALID')
        self.assertEqual(_period_matrix(dict(home=[27, 27, 28, 28], away=[25, 25, 25, 25]), 4, 'Q'),
                         [[27, 25], [27, 25], [28, 25], [28, 25]])           # ordinary ints still accepted as-is

    def test_malformed_stored_quarters_reject_the_report_with_the_code(self):
        bad = dict(quarters=dict(home=[27.5, 27.0, 28.0, 27.5, 0.0], away=[25.0, 24.5, 25.5, 25.0]))
        path = ledger(self.dir / 'bad.sqlite', bad)
        with self.assertRaisesRegex(ValueError, 'REPORT_QUARTER_SHAPE_INVALID'):
            RuntimeLedgerReports(path).read('NBA')
        bad_halves = dict(quarters=DICT_PERIODS['quarters'], halves=dict(home=[54.5], away=[49.5, 50.5]))
        path = ledger(self.dir / 'bad_halves.sqlite', bad_halves)
        with self.assertRaisesRegex(ValueError, 'REPORT_HALF_SHAPE_INVALID'):
            RuntimeLedgerReports(path).read('NBA')

    def test_existing_sum_checks_still_apply_after_reshaping(self):
        wrong_sum = dict(quarters=dict(home=[30.0, 27.0, 28.0, 27.5], away=[25.0, 24.5, 25.5, 25.0]))
        with self.assertRaisesRegex(ValueError, 'REPORT_PERIOD_PROJECTION_CONFLICT'):
            RuntimeLedgerReports(ledger(self.dir / 'sum.sqlite', wrong_sum)).read('NBA')
        wrong_halves = dict(quarters=DICT_PERIODS['quarters'], halves=dict(home=[55.0, 55.0], away=[49.5, 50.5]))
        with self.assertRaisesRegex(ValueError, 'REPORT_HALF_PROJECTION_CONFLICT'):
            RuntimeLedgerReports(ledger(self.dir / 'halves.sqlite', wrong_halves)).read('NBA')

    def test_quarters_without_halves_are_measured(self):
        path = ledger(self.dir / 'q_only.sqlite', dict(quarters=DICT_PERIODS['quarters']))
        report = RuntimeLedgerReports(path).read('NBA')
        self.assertIsNone(report['forecasts'][0]['predicted_halves'])
        self.assertIn('periods', report['groups'][0]['details'])

    def test_command_reports_a_controlled_message_instead_of_crashing(self):
        from hybrid_engine.ledger_report_diagnostics import accuracy_command
        bad = dict(quarters=dict(home=[27.5, 27.0, 28.0], away=[25.0, 24.5, 25.5, 25.0]))
        reader = RuntimeLedgerReports(ledger(self.dir / 'cmd.sqlite', bad))
        sent = []
        asyncio.run(accuracy_command(update(sent), context(accuracy_reports=reader), 'NBA'))
        self.assertTrue(sent[0].startswith('Arşiv doğrulanamadı; performans sonucu üretilmedi. '
                                           'Hata: REPORT_QUARTER_SHAPE_INVALID'), sent[0])


class ScoreValidationTests(TestCase):
    """Corrupt stored team scores fail closed with REPORT_SCORE_REQUIRED, never an uncaught error."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_score_value_rules(self):
        from hybrid_engine.runtime_reports import _finite_non_negative
        for ok in (0, 110, 110.0, 99.5):
            self.assertTrue(_finite_non_negative(ok), ok)
        bad = dict(true=True, false=False, negative_int=-1, negative_float=-0.5, nan=float('nan'),
                   inf=float('inf'), negative_inf=float('-inf'), text='110', none=None,
                   huge_int=10**10000, huge_negative_int=-10**10000)
        for label, value in bad.items():
            self.assertFalse(_finite_non_negative(value), label)

    def test_huge_stored_score_is_rejected_with_the_stable_code(self):
        path = self.dir / 'huge.sqlite'
        ledger(path)
        reader = RuntimeLedgerReports(path)
        from live_analysis_ledger import LiveAnalysisLedger as L
        original = L._decode

        def decode(raw, pin, expected=None):
            p = original(raw, pin, expected=expected)
            p['prediction']['home'] = 10**10000
            return p
        with patch.object(L, '_decode', staticmethod(decode)):
            with self.assertRaisesRegex(ValueError, '^REPORT_SCORE_REQUIRED$'):
                reader.read('NBA')
            sent = []
            from hybrid_engine.ledger_report_diagnostics import accuracy_command
            asyncio.run(accuracy_command(update(sent), context(accuracy_reports=reader), 'NBA'))
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith('Arşiv doğrulanamadı; performans sonucu üretilmedi. '
                                           'Hata: REPORT_SCORE_REQUIRED'), sent[0][:200])

    def test_inventory_counts_a_huge_score_as_invalid_instead_of_crashing(self):
        from hybrid_engine.ledger_report_diagnostics import cohort_inventory
        from live_analysis_ledger import LiveAnalysisLedger as L
        path = self.dir / 'inventory.sqlite'
        ledger(path)
        original = L._decode

        def decode(raw, pin, expected=None):
            p = original(raw, pin, expected=expected)
            p['prediction']['away'] = 10**10000
            return p
        with patch.object(L, '_decode', staticmethod(decode)):
            inventory = cohort_inventory(RuntimeLedgerReports(path))
        self.assertEqual(inventory['status'], 'READ_ONLY_COHORT_INVENTORY')
        self.assertEqual(inventory['leagues']['NBA']['invalid_snapshot_records'], 1)
