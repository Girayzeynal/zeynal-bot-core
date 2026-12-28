"""Failure-path diagnostics hold the SQLite read lock only while fetching raw rows.

cohort_inventory and oversized_records run when /accuracy fails. They must never keep the
archive locked while decoding, hashing or classifying (a seal waits at most 1 s), their
output must stay exactly what it was, and a time-limited read must never be shown as
inspected or complete.
"""
import ast
import asyncio
import hashlib
import inspect
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.ledger_report_diagnostics as diag
import live_analysis_ledger
from core.team_identity import digest
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from tests.test_accuracy_oversized_diagnostic import ledger as oversized_ledger
from tests.test_accuracy_runtime_reader import context, update
from tests.test_archive_inventory import A, B, Base, empty_source_result, payload_for, raw_insert
from tests.test_season_archive_audit import NOW, START

ROOT = Path(__file__).resolve().parents[1]


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def add_result(path, league, fixture_id, blob):
    r = dict(record_type='VERIFIED_FINAL_RESULT', league=league, fixture_id=fixture_id, scope='REGULATION_ONLY',
             actual=[1, 2], final_with_ot=[1, 2], blob=blob, source_fixture=[], source_fixture_sha256=digest([]))
    raw_insert(path, 'INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
               (league, fixture_id, 'REGULATION_ONLY', json.dumps(r, sort_keys=True), digest(r)))


class CohortFixture(Base):
    """Settled, empty-source and hash-mismatch records on a temporary archive (production untouched)."""

    def setUp(self):
        super().setUp()
        self.settle()
        self.g1 = empty_source_result(self, '401000125', 7, (A, B))
        p = payload_for(self.games[1], 'c' * 64)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, START - 100, json.dumps(p, sort_keys=True), 'f' * 64))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, 'f' * 64, START - 99))


def build_oversized(path):
    oversized_ledger(path, ['1', '2', '3'], big={'2', '3'})
    add_result(path, 'NBA', 'r' * 64, 'x' * 1_100_000)
    add_result(path, 'EUROLEAGUE', 's' * 64, 'y' * 1_100_000)
    return path


def oversized_payload(char):
    """A new forecast for the oversized fixture's match (same construction as its ledger helper)."""
    from season_archive_inventory import archive_catalog
    from tests.test_release_integration import live_payload
    from tests.test_season_archive_audit import nba
    with patch('time.time', return_value=NOW):
        g = archive_catalog({'events': [nba()]}, provider='ESPN', observed_at_utc=NOW - 1,
                            ingested_at_utc=NOW)['payload']['fixtures'][0]
    p = live_payload(START)
    p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest=char * 64,
             model_version='SYNTHETIC_V' + char,
             input_clocks=[dict(observed_at_utc=START - 300, ingested_at_utc=START - 299)])
    p['prediction'] = dict(home=110.0, away=100.0)
    return p


def failure_reply(path):
    sent = []
    asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(path)), 'NBA'))
    return ''.join(sent)


# Outputs of the main 8afafe1 implementation on the fixtures above, recorded before the change
# (canonical JSON / reply text -> SHA-256). The new code must reproduce them byte for byte.
GOLDEN = {
    'cohort': '564ff20e9ed64f786407f6a9f2dbb828ed4dc27ff7686c6d07fb77a04cb74ecd',
    'cohort_reply': '3dd581deafec96d45526f1019f17b6a5a795cde92784210cb2adba065e6608b9',
    'oversized_1': 'f9dc0bf2b7842a9dadde359dc8b3cbd0b92fcab38a8edd4318641dc7a71e1e7a',
    'oversized_5': 'ecd23fe32b656da64442efffeac347f4bdbbd3c8937a3a8fc2259110319eb72a',
    'oversized_text_1': 'd0681c0abba91b6764f508f9138004ff125e9ab9eb953e3df3acce0e77b4dccc',
    'oversized_text_5': 'cf3c780453f608299c9502dee0d546feb7719c170ba4eeb8fc662eb3e5860b0e',
}


