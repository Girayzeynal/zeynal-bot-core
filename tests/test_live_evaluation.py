"""PR-6a count table: same read as the metrics, single exclusion code, bounded read, no writes."""
import ast
import asyncio
import copy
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

import hybrid_engine.archive_inventory as inv
import hybrid_engine.live_evaluation as ev
import live_analysis_ledger
from hybrid_engine import ledger_report_diagnostics as diag
from hybrid_engine import report_exclusions as rx
from hybrid_engine.accuracy_view import render_versioned_accuracy
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from season_archive_inventory import archive_catalog
from tests.test_accuracy_runtime_reader import context, update
from tests.test_archive_inventory import A, B, Base, empty_source_result, payload_for, raw_insert
from tests.test_report_exclusions import listing, pinned
from tests.test_season_archive_audit import NOW, START, nba

ROOT = Path(__file__).resolve().parents[1]
RUNNING = A


def quote(**payload):
    base = dict(market='TOTAL', period='FULL', line=220.5, settlement_scope='UNKNOWN')
    base.update(payload)
    return dict(payload=base, sha256='0' * 64)


class Fixture(Base):
    """3 settled, 1 pending and 3 Decision-B-style excluded NBA records (synthetic, temporary)."""

    def setUp(self):
        super().setUp()
        self.settle()
        self.g1 = empty_source_result(self, '401000125', 7, (A, B))
        self.g2 = empty_source_result(self, '401000126', 11, (A,))
        event = nba('401000127')
        for i, t in enumerate(event['competitions'][0]['competitors']):
            t['team']['id'] = str(i + 15)
        with patch('time.time', return_value=NOW):
            self.g3 = archive_catalog({'events': [event]}, provider='ESPN', observed_at_utc=NOW - 1,
                                      ingested_at_utc=NOW)['payload']['fixtures'][0]
        self.commit(self.g3, A)                                              # never settled: pending
        self.rows, self.summary = listing(inv.render_full_ids(inv.inventory(self.reader, 'NBA', now=NOW)))
        self.assertEqual(len(self.rows), 3)

    def nba_list(self):
        return pinned([('NBA', self.rows, self.summary)], {'NBA': len(self.rows)})

    def keys(self, *pairs):
        return [('NBA', g['canonical_id'], m) for g, m in pairs]


