"""Pinned explicit exclusions in the runtime accuracy reader: exact, complete, fail closed."""
import hashlib
import json
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.archive_inventory as inv
from core.team_identity import digest
from hybrid_engine import report_exclusions as rx
from hybrid_engine.accuracy_view import render_versioned_accuracy
from hybrid_engine.unified_results_view import render_performance
from tests.test_archive_inventory import A, B, Base, empty_source_result, payload_for, raw_insert
from tests.test_season_archive_audit import NOW, START, nba
from season_archive_inventory import archive_catalog


def listing(text):
    """Numbered lines and summary exactly as /arsiv_envanteri LIG tam prints them."""
    rows = [l for l in text.splitlines() if l[:1].isdigit()]
    return tuple(rows), hashlib.sha256('\n'.join(rows).encode()).hexdigest()


@contextmanager
def pinned(lists, counts):
    with patch.object(rx, '_LISTS', tuple(lists)), patch.object(rx, 'EXPECTED_COUNTS', dict(counts)), \
            patch.object(rx, 'EXPECTED_TOTAL', sum(counts.values())):
        yield


def renumber(rows):
    total = len(rows)
    width = max(2, len(str(total)))
    out = tuple(f"{i:0{width}d}/{total:0{width}d} " + r.split(' ', 1)[1] for i, r in enumerate(rows, 1))
    return out, hashlib.sha256('\n'.join(out).encode()).hexdigest()


class ProductionListTests(TestCase):
    def test_pinned_list_is_the_verified_production_listing(self):
        keys = rx.entries()
        self.assertEqual(len(keys), 37)
        self.assertEqual({lg: sum(k[0] == lg for k in keys) for lg in ('EUROLEAGUE', 'EUROCUP')},
                         {'EUROLEAGUE': 27, 'EUROCUP': 10})
        self.assertEqual(rx.EUROLEAGUE_SUMMARY, 'f1fac0d89f7246c5da43e0b9eec372e5f8e9a835af0937c20e19d690361969df')
        self.assertEqual(rx.EUROCUP_SUMMARY, '1dd72322ab4d3fa7a6d1c23153a0006fe381d18c0d261a4326935bd59fc6f269')
        self.assertEqual({k[0] for k in keys} & {'NBA'}, set())

    def test_any_change_to_the_list_invalidates_it(self):
        lines = list(rx.EUROLEAGUE_LINES)
        edited = list(lines)
        edited[4] = edited[4][:-70] + ('0' if edited[4][-70] != '0' else '1') + edited[4][-69:]
        variants = dict(
            edited_char=tuple(edited), dropped=tuple(lines[:-1]), swapped=tuple([lines[1], lines[0]] + lines[2:]),
            duplicated=tuple(lines + [lines[-1]]))
        for name, variant in variants.items():
            with self.subTest(name):
                lists = (('EUROLEAGUE', variant, rx.EUROLEAGUE_SUMMARY), rx._LISTS[1])
                with self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_LIST_INVALID$'):
                    rx.entries(lists)
        # Re-pinning a dropped line with a fresh summary still fails the fixed count (27 / 37).
        rows, summary = renumber(lines[:-1])
        with self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_LIST_INVALID$'):
            rx.entries((('EUROLEAGUE', rows, summary), rx._LISTS[1]))

    def test_per_league_counts_are_fixed(self):
        # Move one EuroLeague line to EuroCup with fresh numbering and summaries: total stays 37.
        moved = rx.EUROLEAGUE_LINES[-1].replace(' EUROLEAGUE ', ' EUROCUP ', 1)
        euroleague = renumber(list(rx.EUROLEAGUE_LINES[:-1]))
        eurocup = renumber(list(rx.EUROCUP_LINES) + [moved])
        with self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_LIST_INVALID$'):
            rx.entries((('EUROLEAGUE', *euroleague), ('EUROCUP', *eurocup)))
        # Replace one line by a copy of another (count and total unchanged, fresh summary).
        copied = renumber(list(rx.EUROLEAGUE_LINES[:-1]) + [rx.EUROLEAGUE_LINES[0]])
        with self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_LIST_INVALID$'):
            rx.entries((('EUROLEAGUE', *copied), rx._LISTS[1]))

    def test_nba_report_is_complete_with_the_production_list(self):
        base = Base('setUp')
        base.setUp()
        try:
            base.settle()
            report = base.reader.read('NBA')
        finally:
            base.doCleanups()
        self.assertEqual((report['report_completeness'], report['excluded_count'], report['exclusions_present']),
                         ('COMPLETE', 0, False))