class EquivalenceTests(CohortFixture):
    def test_cohort_inventory_output_is_byte_identical_to_main(self):
        self.assertEqual(sha(canonical(diag.cohort_inventory(self.reader))), GOLDEN['cohort'])

    def test_failure_reply_is_byte_identical_to_main(self):
        text = failure_reply(self.path)
        self.assertIn('Salt-okunur kohort: NBA: tahmin', text)
        self.assertEqual(sha(text), GOLDEN['cohort_reply'])

    def test_oversized_output_and_text_are_byte_identical_to_main(self):
        path = build_oversized(self.path.parent / 'big.sqlite')
        reader = RuntimeLedgerReports(path)
        for limit in (5, 1):
            with self.subTest(limit=limit):
                report = diag.oversized_records(reader, limit=limit)
                self.assertEqual(report.pop('uninspected_count'), 0)
                self.assertEqual(sha(canonical(report)), GOLDEN[f'oversized_{limit}'])
                self.assertEqual(sha(diag.render_oversized(dict(report, uninspected_count=0))),
                                 GOLDEN[f'oversized_text_{limit}'])


class ConcurrentSealTests(CohortFixture):
    def run_with_seal(self, target, slow_name, seal=None):
        """Run ``target`` while ``slow_name`` takes 1.5 s; seal a new forecast during that time."""
        started = threading.Event()
        original = getattr(diag, slow_name)

        def slow(*a, **k):
            if not started.is_set():
                started.set()
                time.sleep(1.5)
            return original(*a, **k)
        errors, out = [], []

        def run():
            try:
                out.append(target())
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
        with patch.object(diag, slow_name, slow):
            t = threading.Thread(target=run)
            t.start()
            self.assertTrue(started.wait(5))
            ledger_, p = seal or (self.ledger, payload_for(self.games[1], 'd' * 64))
            began = time.monotonic()
            with patch.object(live_analysis_ledger, 'time', SimpleNamespace(time=lambda: START - 100)):
                _, created = ledger_.commit(p)                     # the seal's busy timeout is 1 s
            waited = time.monotonic() - began
            t.join(10)
        self.assertEqual(errors, [])
        self.assertTrue(created)
        self.assertLess(waited, 0.5)                               # nobody held the lock during the 1.5 s
        return out[0]

    def test_seal_completes_during_a_slow_cohort_classification(self):
        report = self.run_with_seal(lambda: diag.cohort_inventory(self.reader), 'classify_result')
        self.assertEqual(report['status'], 'READ_ONLY_COHORT_INVENTORY')
        self.assertEqual(sha(canonical(report)), GOLDEN['cohort'])  # the read's own snapshot of rows

    def test_seal_completes_during_slow_oversized_section_parsing(self):
        path = build_oversized(self.path.parent / 'big.sqlite')
        reader = RuntimeLedgerReports(path)
        report = self.run_with_seal(lambda: diag.oversized_records(reader), '_sections_or_reason',
                                    seal=(live_analysis_ledger.LiveAnalysisLedger(path), oversized_payload('9')))
        self.assertEqual(report['status'], 'READ_ONLY_OVERSIZED_RECORDS')