class SameReadTests(Fixture):
    def test_report_is_identical_to_the_runtime_reader_apart_from_the_added_counts(self):
        with self.nba_list():
            old = RuntimeLedgerReports(self.path).read('NBA')
            new = ev.EvaluationReader(self.path).read('NBA')
        counts = new.pop('evaluation_counts')
        self.assertIn('evaluation_metrics', new)
        new.pop('evaluation_metrics')
        self.assertIn('evaluation_baselines', new)                 # PR-6c
        new.pop('evaluation_baselines')
        self.assertEqual(new, old)
        with patch('time.time', return_value=NOW):
            self.assertEqual(render_versioned_accuracy(new, RUNNING), render_versioned_accuracy(old, RUNNING))
        self.assertEqual((counts['total'], counts['settled'], counts['pending'], counts['excluded']), (7, 3, 1, 3))

    def test_command_reply_is_the_table_followed_by_the_unchanged_metric_text(self):
        class Legacy(RuntimeLedgerReports):
            """Not the exact production type, so the command keeps the old path."""

        def run(reader):
            sent = []
            with self.nba_list(), patch('time.time', return_value=NOW), \
                    patch.object(diag, '_running_model_digest', return_value=RUNNING):
                asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=reader), 'NBA'))
            return ''.join(sent)

        old, new = run(Legacy(self.path)), run(RuntimeLedgerReports(self.path))
        self.assertNotIn('SAYIM TABLOSU', old)
        self.assertNotIn('BETİMSEL METRİKLER', old)
        self.assertTrue(new.startswith('SAYIM TABLOSU (PR-6a)'))
        table, metrics, baselines, rest = new.split('\n\n', 3)
        self.assertTrue(metrics.startswith('BETİMSEL METRİKLER (PR-6b) · DESCRIPTIVE · NOT_CALIBRATED'))
        self.assertTrue(baselines.startswith('BASİT KIYASLAR (PR-6c) · DESCRIPTIVE · NOT_CALIBRATED'))
        # The existing metric text is unchanged except for the approved interval note.
        import re
        from hybrid_engine.accuracy_view import LIVE_INTERVAL_NOTE
        expected = re.sub(r'aralık verisi yok \(sonuçlanmış \d+\); kapsama hesaplanmadı\.', LIVE_INTERVAL_NOTE, old)
        self.assertEqual(rest, expected)
        self.assertNotIn('aralık verisi yok', rest)
        for block in (table, metrics, baselines):
            self.assertLessEqual(len(block.encode('utf-16-le')) // 2, ev.TEXT_LIMIT)

    def test_counts_are_built_from_the_reports_own_lists(self):
        with self.nba_list():
            report = ev.EvaluationReader(self.path).read('NBA')
        c = report['evaluation_counts']
        settled = {(f['league'], f['fixture_id'], f['model_digest']) for f in report['forecasts'] if f['actual'] is not None}
        pending = {(f['league'], f['fixture_id'], f['model_digest']) for f in report['forecasts'] if f['actual'] is None}
        excluded = {(e['league'], e['fixture_id'], e['model_digest']) for e in report['exclusions']}
        self.assertEqual(c['digests']['settled'], ev.set_digest(settled))
        self.assertEqual(c['digests']['pending'], ev.set_digest(pending))
        self.assertEqual(c['digests'][ev.EXCLUSION_CODE],
                         ev.set_digest(self.keys((self.g1, A), (self.g1, B), (self.g2, A))))
        self.assertEqual(c['digests']['all'], ev.set_digest(settled | pending | excluded))
        self.assertEqual(sum(cell['records'] for cell in c['cells']), 7)
        by = {cell['model_digest']: cell for cell in c['cells']}
        self.assertEqual((by[A]['settled'], by[A]['pending'], by[A]['excluded']), (2, 1, 2))
        self.assertEqual((by[B]['settled'], by[B]['pending'], by[B]['excluded']), (1, 0, 1))
        for cell in c['cells']:
            self.assertEqual(cell['records'], cell['settled'] + cell['pending'] + cell['excluded'])
            self.assertEqual(sum(cell['market'].values()), cell['records'])

    def test_horizon_covers_every_record_including_exclusions_and_lag_only_where_the_field_exists(self):
        with self.nba_list():
            c = ev.EvaluationReader(self.path).read('NBA')['evaluation_counts']
        self.assertEqual(sum(c['horizon'].values()), 7)
        self.assertEqual(c['horizon']['<2 saat'], 7)                         # receipts 100 s before tip-off
        self.assertEqual(c['generation_lag'], dict(n=7, median_seconds=1, max_seconds=1))
        text = ev.render_counts(c)
        self.assertIn('hariç tutulanlar dahil 7 kayıt; metrik kohortu değildir', text)

    def test_without_the_pinned_list_there_is_no_table_and_the_report_stops(self):
        with self.assertRaisesRegex(ValueError, '^REPORT_NATIVE_FINAL_REQUIRED$'):
            ev.EvaluationReader(self.path).read('NBA')

    def test_filtered_reads_carry_no_table(self):
        for kwargs in (dict(fixture_id=self.games[1]['canonical_id']), dict(fit='c' * 64),
                       dict(archived_by=START - 1000), dict(settled_only=True, fit='c' * 64)):
            with self.subTest(**{k: str(v)[:8] for k, v in kwargs.items()}), self.nba_list():
                report = ev.EvaluationReader(self.path).read('NBA', **kwargs)
                self.assertEqual(report['status'], 'VERIFIED_LIVE_REPORT')
                self.assertNotIn('evaluation_counts', report)

    def test_output_has_no_fixture_ids_team_names_or_forecast_values(self):
        with self.nba_list():
            report = ev.EvaluationReader(self.path).read('NBA')
        text = ev.render_counts(report['evaluation_counts'])
        for g in (*self.games, self.g1, self.g2, self.g3):
            self.assertNotIn(g['canonical_id'], text)
            for pid in g['provider_fixture_ids']:
                self.assertNotIn(pid, text)
        # Every string the table can print comes from this whitelist: league codes, model
        # digests, set digests and fixed labels. No team name or forecast value is carried.
        strings = []

        def walk(value):
            if isinstance(value, dict):
                for k, v in value.items():
                    strings.append(k)
                    walk(v)
            elif isinstance(value, list):
                for v in value:
                    walk(v)
            elif isinstance(value, str):
                strings.append(value)
            else:
                self.assertTrue(value is None or type(value) in (int, float), repr(value))
        counts = report['evaluation_counts']
        walk(counts)
        allowed = {'NBA', A, B, 'PR6A_SET_V1', 'OK', *counts['digests'].values(), *(c['set_sha256'] for c in counts['cells'])}
        names = {'format', 'as_of_utc', 'latest_receipt_utc', 'read_seconds', 'stop_reason', 'attempts', 'total',
                 'settled', 'pending', 'excluded', 'digests', 'all', ev.EXCLUSION_CODE, 'cells', 'league',
                 'model_digest', 'records', 'market', 'set_sha256', *ev.MARKET_CLASSES,
                 'market_fields', 'field_present', 'non_empty', 'include_overtime', 'settlement_scope',
                 'declared_scope', 'horizon', *(g[2] for g in ev.HORIZON_GROUPS), 'generation_lag', 'n',
                 'median_seconds', 'max_seconds'}
        self.assertEqual(set(strings) - allowed - names, set())

    def test_failure_reply_keeps_the_code_and_per_reason_inventory_and_shows_no_table(self):
        p = payload_for(self.games[1], 'c' * 64)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, START - 100, json.dumps(p, sort_keys=True), 'f' * 64))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, 'f' * 64, START - 99))
        sent = []
        with self.nba_list():
            asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
        text = ''.join(sent)
        self.assertIn('Hata: REPORT_SNAPSHOT_HASH_MISMATCH', text)
        self.assertIn('Salt-okunur kohort: NBA: tahmin', text)
        self.assertNotIn('SAYIM TABLOSU', text)

    def test_production_reader_without_counts_stops_the_reply(self):
        original = ev.EvaluationReader.read

        def without(self, *a, **k):
            report = original(self, *a, **k)
            report.pop('evaluation_counts')
            return report
        sent = []
        with self.nba_list(), patch.object(ev.EvaluationReader, 'read', without):
            asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
        text = ''.join(sent)
        self.assertIn('Hata: REPORT_EVALUATION_COUNTS_MISSING', text)
        self.assertNotIn('Sonuçlanmış n=', text)

    def test_other_reader_types_get_no_table(self):
        report = dict(status='VERIFIED_LIVE_REPORT', scope='REGULATION_ONLY', groups=[], forecasts=[],
                      unique_fixtures=0, pending=0)

        class Fake:
            def read(self, league, fixture_id):
                return copy.deepcopy(report)

        sent = []
        asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=Fake()), 'NBA'))
        self.assertNotIn('SAYIM TABLOSU', ''.join(sent))

    def test_one_reader_instance_refuses_a_concurrent_read(self):
        reader = ev.EvaluationReader(self.path)
        reader._busy.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, '^REPORT_EVALUATION_READER_BUSY$'):
                reader.read('NBA')
        finally:
            reader._busy.release()