class ReaderExclusionTests(Base):
    def setUp(self):
        super().setUp()
        self.settle()
        self.g1 = empty_source_result(self, '401000125', 7, (A, B))
        self.g2 = empty_source_result(self, '401000126', 11, (A,))
        self.rows, self.summary = listing(inv.render_full_ids(self.run_inventory()))
        self.assertEqual(len(self.rows), 3)

    def nba_list(self, rows=None, summary=None):
        rows = self.rows if rows is None else rows
        return pinned([('NBA', rows, summary or hashlib.sha256('\n'.join(rows).encode()).hexdigest())],
                      {'NBA': len(rows)})

    def test_without_the_list_the_report_stops(self):
        with self.assertRaisesRegex(ValueError, '^REPORT_NATIVE_FINAL_REQUIRED$'):
            self.reader.read('NBA')

    def test_listed_records_are_excluded_and_reported(self):
        with self.nba_list():
            report = self.reader.read('NBA')
            everything = self.reader.read()
        self.assertEqual(report['status'], 'VERIFIED_LIVE_REPORT')
        self.assertEqual((report['exclusions_present'], report['excluded_count'], report['report_completeness']),
                         (True, 3, 'PARTIAL_WITH_EXCLUSIONS'))
        self.assertEqual(sorted((e['fixture_id'], e['model_digest']) for e in report['exclusions']),
                         sorted([(self.g1['canonical_id'], A), (self.g1['canonical_id'], B), (self.g2['canonical_id'], A)]))
        self.assertTrue(all(e['reason'] == rx.CODE for e in report['exclusions']))
        self.assertEqual(sum(g['n'] for g in report['groups']), 3)            # the 3 valid settled records only
        self.assertNotIn(self.g1['canonical_id'], {f['fixture_id'] for f in report['forecasts']})
        self.assertEqual(everything['excluded_count'], 3)

    def test_an_unconsumed_entry_stops_the_report(self):
        # A fourth, well-formed entry that matches nothing in the archive (36/37-style).
        extra = self.rows[0].replace(A, 'e' * 64)
        rows, summary = renumber(list(self.rows) + [extra])
        with self.nba_list(rows, summary), self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_NOT_CONSUMED$'):
            self.reader.read('NBA')

    def test_an_unlisted_record_with_the_same_code_stops_the_report(self):
        rows, summary = renumber(list(self.rows[:2]))
        with self.nba_list(rows, summary), self.assertRaisesRegex(ValueError, '^REPORT_NATIVE_FINAL_REQUIRED$'):
            self.reader.read('NBA')

    def test_another_invalid_record_stops_the_report(self):
        p = payload_for(self.games[1], 'c' * 64)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, START - 100, json.dumps(p, sort_keys=True), 'f' * 64))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, 'f' * 64, START - 99))
        with self.nba_list(), self.assertRaisesRegex(ValueError, '^LIVE_SNAPSHOT_HASH_MISMATCH$'):
            self.reader.read('NBA')

    def test_listed_key_failing_with_another_code_is_not_excluded(self):
        # A listed key whose record fails earlier (stored forecast hash mismatch) on a match
        # whose result source is empty: only REPORT_NATIVE_FINAL_REQUIRED may be excluded.
        p = payload_for(self.g1, 'c' * 64)
        p.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, START - 100, json.dumps(p, sort_keys=True), 'f' * 64))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', p['fixture_id'], 'c' * 64, 'f' * 64, START - 99))
        result_sha = next(r.split()[5] for r in self.rows if r.split()[2] == self.g1['canonical_id'])
        forged = f"04/04 NBA {self.g1['canonical_id']} {'c' * 64} {'f' * 64} {result_sha} {rx.CODE}"
        rows, summary = renumber(list(self.rows) + [forged])
        with self.nba_list(rows, summary), self.assertRaisesRegex(ValueError, '^LIVE_SNAPSHOT_HASH_MISMATCH$'):
            self.reader.read('NBA')

    def test_listed_key_with_a_non_empty_source_is_not_excluded(self):
        # Same reader code, but the stored native source is not empty: not the listed defect.
        event = nba('401000127')
        for i, t in enumerate(event['competitions'][0]['competitors']):
            t['team']['id'] = str(i + 15)
        with patch('time.time', return_value=NOW):
            g = archive_catalog({'events': [event]}, provider='ESPN', observed_at_utc=NOW - 1,
                                ingested_at_utc=NOW)['payload']['fixtures'][0]
        self.commit(g, A)
        other = nba('401000999')                                              # a different game
        r = dict(record_type='VERIFIED_FINAL_RESULT', league='NBA', fixture_id=g['canonical_id'], scope='REGULATION_ONLY',
                 actual=[115, 109], final_with_ot=[115, 109], periods=dict(home=[25, 30, 30, 30], away=[25, 28, 28, 28]),
                 source_catalog_sha256='0' * 64, observed_at_utc=NOW - 1, ingested_at_utc=NOW,
                 source_fixture=[other], source_fixture_sha256=digest([other]))
        raw_insert(self.path, 'INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
                   ('NBA', g['canonical_id'], 'REGULATION_ONLY', json.dumps(r, sort_keys=True), digest(r)))
        report = self.run_inventory()
        rec = next(x for x in report['records'] if x['fixture'] == g['canonical_id'])
        self.assertNotEqual(rec['reason'], rx.CODE)                           # the probe does not call it EMPTY_PAYLOAD
        forged = f"04/04 NBA {rec['fixture']} {rec['model']} {rec['snapshot_sha256']} {rec['result_sha256']} {rx.CODE}"
        rows, summary = renumber(list(self.rows) + [forged])
        with self.nba_list(rows, summary), self.assertRaisesRegex(ValueError, '^REPORT_NATIVE_FINAL_REQUIRED$'):
            self.reader.read('NBA')

    def test_filtered_reads_never_exclude(self):
        with self.nba_list():
            for kwargs in (dict(fixture_id=self.g1['canonical_id']), dict(fit=A), dict(archived_by=NOW)):
                with self.subTest(**{k: str(v)[:8] for k, v in kwargs.items()}):
                    with self.assertRaisesRegex(ValueError, '^REPORT_NATIVE_FINAL_REQUIRED$'):
                        self.reader.read('NBA', **kwargs)
            clean = self.reader.read('NBA', fixture_id=self.games[1]['canonical_id'])
        self.assertEqual((clean['report_completeness'], clean['excluded_count']), ('FILTERED_QUERY', 0))

    def test_scope_is_per_league(self):
        foreign = f"01/01 EUROLEAGUE {'1' * 64} {'2' * 64} {'3' * 64} {'4' * 64} {rx.CODE}"
        lists = [('NBA', self.rows, self.summary), ('EUROLEAGUE', (foreign,), hashlib.sha256(foreign.encode()).hexdigest())]
        with pinned(lists, {'NBA': 3, 'EUROLEAGUE': 1}):
            self.assertEqual(self.reader.read('NBA')['excluded_count'], 3)        # the EuroLeague entry is out of scope
            self.assertEqual(self.reader.read('EUROCUP')['report_completeness'], 'COMPLETE')
            with self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_NOT_CONSUMED$'):
                self.reader.read()                                               # all leagues: every entry required

    def test_invalid_list_stops_every_read(self):
        with pinned([('NBA', self.rows, '0' * 64)], {'NBA': 3}):
            for kwargs in (dict(), dict(fixture_id=self.games[1]['canonical_id'])):
                with self.subTest(**kwargs), self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_LIST_INVALID$'):
                    self.reader.read('NBA', **kwargs)

    def test_probe_independently_labels_every_excluded_record_with_the_exact_code(self):
        report = self.run_inventory()
        with self.nba_list():
            excluded = {(e['fixture_id'], e['model_digest']) for e in self.reader.read('NBA')['exclusions']}
        labels = {(r['fixture'], r['model']): r['reason'] for r in report['records'] if r['status'] == inv.EXCLUDED}
        self.assertEqual(set(labels), excluded)
        self.assertEqual(set(labels.values()), {rx.CODE})

    def test_partial_report_is_labelled_everywhere(self):
        with self.nba_list():
            report = self.reader.read('NBA')
            text = render_versioned_accuracy(report, A)
            performance = render_performance({'NBA': report, 'EUROLEAGUE': self.reader.read('EUROLEAGUE'),
                                              'EUROCUP': self.reader.read('EUROCUP')})
            inventory = inv.render(self.run_inventory(), A)
        lines = text.splitlines()
        notice = next(i for i, l in enumerate(lines) if l.startswith('KISMİ RAPOR (PARTIAL_WITH_EXCLUSIONS): Bu rapor tam '
                                                                     'arşiv performansı değildir. Açık hariç tutma listesindeki 3 kayıt'))
        self.assertLess(notice, next(i for i, l in enumerate(lines) if 'ÇALIŞAN SÜRÜM' in l))   # before any metric
        self.assertEqual(lines[1:5], ['Arşivdeki makbuzlu tahmin kaydı: 6 | maç: 4 | lig·sürüm çifti: 2',
                                      'Rapor kapsamındaki tahmin kaydı: 3 | maç: 2 | sonucu beklenen tahmin: 0',
                                      'Hariç tutulan tahmin kaydı: 3 | maç: 2',
                                      'Sonuçlanmış tahmini olan lig·sürüm çifti: 2 (aşağıdaki metrik blokları bu çiftlerindir; aynı MODEL_DIGEST her ligde ayrı sayılır)'])
        self.assertIn('Hariç tutulan (lig · sürüm): NBA 3 (aaaaaaaa 2, bbbbbbbb 1)', text)
        self.assertIn('NOT_CALIBRATED', text)
        self.assertIn('KISMİ (PARTIAL_WITH_EXCLUSIONS): 3 kayıt açık hariç tutma listesiyle', performance)
        self.assertIn('NOT_CALIBRATED', performance)
        self.assertIn('üretilebilir — KISMİ (PARTIAL_WITH_EXCLUSIONS): 3 kayıt açık hariç tutma listesiyle dışarıda', inventory)
        self.assertIn(f'{rx.CODE} · sonuç · 3 · açık listede 3', inventory)

    def test_inventory_never_reports_producible_without_a_verified_report(self):
        for status in ('NO_VERIFIED_LIVE_SCHEMA', 'ARCHIVE_UNAVAILABLE', None):
            with self.subTest(status=status), self.nba_list(), \
                    patch.object(type(self.reader), 'read', lambda *a, **k: dict(status=status, groups=[], forecasts=[])):
                text = inv.render(self.run_inventory(), A)
            self.assertIn(f"ÜRETİLEMEZ — okuyucu hatası {status or 'REPORT_STATUS_MISSING'}", text)
            self.assertNotIn('üretilebilir', text)

    def test_inventory_verdict_when_the_reader_raises(self):
        text = inv.render(self.run_inventory(), A)                            # no list: the reader stops
        self.assertIn('ÜRETİLEMEZ — okuyucu hatası REPORT_NATIVE_FINAL_REQUIRED', text)
        self.assertNotIn('üretilebilir', text)