class LockWindowTests(CohortFixture):
    def test_measured_lock_hold_stays_inside_the_window(self):
        holds = []
        original = diag._short_read

        def timed(*a, **k):
            start = time.monotonic()
            try:
                return original(*a, **k)
            finally:
                holds.append(time.monotonic() - start)
        with patch.object(diag, '_short_read', timed):
            diag.cohort_inventory(self.reader)
            diag.oversized_records(RuntimeLedgerReports(build_oversized(self.path.parent / 'b.sqlite')))
        self.assertTrue(holds)
        self.assertLess(max(holds), diag.LOCK_HOLD_SECONDS)
        self.assertLess(diag.LOCK_HOLD_SECONDS, 1.0)               # below the live writer's 1 s busy timeout

    def test_deadline_inside_the_cohort_read_stops_with_a_code_and_releases_the_lock(self):
        ticks = [0.0]

        def row_seen():
            ticks[0] += 1.0
        with patch.object(diag, '_lock_clock', lambda: ticks[0]), patch.object(diag, '_lock_row_seen', row_seen), \
                patch.object(diag, 'LOCK_PROGRESS_OPS', 10 ** 9), \
                self.assertRaisesRegex(ValueError, '^REPORT_READ_DEADLINE$'):
            diag.cohort_inventory(self.reader)
        self.assertEqual(ticks[0], 1.0)                             # stopped at the first late row
        self.assert_unlocked(self.path)

    def test_sqlite_interrupt_is_reported_as_the_deadline(self):
        ticks = [0.0]

        def clock():
            ticks[0] += 1.0
            return ticks[0]
        with patch.object(diag, '_lock_clock', clock), patch.object(diag, 'LOCK_PROGRESS_OPS', 1), \
                self.assertRaisesRegex(ValueError, '^REPORT_READ_DEADLINE$') as caught:
            diag.cohort_inventory(self.reader)
        self.assertIsInstance(caught.exception.__context__, sqlite3.OperationalError)
        self.assert_unlocked(self.path)

    def test_failure_reply_reports_an_unavailable_inventory_on_deadline(self):
        with patch.object(diag, 'cohort_inventory', side_effect=ValueError('REPORT_READ_DEADLINE')):
            text = failure_reply(self.path)
        self.assertIn('Salt-okunur kohort: REPORT_INVENTORY_UNAVAILABLE', text)

    def test_cohort_scan_and_byte_limits_still_fail_closed(self):
        with patch.object(diag, 'MAX_ROWS', 2), self.assertRaisesRegex(ValueError, '^REPORT_SCAN_LIMIT$'):
            diag.cohort_inventory(self.reader)
        with patch.object(diag, 'LOCK_READ_BYTES', 10), self.assertRaisesRegex(ValueError, '^REPORT_READ_BYTES_LIMIT$'):
            diag.cohort_inventory(self.reader)

    def test_missing_schema_still_reports_no_schema(self):
        path = self.path.parent / 'other.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE unrelated(x)')
        report = diag.cohort_inventory(SimpleNamespace(path=path))
        self.assertEqual(report['status'], 'NO_VERIFIED_LIVE_SCHEMA')

    @staticmethod
    def assert_unlocked(path):
        with sqlite3.connect(path, timeout=0) as db:
            db.execute('BEGIN EXCLUSIVE')
            db.rollback()