class SingleCodeTests(TestCase):
    def report(self):
        f = lambda fx, m, actual: dict(league='NBA', fixture_id=fx, model_digest=m, actual=actual)
        return dict(forecasts=[f('f1', A, [1, 2]), f('f2', A, None)],
                    exclusions=[dict(league='NBA', fixture_id='f3', model_digest=A, reason=rx.CODE)])

    def notes(self, keys):
        return {k: dict(receipt_utc=100, start_utc=200, generated_utc=None, market='MARKET_LINE_MISSING',
                        fields=dict(field_present=False, non_empty=False,
                        include_overtime=False, settlement_scope=False, declared_scope=False)) for k in keys}

    def stats(self):
        return dict(read_seconds=0.01, stop_reason='OK', attempts=1)

    def keys(self):
        return [('NBA', 'f1', A), ('NBA', 'f2', A), ('NBA', 'f3', A)]

    def test_every_record_is_counted_once(self):
        c = ev.build_counts(self.report(), self.notes(self.keys()), self.stats(), 0)
        self.assertEqual((c['total'], c['settled'], c['pending'], c['excluded']), (3, 1, 1, 1))

    def test_a_record_both_in_the_report_and_excluded_stops(self):
        report = self.report()
        report['exclusions'][0]['fixture_id'] = 'f1'
        with self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_COUNT_SET_MISMATCH$'):
            ev.build_counts(report, self.notes(self.keys()[:2]), self.stats(), 0)

    def test_a_duplicated_exclusion_stops(self):
        report = self.report()
        report['exclusions'].append(dict(report['exclusions'][0]))
        with self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_COUNT_SET_MISMATCH$'):
            ev.build_counts(report, self.notes(self.keys()), self.stats(), 0)

    def test_notes_must_match_the_report_exactly(self):
        for keys in (self.keys()[:2], self.keys() + [('NBA', 'f9', A)]):
            with self.subTest(n=len(keys)), self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_COUNT_SET_MISMATCH$'):
                ev.build_counts(self.report(), self.notes(keys), self.stats(), 0)

    def test_an_exclusion_with_another_reason_stops(self):
        report = self.report()
        report['exclusions'][0]['reason'] = 'SOMETHING_ELSE'
        with self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_EXCLUSION_CODE$'):
            ev.build_counts(report, self.notes(self.keys()), self.stats(), 0)

    def test_missing_read_stats_stop(self):
        with self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_COUNT_SET_MISMATCH$'):
            ev.build_counts(self.report(), self.notes(self.keys()), None, 0)

    def test_receipt_before_prediction_clock_stops(self):
        notes = self.notes(self.keys())
        notes[self.keys()[0]]['generated_utc'] = 150
        with self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_CLOCK_ORDER$'):
            ev.build_counts(self.report(), notes, self.stats(), 0)

    def test_lag_uses_only_records_with_the_field(self):
        notes = self.notes(self.keys())
        notes[self.keys()[0]]['generated_utc'] = 40
        notes[self.keys()[1]]['generated_utc'] = 90
        lag = ev.build_counts(self.report(), notes, self.stats(), 0)['generation_lag']
        self.assertEqual(lag, dict(n=2, median_seconds=35.0, max_seconds=60))