class PredictionsReaderTests(Base):
    """/predictions reads through the runtime reader and names the explicit exclusions."""

    def setUp(self):
        super().setUp()
        self.settle()
        self.g1 = empty_source_result(self, '401000125', 7, (A, B))
        self.g2 = empty_source_result(self, '401000126', 11, (A,))
        self.rows, self.summary = listing(inv.render_full_ids(self.run_inventory()))

    def nba_list(self):
        return pinned([('NBA', self.rows, self.summary)], {'NBA': len(self.rows)})

    def run_predictions(self, bot_data, args=('NBA',)):
        import asyncio
        from types import SimpleNamespace
        from hybrid_engine import production_parity as parity
        sent = []
        async def reply_text(text, **kwargs):
            sent.append(text)
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))
        context = SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data=bot_data))
        asyncio.run(parity.predictions_command(update, context))
        return '\n'.join(sent)

    def test_pinned_reader_stops_at_a_listed_exclusion(self):
        from ledger_reports import LedgerReports
        with self.nba_list():
            with self.assertRaisesRegex(ValueError, '^REPORT_NATIVE_FINAL_REQUIRED$'):
                LedgerReports(self.path).read('NBA')                    # the live /predictions failure
            text = self.run_predictions({'ledger_reports': LedgerReports(self.path)})
        self.assertEqual(text, 'Doğrulanmış üretim tahmin arşivi okunamadı. Kayıt uydurulmadı veya değiştirilmedi.')

    def test_runtime_reader_lists_and_names_the_exclusions(self):
        from ledger_reports import LedgerReports
        with self.nba_list():
            text = self.run_predictions({'ledger_reports': LedgerReports(self.path), 'accuracy_reports': self.reader})
        lines = text.splitlines()
        self.assertEqual(lines[0], 'ZEYNAL | KAYITLI NBA TAHMİNLERİ | Normal süre')
        self.assertEqual(lines[1], 'Maç: 2 | Tahmin: 3 | Sonuç bekleyen: 0')          # the 3 valid records only
        self.assertEqual(lines[3], 'KISMİ RAPOR (PARTIAL_WITH_EXCLUSIONS): 3 kayıt açık hariç tutma listesiyle '
                                   'bu listeye alınmadı (sonuç satırında resmî maç verisi boş); kayıtlar değiştirilmedi.')
        self.assertEqual(text.count('Durum: SONUÇ DOĞRULANDI'), 3)
        self.assertNotIn(self.g1['canonical_id'], text)
        self.assertNotIn(self.g2['canonical_id'], text)

    def test_no_partial_line_without_exclusions(self):
        # Same archive minus the empty-source rows: the plain three-record report.
        from hybrid_engine.predictions_command import render_predictions
        with self.nba_list():
            report = self.reader.read('NBA')
        report = dict(report, exclusions_present=False, excluded_count=0, exclusions=[], report_completeness='COMPLETE')
        self.assertNotIn('KISMİ', '\n'.join(render_predictions(report, 1, 'NBA')))