class OversizedTimeoutTests(TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = build_oversized(Path(tmp.name) / 'big.sqlite')
        self.reader = RuntimeLedgerReports(self.path)

    def slow_record(self, which):
        """Make the per-record read of the ``which``-th large record exceed the window."""
        original = diag._short_read
        calls = [0]

        def read(path, body, **kw):
            if kw.get('purpose') == 'record':
                calls[0] += 1
                if calls[0] == which:
                    raise ValueError('REPORT_READ_DEADLINE')
            return original(path, body, **kw)
        return patch.object(diag, '_short_read', read)

    def test_only_the_slow_record_gets_a_note_and_the_count_says_how_many(self):
        with self.slow_record(1):
            report = diag.oversized_records(self.reader)
        self.assertEqual(report['uninspected_count'], 1)
        first = report['snapshots'][0]
        self.assertEqual(first['sections'], [])
        self.assertIsNone(first['home'])
        self.assertEqual(first['sections_note'], diag.OVERSIZED_TIMEOUT_NOTE)
        self.assertTrue(report['snapshots'][1]['sections'])         # the others are still inspected
        self.assertEqual((report['snapshot_count'], report['result_count']), (2, 2))
        text = diag.render_oversized(report)
        self.assertIn(diag.OVERSIZED_TIMEOUT_NOTE, text)
        self.assertIn('incelenemeyen kayıt: 1 (süre sınırı; bölümleri doğrulanmadı)', text)

    def test_complete_reads_print_no_uninspected_line(self):
        text = diag.render_oversized(diag.oversized_records(self.reader))
        self.assertNotIn('incelenemeyen', text)

    def test_total_budget_marks_the_remaining_records_uninspected(self):
        ticks = [0.0]

        def clock():
            return ticks[0]
        original = diag._sections_or_reason

        def parse(raw):
            ticks[0] += diag.OVERSIZED_TOTAL_SECONDS                 # the first parse uses the whole budget
            return original(raw)
        with patch.object(diag, '_lock_clock', clock), patch.object(diag, '_sections_or_reason', parse):
            report = diag.oversized_records(self.reader)
        self.assertEqual(report['uninspected_count'], 3)
        notes = [r['sections_note'] for r in report['snapshots'] + report['results']]
        self.assertEqual(notes.count(diag.OVERSIZED_TIMEOUT_NOTE), 3)

    def inserting(self, times):
        """Insert a new large record (like a seal) after the first record read of ``times`` attempts."""
        original = diag._short_read
        state = dict(attempt=0, inserted=0, reads=[])

        def read(path, body, **kw):
            state['reads'].append(kw.get('purpose'))
            if kw.get('purpose') == 'listing':
                state['attempt'] += 1
            result = original(path, body, **kw)
            if kw.get('purpose') == 'record' and state['inserted'] < min(times, state['attempt']):
                state['inserted'] += 1
                add_result(self.path, 'EUROCUP', f'{state["inserted"]}' * 64, 'z' * 1_100_000)
            return result
        return patch.object(diag, '_short_read', read), state

    def test_one_new_record_between_reads_is_retried_once_and_counted(self):
        patcher, state = self.inserting(1)
        with patcher:
            report = diag.oversized_records(self.reader)
        self.assertEqual(state['reads'].count('listing'), 2)                  # exactly one repeat
        self.assertEqual(report['result_count'], 3)                          # the new record is in the repeat
        self.assertEqual(report['uninspected_count'], 0)

    def test_a_second_change_is_a_coded_error_not_a_partial_list(self):
        patcher, state = self.inserting(2)
        with patcher, self.assertRaisesRegex(ValueError, '^REPORT_OVERSIZE_INCONSISTENT$'):
            diag.oversized_records(self.reader)
        self.assertEqual(state['reads'].count('listing'), 2)                  # never a third attempt

    def test_no_repeat_when_the_budget_cannot_hold_one(self):
        ticks = [0.0]
        patcher, state = self.inserting(1)
        original_parse = diag._sections_or_reason

        def parse(raw):
            ticks[0] = diag.OVERSIZED_TOTAL_SECONDS - diag.READ_SLOT_SECONDS * 1.5   # budget nearly spent
            return original_parse(raw)
        with patcher, patch.object(diag, '_lock_clock', lambda: ticks[0]), \
                patch.object(diag, '_sections_or_reason', parse), \
                self.assertRaisesRegex(ValueError, '^REPORT_OVERSIZE_INCONSISTENT$'):
            diag.oversized_records(self.reader)
        self.assertEqual(state['reads'].count('listing'), 1)

    def test_every_read_fits_the_total_budget_in_the_worst_case(self):
        """Each read charged its full worst-case slot: the diagnostic still ends inside the budget."""
        ticks = [0.0]
        original = diag._short_read

        def read(path, body, **kw):
            result = original(path, body, **kw)
            ticks[0] += diag.READ_SLOT_SECONDS
            return result
        with patch.object(diag, '_short_read', read), patch.object(diag, '_lock_clock', lambda: ticks[0]):
            report = diag.oversized_records(self.reader)
        self.assertLessEqual(ticks[0], diag.OVERSIZED_TOTAL_SECONDS)
        self.assertEqual(report['uninspected_count'], 3)                      # only one record fitted
        self.assertLess(diag.OVERSIZED_TOTAL_SECONDS, 4)
        waits = [c for c in ast.walk(ast.parse(inspect.getsource(diag.accuracy_command)))
                 if isinstance(c, ast.Call) and getattr(c.func, 'attr', '') == 'wait_for'
                 and 'oversized_records' in ast.unparse(c.args[0])]
        self.assertEqual([k.value.value for k in waits[0].keywords if k.arg == 'timeout'], [4])

    def test_after_the_command_gives_up_the_worker_ends_by_itself_and_a_seal_succeeds(self):
        finished, started = threading.Event(), threading.Event()
        original_records, original_parse = diag.oversized_records, diag._sections_or_reason

        def tracked(*a, **k):
            started.set()
            try:
                return original_records(*a, **k)
            finally:
                finished.set()

        def slow_parse(raw):
            time.sleep(0.4)                                                  # real time, outside any lock
            return original_parse(raw)
        real_wait_for = asyncio.wait_for

        async def short_wait(aw, timeout):
            return await real_wait_for(aw, 0.05 if timeout == 4 else timeout)   # the command gives up early
        began = time.monotonic()
        # A long-lived loop like the bot's: asyncio.run would wait for the worker on shutdown.
        loop, sent = asyncio.new_event_loop(), []
        self.addCleanup(loop.close)
        with patch.object(diag, 'oversized_records', tracked), patch.object(diag, '_sections_or_reason', slow_parse), \
                patch.object(diag.asyncio, 'wait_for', short_wait):
            loop.run_until_complete(diag.accuracy_command(
                update(sent), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
            text = ''.join(sent)
            self.assertIn('Boyut tanısı: REPORT_OVERSIZE_DIAGNOSTIC_UNAVAILABLE', text)
            self.assertTrue(started.is_set())
            self.assertFalse(finished.is_set())                               # still running after the reply
            ledger_ = live_analysis_ledger.LiveAnalysisLedger(self.path)
            with patch.object(live_analysis_ledger, 'time', SimpleNamespace(time=lambda: START - 100)):
                _, created = ledger_.commit(oversized_payload('9'))           # a seal during the overrun
            self.assertTrue(created)
            self.assertTrue(finished.wait(diag.OVERSIZED_TOTAL_SECONDS + 2))
        self.assertLess(time.monotonic() - began, diag.OVERSIZED_TOTAL_SECONDS + 2)
        LockWindowTests.assert_unlocked(self.path)

    def test_a_record_whose_size_differs_from_the_listing_is_a_coded_error(self):
        original = diag._short_read

        def read(path, body, **kw):
            result = original(path, body, **kw)
            if kw.get('purpose') == 'record' and result:
                result = [(result[0][0], result[0][1] + 1)]
            return result
        with patch.object(diag, '_short_read', read), \
                self.assertRaisesRegex(ValueError, '^REPORT_OVERSIZE_INCONSISTENT$'):
            diag.oversized_records(self.reader)

    def test_a_listing_that_disagrees_with_its_count_is_a_coded_error(self):
        original = diag._short_read

        def read(path, body, **kw):
            result = original(path, body, **kw)
            if kw.get('purpose') == 'listing':
                result = (result[0], result[1], result[2][:1], result[3])
            return result
        with patch.object(diag, '_short_read', read), \
                self.assertRaisesRegex(ValueError, '^REPORT_OVERSIZE_INCONSISTENT$'):
            diag.oversized_records(self.reader)

    def test_a_vanished_record_is_a_coded_error(self):
        original = diag._short_read

        def read(path, body, **kw):
            result = original(path, body, **kw)
            return [] if kw.get('purpose') == 'record' else result
        with patch.object(diag, '_short_read', read), \
                self.assertRaisesRegex(ValueError, '^REPORT_OVERSIZE_INCONSISTENT$'):
            diag.oversized_records(self.reader)

    def test_inconsistency_in_the_reply_is_shown_as_unavailable_not_as_a_partial_list(self):
        with patch.object(diag, 'oversized_records', side_effect=ValueError('REPORT_OVERSIZE_INCONSISTENT')), \
                patch.object(diag, 'cohort_inventory', return_value=dict(status='X')), \
                patch.object(RuntimeLedgerReports, 'read', side_effect=ValueError('REPORT_SCAN_LIMIT')):
            text = failure_reply(self.path)
        self.assertIn('Boyut tanısı: REPORT_OVERSIZE_DIAGNOSTIC_UNAVAILABLE', text)
        self.assertNotIn('Tahmin · ', text)


class ByteBudgetTests(TestCase):
    """The read budget counts UTF-8 bytes, not characters."""

    def setUp(self):
        from tempfile import TemporaryDirectory
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'text.sqlite'
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE t(v TEXT)')
            db.execute('INSERT INTO t VALUES(?)', ('ğ' * 1000,))          # 1000 characters, 2000 UTF-8 bytes
            db.execute('INSERT INTO t VALUES(?)', ('a' * 1000,))          # 1000 characters, 1000 bytes

    def read(self, budget):
        with patch.object(diag, 'LOCK_READ_BYTES', budget):
            return diag._short_read(self.path, lambda fetch: fetch('SELECT v FROM t ORDER BY rowid'))

    def test_limit_is_the_documented_byte_count(self):
        self.assertEqual(diag.LOCK_READ_BYTES, 50_331_648)

    def test_non_ascii_text_is_counted_in_utf8_bytes(self):
        self.assertEqual(len(self.read(3000)), 2)                       # 2000 + 1000 bytes fit exactly
        for budget in (2999, 2000):                                     # 2000 characters would have fitted
            with self.subTest(budget=budget), self.assertRaisesRegex(ValueError, '^REPORT_READ_BYTES_LIMIT$'):
                self.read(budget)

    def test_value_lengths(self):
        cases = {'abc': 3, 'ğ': 2, '€': 3, '🏀': 4, '': 0, b'\xff\x00': 2, None: 0, 7: 0, 1.5: 0}
        for value, expected in cases.items():
            with self.subTest(value=repr(value)):
                self.assertEqual(diag._utf8_len(value), expected)
        self.assertEqual(diag._utf8_len('a' * 10 + 'ğ'), 12)


class ReadOnlyTests(CohortFixture):
    def test_no_write_open_and_the_archive_is_unchanged(self):
        path = build_oversized(self.path.parent / 'big.sqlite')
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.path, path)}
        seen, state = [], dict(active=False)

        def hook(event, args):
            if not state['active']:
                return
            if event == 'sqlite3.connect':
                seen.append(('connect', str(args[0])))
            elif event == 'open' and str(args[0]).startswith(str(self.path.parent)):
                mode, flags = args[1], args[2]
                if (isinstance(mode, str) and any(c in mode for c in 'wax+')) or (
                        isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
                    seen.append(('write', str(args[0])))
        sys.addaudithook(hook)
        state['active'] = True
        try:
            diag.cohort_inventory(self.reader)
            diag.oversized_records(RuntimeLedgerReports(path))
        finally:
            state['active'] = False
        self.assertTrue(seen)
        self.assertTrue(all(k == 'connect' and v.endswith('?mode=ro') for k, v in seen), seen)
        self.assertEqual({p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before}, before)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), sorted({self.path.name, path.name}))


class StructureTests(TestCase):
    def test_no_decoding_or_classification_inside_the_read_body(self):
        """Inside the functions passed to _short_read only raw fetches happen."""
        tree = ast.parse(inspect.getsource(diag))
        bodies = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name.startswith('_fetch_')]
        self.assertGreaterEqual(len(bodies), 3)
        for fn in bodies:
            called = {ast.unparse(c.func) for c in ast.walk(fn) if isinstance(c, ast.Call)}
            self.assertLessEqual(called, {'fetch', 'set', 'len', 'ValueError', 'list'}, (fn.name, called))

    def test_lock_window_code_does_not_depend_on_the_pr6a_module(self):
        # Scoped to this slice's code: PR-6a's own /accuracy wiring may import its module.
        for fn in (diag._short_read, diag.cohort_inventory, diag.oversized_records, diag.render_oversized):
            with self.subTest(fn=fn.__name__):
                self.assertNotIn('live_evaluation', inspect.getsource(fn))
        top_level = [n for n in ast.parse(inspect.getsource(diag)).body if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertFalse(any('live_evaluation' in ast.unparse(n) for n in top_level))