class SetDigestTests(TestCase):
    def test_canonical_versioned_format(self):
        keys = [('NBA', 'f2', B), ('EUROCUP', 'f1', A)]
        body = b'PR6A_SET_V1\n' + b'\n'.join(sorted(f'{l}\t{f}\t{m}'.encode() for l, f, m in keys))
        self.assertEqual(ev.set_digest(keys), hashlib.sha256(body).hexdigest())
        self.assertEqual(ev.SET_FORMAT, 'PR6A_SET_V1')

    def test_order_independent_and_set_sensitive(self):
        keys = [('NBA', 'f1', A), ('NBA', 'f2', A), ('NBA', 'f1', B)]
        self.assertEqual(ev.set_digest(keys), ev.set_digest(list(reversed(keys))))
        self.assertNotEqual(ev.set_digest(keys), ev.set_digest(keys[:2]))
        self.assertEqual(ev.set_digest([]), hashlib.sha256(b'PR6A_SET_V1').hexdigest())

    def test_ambiguous_or_repeated_keys_are_refused(self):
        for keys in ([('NBA', 'f\t1', A)], [('NBA', 'f\n1', A)], [('NBA', 'f1', A)] * 2, [('NBA', 1, A)]):
            with self.subTest(keys=repr(keys)[:30]), self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_SET_KEY$'):
                ev.set_digest(keys)


class HorizonTests(TestCase):
    def test_bounds_are_fixed_lower_inclusive_upper_exclusive(self):
        cases = {0: '<2 saat', 7199: '<2 saat', 7200: '2–6 saat', 21599: '2–6 saat', 21600: '6–24 saat',
                 86399: '6–24 saat', 86400: '≥24 saat', 10 ** 7: '≥24 saat'}
        for seconds, label in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(ev.horizon_group(seconds), label)
        self.assertEqual([g[:2] for g in ev.HORIZON_GROUPS], [(0, 7200), (7200, 21600), (21600, 86400), (86400, None)])

    def test_invalid_horizons_stop(self):
        for value in (-1, 1.5, True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_HORIZON$'):
                ev.horizon_group(value)


class MarketTests(TestCase):
    def kind(self, *quotes, field=True):
        return ev.market_class(dict(market_snapshot=list(quotes)) if field else {})

    def test_record_classes(self):
        cases = [
            ((), 'MARKET_LINE_MISSING'),
            ((quote(include_overtime=False),), 'REGULATION_INDEPENDENT'),
            ((quote(settlement_scope='INCLUDING_OVERTIME'),), 'INCLUDING_OVERTIME'),
            ((quote(),), 'SCOPE_UNVERIFIED'),                                        # UNKNOWN carries no signal
            ((quote(include_overtime=True, settlement_scope='REGULATION_ONLY'),), 'SCOPE_UNVERIFIED'),
            ((quote(declared_scope='INCLUDING_OVERTIME', include_overtime=False),), 'SCOPE_UNVERIFIED'),
            ((quote(include_overtime=True), quote(include_overtime=False)), 'REGULATION_INDEPENDENT'),  # one regulation line
            ((quote(period='Q1', include_overtime=False),), 'MARKET_LINE_MISSING'),
            ((quote(line=0, include_overtime=False),), 'MARKET_LINE_MISSING'),
            ((quote(line=True, include_overtime=False),), 'MARKET_LINE_MISSING'),
            ((quote(line=float('nan'), include_overtime=False),), 'MARKET_LINE_MISSING'),
            ((quote(market='WINNER', line=0.0, include_overtime=False),), 'REGULATION_INDEPENDENT'),
            ((dict(payload='x'), 'y'), 'MARKET_LINE_MISSING'),
        ]
        for quotes, expected in cases:
            with self.subTest(quotes=repr(quotes)[:80]):
                self.assertEqual(self.kind(*quotes)[0], expected)
        self.assertEqual(self.kind(field=False)[0], 'MARKET_LINE_MISSING')

    def test_declared_only_regulation_is_its_own_class(self):
        cases = [
            ((quote(declared_scope='REGULATION_ONLY'),), 'REGULATION_DECLARED_ONLY'),        # today's İddaa quote
            ((quote(declared_scope='REGULATION_ONLY'), quote(declared_scope='REGULATION_ONLY', line=221.5)),
             'REGULATION_DECLARED_ONLY'),
            ((quote(declared_scope='REGULATION_ONLY', include_overtime=False),), 'REGULATION_INDEPENDENT'),
            ((quote(declared_scope='REGULATION_ONLY'), quote(settlement_scope='REGULATION_ONLY')),
             'REGULATION_INDEPENDENT'),                                                    # one independent line is enough
            ((quote(declared_scope='REGULATION_ONLY'), quote(settlement_scope='INCLUDING_OVERTIME')),
             'REGULATION_DECLARED_ONLY'),
            ((quote(declared_scope='INCLUDING_OVERTIME'),), 'INCLUDING_OVERTIME'),
        ]
        for quotes, expected in cases:
            with self.subTest(quotes=repr(quotes)[:80]):
                self.assertEqual(self.kind(*quotes)[0], expected)

    def test_only_independent_regulation_may_enter_14(self):
        self.assertEqual(set(ev.MARKET_14_CODES), set(ev.MARKET_CLASSES) - {'REGULATION_INDEPENDENT'})
        self.assertEqual(ev.MARKET_14_CODES['REGULATION_DECLARED_ONLY'], 'MARKET_SCOPE_DECLARED_ONLY')
        self.assertEqual(ev.MARKET_14_CODES['MARKET_LINE_MISSING'], 'MARKET_LINE_MISSING')
        self.assertEqual({ev.MARKET_14_CODES[k] for k in ('INCLUDING_OVERTIME', 'SCOPE_UNVERIFIED')},
                         {'MARKET_SCOPE_NOT_REGULATION'})

    def test_field_presence(self):
        fields = self.kind(quote(include_overtime=False, declared_scope='REGULATION_ONLY'))[1]
        self.assertEqual(fields, dict(field_present=True, non_empty=True, include_overtime=True,
                                      settlement_scope=False, declared_scope=True))
        self.assertEqual(self.kind(field=False)[1]['field_present'], False)


class MarketEndToEndTests(Base):
    def test_quotes_in_sealed_snapshots_are_counted_per_record(self):
        p = payload_for(self.games[1], 'c' * 64)
        p['market_snapshot'] = [quote(include_overtime=False), quote(settlement_scope='INCLUDING_OVERTIME')]
        q = payload_for(self.games[1], 'e' * 64)
        q['market_snapshot'] = [quote(declared_scope='REGULATION_ONLY')]                 # İddaa-style, declared only
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)
            self.ledger.commit(q)
        c = ev.EvaluationReader(self.path).read('NBA')['evaluation_counts']
        self.assertEqual(c['market'], dict(REGULATION_INDEPENDENT=1, REGULATION_DECLARED_ONLY=1, INCLUDING_OVERTIME=0,
                                           SCOPE_UNVERIFIED=0, MARKET_LINE_MISSING=3))
        self.assertEqual(c['market_fields']['field_present'], 2)
        text = ev.render_counts(c)
        self.assertIn("1.4'e girebilecek (yalnızca bağımsız alan): 1 · dışarıda: MARKET_SCOPE_DECLARED_ONLY 1 · "
                      "MARKET_SCOPE_NOT_REGULATION 0 · MARKET_LINE_MISSING 3", text)

    def test_zero_independent_records_are_shown_as_zero(self):
        q = payload_for(self.games[1], 'e' * 64)
        q['market_snapshot'] = [quote(declared_scope='REGULATION_ONLY')]
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(q)
        text = ev.render_counts(ev.EvaluationReader(self.path).read('NBA')['evaluation_counts'])
        self.assertIn('normal süre (bağımsız alan) 0 · normal süre (yayıncı beyanı; doğrulanmamış) 1', text)
        self.assertIn("1.4'e girebilecek (yalnızca bağımsız alan): 0", text)
        cell = next(line for line in text.splitlines() if line.startswith('NBA·' + 'e' * 8))
        self.assertIn(' · piy B0 YB1 U0 D0 Ç0 · ', cell)