class PredictionsPartialRenderTests(TestCase):
    """Render boundaries of the KISMİ line in /predictions (behaviour of render_predictions only)."""

    PARTIAL = dict(status='VERIFIED_LIVE_REPORT', pending=0, exclusions_present=True,
                   report_completeness='PARTIAL_WITH_EXCLUSIONS')

    @staticmethod
    def row(i):
        return dict(fixture_start_utc=1_800_000_000 + i, fixture_id=f'f{i}', model_digest='a' * 64,
                    provider_fixture_ids=[f'E2026_{i + 1}'], home='Home', away='Away', created_utc=1_799_999_000,
                    first_archived_at_utc=1_799_999_001, prediction_generated_at_utc=1_799_999_000,
                    prediction=[100.0, 99.0], model_version='M', actual=[101, 98], final_with_ot=None)

    def test_partial_line_is_on_every_page(self):
        from hybrid_engine.predictions_command import render_predictions
        report = dict(self.PARTIAL, excluded_count=27, forecasts=[self.row(i) for i in range(30)], unique_fixtures=30)
        expected = ('KISMİ RAPOR (PARTIAL_WITH_EXCLUSIONS): 27 kayıt açık hariç tutma listesiyle bu listeye alınmadı '
                    '(sonuç satırında resmî maç verisi boş); kayıtlar değiştirilmedi.')
        for page in (1, 2):
            lines = '\n'.join(render_predictions(report, page, 'EUROLEAGUE')).splitlines()
            self.assertEqual(lines[2], f'Sayfa {page}/2 | Salt okunur arşiv; yeni tahmin üretilmedi.')
            self.assertEqual(lines[3], expected)

    def test_all_excluded_shows_partial_line_and_empty_list(self):
        from hybrid_engine.predictions_command import render_predictions
        report = dict(self.PARTIAL, excluded_count=10, forecasts=[], unique_fixtures=0)
        self.assertEqual('\n'.join(render_predictions(report, 1, 'EUROCUP')).splitlines(), [
            'ZEYNAL | KAYITLI EUROCUP TAHMİNLERİ | Normal süre',
            'Maç: 0 | Tahmin: 0 | Sonuç bekleyen: 0',
            'Sayfa 1/1 | Salt okunur arşiv; yeni tahmin üretilmedi.',
            'KISMİ RAPOR (PARTIAL_WITH_EXCLUSIONS): 10 kayıt açık hariç tutma listesiyle bu listeye alınmadı '
            '(sonuç satırında resmî maç verisi boş); kayıtlar değiştirilmedi.',
            'Doğrulanmış, kalıcı EUROCUP tahmini bulunamadı.'])