class BoundedReadTests(Fixture):
    def test_read_deadline_stops_without_partial_result_and_releases_the_lock(self):
        class Slow(ev.EvaluationReader):
            def _row_seen(self):
                self.ticks[0] += 1.0                                                 # each row costs one second

        reader = Slow(self.path, clock=lambda: reader.ticks[0])
        reader.ticks = [0.0]
        threads = threading.active_count()
        # Progress handler effectively off: the explicit per-row check must stop the scan.
        with self.nba_list(), patch.object(ev, 'PROGRESS_OPS', 10 ** 9), \
                self.assertRaisesRegex(ValueError, '^REPORT_READ_DEADLINE$'):
            reader.read('NBA')
        self.assertEqual(reader.ticks[0], 1.0)                                       # stopped at the first late row
        self.assertEqual(threading.active_count(), threads)
        with sqlite3.connect(self.path, timeout=0) as db:                            # nobody holds a lock
            db.execute('BEGIN EXCLUSIVE')
            db.rollback()

    def test_progress_handler_interrupt_inside_sqlite_is_reported_as_the_deadline(self):
        ticks = [0.0]

        def clock():
            ticks[0] += 1.0                                                          # every reading costs one second
            return ticks[0]

        with self.nba_list(), patch.object(ev, 'PROGRESS_OPS', 1), \
                self.assertRaisesRegex(ValueError, '^REPORT_READ_DEADLINE$') as caught:
            ev.EvaluationReader(self.path, clock=clock).read('NBA')
        # Raised from SQLite's own interrupt (progress handler), not from an explicit check.
        self.assertIsInstance(caught.exception.__context__, sqlite3.OperationalError)
        with sqlite3.connect(self.path, timeout=0) as db:
            db.execute('BEGIN EXCLUSIVE')
            db.rollback()

    def test_concurrent_seal_succeeds_while_a_read_holds_its_lock(self):
        started, done = threading.Event(), threading.Event()

        class Paused(ev.EvaluationReader):
            first = True

            def _row_seen(self):
                if Paused.first:
                    Paused.first = False
                    started.set()
                    time.sleep(0.4)                                                  # hold the SHARED lock

        errors, results = [], []

        def read():
            try:
                with self.nba_list():
                    results.append(Paused(self.path).read('NBA'))
            except Exception as exc:  # noqa: BLE001 - recorded for the assertion
                errors.append(exc)
            done.set()

        t = threading.Thread(target=read)
        t.start()
        self.assertTrue(started.wait(5))
        p = payload_for(self.games[1], 'd' * 64)
        # Only the writer's clock is fixed (a global time.time patch would leak into the reader thread).
        began = time.monotonic()
        with patch.object(live_analysis_ledger, 'time', SimpleNamespace(time=lambda: START - 100)):
            _, created = self.ledger.commit(p)                                       # writer busy timeout is 1 s
        waited = time.monotonic() - began
        t.join(5)
        self.assertGreater(waited, 0.1)                                              # it really waited for the reader
        self.assertTrue(done.is_set())
        self.assertEqual(errors, [])
        self.assertTrue(created)
        self.assertEqual(results[0]['evaluation_counts']['total'], 7)                # the read's own snapshot

    def test_busy_writer_is_retried_within_the_total_budget(self):
        holder = sqlite3.connect(self.path, timeout=0, isolation_level=None, check_same_thread=False)
        holder.execute('BEGIN EXCLUSIVE')
        release = threading.Timer(0.3, holder.rollback)
        release.start()
        try:
            with self.nba_list():
                report = ev.EvaluationReader(self.path).read('NBA')
        finally:
            release.join()
            holder.close()
        self.assertEqual(report['evaluation_counts']['total'], 7)

    def test_busy_attempt_is_retried(self):
        holder = sqlite3.connect(self.path, timeout=0, isolation_level=None, check_same_thread=False)
        holder.execute('BEGIN EXCLUSIVE')
        release = threading.Timer(0.12, holder.rollback)
        release.start()
        try:
            with self.nba_list(), patch.object(ev, 'BUSY_SECONDS', 0.03):
                reader = ev.EvaluationReader(self.path)
                report = reader.read('NBA')
        finally:
            release.join()
            holder.close()
        self.assertEqual(report['evaluation_counts']['total'], 7)
        self.assertGreaterEqual(report['evaluation_counts']['attempts'], 2)

    def test_a_lock_that_is_never_released_fails_inside_the_total_budget(self):
        holder = sqlite3.connect(self.path, timeout=0, isolation_level=None)
        holder.execute('BEGIN EXCLUSIVE')
        start = time.monotonic()
        try:
            with self.nba_list(), self.assertRaises(sqlite3.OperationalError):
                ev.EvaluationReader(self.path).read('NBA')
        finally:
            holder.rollback()
            holder.close()
        self.assertLess(time.monotonic() - start, ev.TOTAL_READ_SECONDS + 1.0)

    def test_a_read_stopped_mid_fetch_releases_the_lock_while_its_exception_is_held(self):
        """The /accuracy failure path keeps the exception alive while diagnostics run; the lock must be free."""
        class Slow(ev.EvaluationReader):
            def _row_seen(self):
                self.ticks[0] += 1.0

        cases = [
            ('REPORT_READ_BYTES_LIMIT', lambda: patch.object(ev, 'MAX_READ_BYTES', 10), ev.EvaluationReader),
            ('REPORT_SCAN_LIMIT', lambda: patch.object(ev, 'MAX_ROWS', 2), ev.EvaluationReader),
            ('REPORT_PAYLOAD_LIMIT', lambda: patch.object(ev, 'RUNTIME_MAX_PAYLOAD_BYTES', 10), ev.EvaluationReader),
            ('REPORT_READ_DEADLINE', lambda: patch.object(ev, 'PROGRESS_OPS', 10 ** 9), Slow),
        ]
        for code, limit, cls in cases:
            with self.subTest(code=code):
                reader = cls(self.path, clock=lambda: getattr(reader, 'ticks', [0.0])[0])
                reader.ticks = [0.0]
                with self.nba_list(), limit():
                    try:
                        reader.read('NBA')
                    except ValueError as exc:
                        held = exc                                           # traceback (and frames) kept alive
                    else:
                        self.fail('read did not stop')
                self.assertEqual(str(held), code)
                with sqlite3.connect(self.path, timeout=0, isolation_level=None) as db:
                    db.execute('BEGIN EXCLUSIVE')                            # no wait: nobody holds a lock
                    db.execute('ROLLBACK')
                del held

    def test_limits_stay_below_the_writer_and_command_timeouts(self):
        self.assertLess(ev.HOLD_SECONDS, 1.0)
        writer = (ROOT / 'live_analysis_ledger.py').read_text()
        self.assertEqual(writer.count('timeout=1)'), 2)                               # the writer waits 1 s
        tree = ast.parse(inspect.getsource(diag.accuracy_command))
        waits = [c for c in ast.walk(tree) if isinstance(c, ast.Call) and getattr(c.func, 'attr', '') == 'wait_for'
                 and 'source.read' in ast.unparse(c.args[0])]
        self.assertEqual(len(waits), 1)
        outer = next(k.value.value for k in waits[0].keywords if k.arg == 'timeout')
        self.assertEqual(outer, 12)
        self.assertLessEqual(ev.TOTAL_READ_SECONDS * 2, outer)

    def test_no_write_open_and_the_archive_is_unchanged(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        seen, state = [], dict(active=False)

        def hook(event, args):
            if not state['active']:
                return
            if event == 'sqlite3.connect':
                seen.append(('connect', str(args[0])))
            elif event == 'open' and str(args[0]).startswith(str(self.path.parent)):
                mode, flags = args[1], args[2]
                writing = (isinstance(mode, str) and any(c in mode for c in 'wax+')) or (
                    isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
                if writing:
                    seen.append(('write', str(args[0])))
        sys.addaudithook(hook)
        with self.nba_list():
            state['active'] = True
            try:
                ev.EvaluationReader(self.path).read('NBA')
            finally:
                state['active'] = False
        self.assertTrue(seen)
        self.assertTrue(all(kind == 'connect' and value.endswith('?mode=ro') for kind, value in seen), seen)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), [self.path.name])


class ContractTests(Fixture):
    """EvaluationReader leans on RuntimeLedgerReports internals; a change there must not pass silently."""

    def test_parent_private_api_is_what_the_subclass_overrides(self):
        sig = lambda f: list(inspect.signature(f).parameters)
        self.assertEqual(sig(RuntimeLedgerReports._read_rows_once),
                         ['self', 'league', 'fixture_id', 'fit', 'archived_by', 'settled_only'])
        self.assertEqual(sig(RuntimeLedgerReports._read_rows),
                         ['self', 'league', 'fixture_id', 'fit', 'archived_by', 'settled_only'])
        self.assertEqual(sig(RuntimeLedgerReports._forecast_item),
                         ['self', 'row', 'include_release', 'include_shadow', 'include_probability'])
        source = inspect.getsource(RuntimeLedgerReports.read)
        self.assertIn('self._read_rows(code, fixture_id, fit, archived_by, settled_only)', source)
        self.assertIn('self._forecast_item(row,', source)

    def test_parent_query_code_is_pinned(self):
        # EvaluationReader._read_rows_once copies this query; if this pin changes, update the copy.
        digest = hashlib.sha256(inspect.getsource(RuntimeLedgerReports._read_rows_once).encode()).hexdigest()
        self.assertEqual(digest, PARENT_READ_ROWS_ONCE_SHA256)

    def test_same_rows_as_the_parent_for_every_filter(self):
        filters = [dict(), dict(league='NBA'), dict(fit=A), dict(archived_by=START - 100), dict(archived_by=START - 1000),
                   dict(fixture_id=self.games[0]['canonical_id']), dict(fixture_id=self.games[0]['provider_fixture_ids'][0]),
                   dict(settled_only=True), dict(league='EUROLEAGUE')]
        rows = []
        for f in filters:
            args = (f.get('league'), f.get('fixture_id'), f.get('fit'), f.get('archived_by'), f.get('settled_only', False))
            with self.subTest(**{k: str(v)[:10] for k, v in f.items()}):
                parent = RuntimeLedgerReports(self.path)._read_rows(*args)
                child = ev.EvaluationReader(self.path)._read_rows(*args)
                self.assertEqual(child, parent)
                rows.append(len(parent))
        self.assertEqual(rows[:2], [7, 7])
        self.assertIn(0, rows)                                                       # filters really filter

    def test_same_scan_limits_as_the_parent(self):
        for name, value in (('MAX_ROWS', 2), ('MAX_READ_BYTES', 10), ('RUNTIME_MAX_PAYLOAD_BYTES', 10)):
            with self.subTest(name=name):
                rr = sys.modules['hybrid_engine.runtime_reports']
                with patch.object(rr, name, value), patch.object(ev, name, value):
                    with self.assertRaises(ValueError) as parent:
                        RuntimeLedgerReports(self.path)._read_rows('NBA', None, None, None, False)
                    with self.assertRaises(ValueError) as child:
                        ev.EvaluationReader(self.path)._read_rows('NBA', None, None, None, False)
                    self.assertEqual(str(child.exception), str(parent.exception))


class RenderTests(TestCase):
    def counts(self, cells):
        cell = lambda i: dict(league='EUROLEAGUE', model_digest=f'{i:064x}', records=999, settled=333, pending=333,
                              excluded=333, market=dict(REGULATION_INDEPENDENT=999, REGULATION_DECLARED_ONLY=999,
                                                        INCLUDING_OVERTIME=999, SCOPE_UNVERIFIED=999,
                                                        MARKET_LINE_MISSING=999), set_sha256='f' * 64)
        return dict(format='PR6A_SET_V1', as_of_utc=NOW, latest_receipt_utc=NOW - 60, read_seconds=0.052,
                    stop_reason='OK', attempts=1, total=999, settled=333, pending=333, excluded=333,
                    digests={'all': 'a' * 64, 'settled': 'b' * 64, 'pending': 'c' * 64, ev.EXCLUSION_CODE: 'd' * 64},
                    cells=[cell(i) for i in range(cells)],
                    market=dict(REGULATION_INDEPENDENT=0, REGULATION_DECLARED_ONLY=1, INCLUDING_OVERTIME=2,
                                SCOPE_UNVERIFIED=3, MARKET_LINE_MISSING=4),
                    market_fields=dict(field_present=1, non_empty=1, include_overtime=1, settlement_scope=0,
                                       declared_scope=1),
                    horizon={'<2 saat': 1, '2–6 saat': 2, '6–24 saat': 3, '≥24 saat': 4},
                    generation_lag=dict(n=5, median_seconds=90, max_seconds=600))

    def test_table_always_fits_one_message(self):
        for n in (0, 1, 24, 36, 200):
            with self.subTest(cells=n):
                text = ev.render_counts(self.counts(n))
                self.assertLessEqual(len(text.encode('utf-16-le')) // 2, ev.TEXT_LIMIT)
                self.assertLessEqual(ev.TEXT_LIMIT, 4096)
                shown = text.count('\nEUROLEAGUE·')
                if n > shown:
                    self.assertIn(f'… gösterilmeyen {n - shown} hücre', text)

    def test_labels(self):
        text = ev.render_counts(self.counts(1))
        for label in ('yalnızca sayım; metrik, kalibrasyon ya da karşılaştırma değildir', 'okuma 0.052 sn', 'durma: OK',
                      'tek kod DECISION_B_EUROPE_EXCLUDED', 'raporun tamamını durdurur; kısmi tablo verilmez',
                      'anonimleştirme değildir', 'normal süre (bağımsız alan) 0',
                      'normal süre (yayıncı beyanı; doğrulanmamış) 1', "1.4'e girebilecek (yalnızca bağımsız alan): 0",
                      'MARKET_SCOPE_DECLARED_ONLY 1', 'MARKET_SCOPE_NOT_REGULATION 5', 'MARKET_LINE_MISSING 4',
                      'B normal süre (bağımsız alan)', 'YB normal süre (yayıncı beyanı)',
                      'alan bulunan 5/999 kayıt', 'medyan 1.5 dk', 'en büyük 10.0 dk'):
            self.assertIn(label, text)


PARENT_READ_ROWS_ONCE_SHA256 = '559205170d88439e80fcf74c865b13d4edc22878555ba55b2da7bbe90cee1d2e'


class VersionSpecificIntervalTextTests(TestCase):
    """Faz 4 step 4 (30.12.2026): the interval texts speak for old versions only."""

    def test_the_texts_make_no_general_claim_about_live_seals(self):
        from hybrid_engine.accuracy_view import LIVE_INTERVAL_NOTE
        self.assertTrue(LIVE_INTERVAL_NOTE.startswith('bu sürümün kayıtlarında üst düzey `intervals` alanı yok.'))
        self.assertNotIn('yazılmamaktadır', LIVE_INTERVAL_NOTE)
        head = ev.render_metrics(dict(cells=[]), None)
        self.assertNotIn('VERİ YOK (saklanmıyor; türetilmez)', head)
        self.assertIn('P10/P90 ve fark yüzdelikleri: eski sürüm kayıtlarında saklanmıyor (türetilmez); üst düzey '
                      '`intervals` alanı olan kayıtlarda saklanıyor, bu blokta henüz kullanılmıyor.', head)

    def test_the_pinned_coverage_code_reads_the_single_simulation_seal(self):
        from hybrid_engine.intervals import empirical_coverage
        from tests.test_simulation_replay_command import sealed_prediction
        prediction, _ = sealed_prediction()
        bands = prediction['multilayer']['covariance_simulation']['intervals']
        coverage = empirical_coverage([(bands, dict(home=[28, 27, 30, 26], away=[29, 25, 31, 27]))])
        self.assertEqual(set(coverage['markets']), set(bands['markets']))
        for cell in ('P25_P75', 'P10_P90', 'P05_P95'):
            self.assertEqual(coverage['markets']['TOTAL'][cell]['n'], 1)

