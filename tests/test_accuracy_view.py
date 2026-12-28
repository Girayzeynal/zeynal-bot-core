"""Version-separated /accuracy view: display only, never pools or relabels versions."""
import ast
import asyncio
import copy
import hashlib
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine.accuracy_view import render_versioned_accuracy
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from ledger_reports import render_accuracy
from live_analysis_ledger import LiveAnalysisLedger
from prediction_ledger import PredictionLedger, PredictionRecord
from season_archive_inventory import archive_catalog
from tests.test_accuracy_runtime_reader import DICT_PERIODS, context, update
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START

ROOT = Path(__file__).resolve().parents[1]
BANDS = dict(status='OK', scope='REGULATION_ONLY', scenarios=20000,
             markets=dict(TOTAL=dict(p05=150.0, p10=160.0, p25=170.0, p50=180.0, p75=190.0, p90=200.0, p95=300.0)))


def ledger(path, versions):
    """versions: list of (digest_char, created_offset, with_intervals, with_quarters) on one real fixture."""
    PredictionLedger(str(path)).record_prediction(PredictionRecord('legacy', 'NBA', START - 9999, 100, 100, None))
    store = LiveAnalysisLedger(path)
    with patch('time.time', return_value=NOW):
        bundle = archive_catalog({'events': [nba()]}, provider='ESPN', observed_at_utc=NOW - 1, ingested_at_utc=NOW)
    g = bundle['payload']['fixtures'][0]
    for char, offset, intervals, quarters in versions:
        p = live_payload(START)
        p.update(fixture_id=g['canonical_id'], scope='REGULATION_ONLY', model_digest=char * 64,
                 model_version='SYNTHETIC_V' + char,
                 input_clocks=[dict(observed_at_utc=START - 300, ingested_at_utc=START - 299)])
        p['prediction'] = dict(home=110.0, away=100.0, **(DICT_PERIODS if quarters else {}))
        if intervals:
            p['intervals'] = copy.deepcopy(BANDS)
        p['home']['official_name'] = 'Synthetic Home'
        p['away']['official_name'] = 'Synthetic Away'
        with patch('time.time', return_value=START - 200 + offset):
            store.commit(p)
    with patch('time.time', return_value=NOW):
        store.reconcile(bundle, trusted_sha256=bundle['sha256'])
    return path


def numbers(line):
    return re.findall(r'(MAE|RMSE|Toplam MAE) ([0-9.]+)', line)


class Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def report(self, versions, name='a.sqlite'):
        self.path = ledger(self.dir / name, versions)
        return RuntimeLedgerReports(self.path).read('NBA')


class RunningVersionTests(Base):
    VERSIONS = [('0', 0, True, True), ('1', 10, True, True), ('2', 20, False, False)]

    def test_running_version_is_selected_by_digest_and_shown_with_its_own_numbers(self):
        report = self.report(self.VERSIONS)
        text = render_versioned_accuracy(report, '1' * 64)
        self.assertIn('NBA · ÇALIŞAN SÜRÜM 11111111 · SYNTHETIC_V1', text)
        self.assertEqual(text.count('ÇALIŞAN SÜRÜM'), 1)
        self.assertNotIn('ÇALIŞAN SÜRÜM 0', text)
        self.assertNotIn('ÇALIŞAN SÜRÜM 2', text)

    def test_running_version_without_results_is_never_given_another_versions_results(self):
        report = self.report(self.VERSIONS)
        text = render_versioned_accuracy(report, 'f' * 64)
        self.assertIn('ÇALIŞAN SÜRÜM ffffffff: henüz sonucu doğrulanmış tahmini yok. '
                      'Aşağıdaki değerler çalışan sürümün performansı değildir.', text)
        self.assertIn('SON SONUÇLANMIŞ ESKİ SÜRÜM 22222222 · SYNTHETIC_V2 (çalışan sürüm değil)', text)
        for line in text.splitlines():
            if 'ÇALIŞAN SÜRÜM' in line:
                self.assertNotRegex(line, r'n=|MAE')
        self.assertNotIn('ÇALIŞAN SÜRÜM 2', text)

    def test_unknown_running_digest_labels_no_version_as_running(self):
        text = render_versioned_accuracy(self.report(self.VERSIONS), None)
        self.assertIn('ÇALIŞAN SÜRÜM belirlenemedi; hiçbir sürüm çalışan sürüm olarak gösterilmedi.', text)
        self.assertNotRegex(text, r'ÇALIŞAN SÜRÜM [0-9a-f]{8}')

    def test_past_versions_are_ordered_by_latest_archive_time_newest_first(self):
        text = render_versioned_accuracy(self.report(self.VERSIONS), '1' * 64)
        past = text.split('DİĞER ESKİ SÜRÜMLER')[1]
        self.assertLess(past.index('22222222'), past.index('00000000'))
        self.assertIn('tahmin arşiv tarihi: ', past)

    def test_versions_are_kept_apart_and_never_pooled(self):
        report = self.report(self.VERSIONS)
        text = render_versioned_accuracy(report, '1' * 64)
        self.assertIn('Sonuçlanmış tahmini olan lig·sürüm çifti: 3', text)
        self.assertIn('toplanamaz', text)
        shown = sum(int(n) for n in re.findall(r'Sonuçlanmış n=(\d+)', text))
        self.assertEqual(shown, 1)                       # only the running block carries a detail n

    def test_command_uses_the_view_with_the_live_model_digest(self):
        from hybrid_engine import ledger_report_diagnostics as diag
        import verified_analysis
        self.assertEqual(diag._running_model_digest(), verified_analysis.MODEL_DIGEST)
        report = self.report(self.VERSIONS)
        reader = RuntimeLedgerReports(self.path)
        sent = []
        with patch.object(diag, '_running_model_digest', return_value='0' * 64):
            asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=reader), 'NBA'))
        text = '\n'.join(sent)
        self.assertIn('NBA · ÇALIŞAN SÜRÜM 00000000 · SYNTHETIC_V0', text)
        self.assertEqual(report['groups'], RuntimeLedgerReports(self.path).read('NBA')['groups'])


class DenominatorTests(Base):
    def test_coverage_shows_both_denominators_and_pinned_counts(self):
        report = self.report([('1', 0, True, True)])
        text = render_versioned_accuracy(report, '1' * 64)
        pinned = render_accuracy(report)
        for name, label in (('P25_P75', 'P25–P75'), ('P05_P95', 'P05–P95')):
            c = report['groups'][0]['details']['coverage']['markets']['TOTAL'][name]
            self.assertIn(f"Toplam {label}: {c['hits']}/{c['n']} kapsandı | aralığı olan {c['n']} / sonuçlanmış 1 | "
                          f"gözlenen {c['observed_coverage']:.3f} | Wilson95 "
                          f"[{c['wilson_95'][0]:.3f}, {c['wilson_95'][1]:.3f}]", text)
            self.assertIn(f"Toplam {name}: {c['hits']}/{c['n']} |", pinned)

    def test_missing_intervals_are_not_shown_as_zero_coverage(self):
        report = self.report([('1', 0, False, True)])
        text = render_versioned_accuracy(report, '1' * 64)
        self.assertIn('Toplam P25–P75: aralık verisi yok (sonuçlanmış 1); kapsama hesaplanmadı.', text)
        self.assertIn('Toplam P05–P95: aralık verisi yok (sonuçlanmış 1); kapsama hesaplanmadı.', text)
        self.assertNotRegex(text, r'0/\d+ kapsandı|gözlenen 0\.000')

    def test_period_lines_carry_their_own_sample_size(self):
        report = self.report([('1', 0, True, True)])
        text = render_versioned_accuracy(report, '1' * 64)
        self.assertIn('Çeyrek toplamı MAE (çeyrek tahmini olan 1 / sonuçlanmış 1): 1Q ', text)
        no_quarters = render_versioned_accuracy(self.report([('1', 0, True, False)], 'b.sqlite'), '1' * 64)
        self.assertIn('Çeyrek toplamı MAE: çeyrek tahmini olan kayıt yok (sonuçlanmış 1)', no_quarters)
        unequal = copy.deepcopy(report)
        unequal['groups'][0]['details']['period_totals']['4Q']['n'] = 0
        self.assertIn('4Q ', render_versioned_accuracy(unequal, '1' * 64))
        self.assertRegex(render_versioned_accuracy(unequal, '1' * 64), r'1Q [0-9.]+ \(n=1\).*4Q [0-9.]+ \(n=0\)')


class FidelityTests(Base):
    def test_numbers_equal_the_pinned_report(self):
        report = self.report([('1', 0, True, True)])
        view = render_versioned_accuracy(report, '1' * 64)
        pinned = render_accuracy(report)
        pinned_line = next(l for l in pinned.splitlines() if l.startswith('NBA ') and 'MAE' in l)
        view_line = next(l for l in view.splitlines() if l.startswith('Sonuçlanmış n='))
        self.assertEqual(numbers(pinned_line), numbers(view_line)[:3])
        for part in ('Bias', 'Toplam RMSE', 'Çeyrek toplamı MAE', 'Toplam %90 interval skoru'):
            p = next(l for l in pinned.splitlines() if part in l)
            label = {'Bias': 'Takım skoru bias'}.get(part, part)          # Faz 2.3: the view names whose bias it is
            v = next(l for l in view.splitlines() if label in l)
            self.assertEqual(re.findall(r'[0-9]+\.[0-9]+', p.split(part, 1)[1])[:4 if 'Çeyrek' in part else 1],
                             re.findall(r'[0-9]+\.[0-9]+', v.split(label, 1)[1].split('):')[-1])[:4 if 'Çeyrek' in part else 1])

    def test_error_review_section_differs_from_the_pinned_text_only_in_headings_and_the_coverage_line(self):
        # Version-identity slice (28.12.2026): same review call, groups, case lines and shares;
        # each group heading additionally carries the MODEL_DIGEST prefix and model version.
        # Coverage-line slice (28.12.2026): one added line before the closing note.
        report = self.report([('0', 0, True, True), ('1', 10, True, True)])
        import hybrid_engine.forecast_error_review as fer
        calls = []
        settled = [f for f in report['forecasts'] if f.get('actual') is not None]
        groups = []
        for c in '10':
            rows = [f for f in settled if f['model_digest'] == c * 64]
            cases = [dict(fixture_id=f['fixture_id'], home=f'Ev{k}', away=f'Dep{k}',
                          signed_total_error=(-1) ** k * (12.5 - k)) for k, f in enumerate(rows)]
            groups.append(dict(cohort=dict(league='NBA', season='2026/2027', model_version='V_TEST',
                                           model_digest=c * 64),
                               n=len(cases), day_clusters=1, cases=cases, top_three_squared_error_share=.75))
        self.assertTrue(all(g['n'] for g in groups))

        def review(forecasts, asof_utc):
            calls.append((forecasts, asof_utc))
            return dict(groups=groups)
        with patch('time.time', return_value=NOW + 86400), patch.object(fer, 'review', review):
            view = render_versioned_accuracy(report, '1' * 64)
            pinned = render_accuracy(report)
        self.assertEqual(calls[0], calls[1])            # same forecasts, same clock
        self.assertIs(calls[0][0], report['forecasts'])
        marker = 'HATA İNCELEMESİ'
        v, p = view[view.index(marker):].splitlines(), pinned[pinned.index(marker):].splitlines()
        coverage = f'Hata incelemesi kapsamı: {len(settled)}/{len(settled)} sonuçlanmış kayıt'
        self.assertEqual(v[-3], coverage)                # just before the two closing notes
        del v[-3]
        self.assertEqual(len(v), len(p))
        headings = 0
        for a, b in zip(v, p):
            m = re.fullmatch(r'(\S+) · Sonuç (\d+) · Gün kümesi (\d+)', b)
            if m is None:
                self.assertEqual(a, b)                  # case lines, shares, notes: byte-identical
                continue
            headings += 1
            char = '1' if headings == 1 else '0'
            self.assertEqual(a, f'{m[1]} · {char * 8} · V_TEST · Sonuç {m[2]} · Gün kümesi {m[3]}')
        self.assertEqual(headings, 2)

    def test_non_verified_status_falls_back_to_the_pinned_text(self):
        report = dict(status='NO_VERIFIED_LIVE_SCHEMA', groups=[], forecasts=[])
        self.assertEqual(render_versioned_accuracy(report, '1' * 64), render_accuracy(report))

    def test_reads_and_render_do_not_modify_the_archive(self):
        report = self.report([('1', 0, True, True)])
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        from hybrid_engine.ledger_report_diagnostics import accuracy_command
        for _ in range(2):
            asyncio.run(accuracy_command(update([]), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
        render_versioned_accuracy(report, '1' * 64)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)


class PathPreservationTests(Base):
    def test_harness_and_europe_readers_keep_the_pinned_text(self):
        from hybrid_engine.ledger_report_diagnostics import accuracy_command
        report = self.report([('0', 0, True, True), ('1', 10, True, True)])

        class Reader:
            def read(self, league, fixture):
                return report
        sent = []
        with patch('time.time', return_value=NOW + 86400):
            asyncio.run(accuracy_command(update(sent), context(ledger_reports=Reader()), 'NBA'))
            expected = render_accuracy(report)
        self.assertEqual('\n'.join(sent), expected)
        self.assertNotIn('ÇALIŞAN SÜRÜM', expected)

    def test_view_module_only_formats(self):
        tree = ast.parse((ROOT / 'hybrid_engine/accuracy_view.py').read_text(encoding='utf-8'))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported |= {f'{node.module}.{a.name}' for a in node.names}
        self.assertEqual(imported, {'datetime.datetime', 'time', 'zoneinfo.ZoneInfo', 'ledger_reports.render_accuracy',
                                    'hybrid_engine.forecast_error_review.review'})
        calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertFalse(calls & {'open', 'exec', 'eval'})


class ArchiveDateTests(Base):
    """Archive range and version order use every forecast's created_utc, pending ones included."""

    def with_newer_pending(self, report, char, seconds):
        out = copy.deepcopy(report)
        row = next(r for r in out['forecasts'] if r['model_digest'] == char * 64)
        pending = dict(copy.deepcopy(row), actual=None, created_utc=row['created_utc'] + seconds,
                       fixture_id='PENDING_' + char)
        for key in ('actual_periods', 'final_with_ot', 'label_available_utc'):
            pending.pop(key, None)
        out['forecasts'].append(pending)
        return out

    def test_newer_pending_forecast_moves_its_version_up_and_extends_its_range(self):
        # A settled earlier than B, but A has a newer pending forecast than B's latest record.
        report = self.report([('a', 0, True, True), ('b', 20, True, True), ('1', 10, True, True)])
        before = render_versioned_accuracy(report, '1' * 64).split('DİĞER ESKİ SÜRÜMLER')[1]
        self.assertLess(before.index('bbbbbbbb'), before.index('aaaaaaaa'))
        later = self.with_newer_pending(report, 'a', 2 * 86400)
        after = render_versioned_accuracy(later, '1' * 64).split('DİĞER ESKİ SÜRÜMLER')[1]
        self.assertLess(after.index('aaaaaaaa'), after.index('bbbbbbbb'))
        a_line = next(l for l in after.splitlines() if l.startswith('aaaaaaaa'))
        self.assertIn('tahmin arşiv tarihi: 26.10.2026 – 28.10.2026', a_line)

    def test_pending_forecast_is_counted_in_the_detail_block_range_and_pending(self):
        report = self.report([('1', 0, True, True)])
        later = self.with_newer_pending(report, '1', 2 * 86400)
        text = render_versioned_accuracy(later, '1' * 64)
        self.assertIn('tahmin arşiv tarihi: 26.10.2026 – 28.10.2026 | sonuç bekleyen: 1', text)

    def test_settled_metrics_are_unchanged_by_pending_forecasts(self):
        report = self.report([('1', 0, True, True), ('2', 20, True, True)])
        later = self.with_newer_pending(report, '1', 2 * 86400)
        self.assertEqual(later['groups'], report['groups'])

        def metric_lines(text):
            return [l for l in text.splitlines()
                    if l.startswith(('Sonuçlanmış n=', 'Toplam P', 'Toplam %90', 'Takım/periyot', 'Çeyrek toplamı'))]
        self.assertEqual(metric_lines(render_versioned_accuracy(later, '1' * 64)),
                         metric_lines(render_versioned_accuracy(report, '1' * 64)))

    def test_result_time_is_never_used_for_the_archive_date(self):
        report = self.report([('1', 0, True, True)])
        moved = copy.deepcopy(report)
        for r in moved['forecasts']:
            r['label_available_utc'] = r['created_utc'] + 30 * 86400
        self.assertEqual(render_versioned_accuracy(moved, '1' * 64), render_versioned_accuracy(report, '1' * 64))


class CountLinesTests(TestCase):
    def test_complete_report_counts(self):
        from hybrid_engine.accuracy_view import count_lines
        forecasts = [dict(league='NBA', fixture_id=f, model_digest=m) for f, m in (('f1', 'a'), ('f1', 'b'), ('f2', 'a'))]
        report = dict(forecasts=forecasts, exclusions=[], pending=1, groups=[dict(league='NBA', model_digest='a')])
        self.assertEqual(count_lines(report), [
            'Arşivdeki makbuzlu tahmin kaydı: 3 | maç: 2 | lig·sürüm çifti: 2',
            'Tamamı rapor kapsamında | sonucu beklenen tahmin: 1',
            'Sonuçlanmış tahmini olan lig·sürüm çifti: 1 (aşağıdaki metrik blokları bu çiftlerindir; aynı MODEL_DIGEST her ligde ayrı sayılır)'])

    def test_same_digest_in_two_leagues_is_two_pairs(self):
        # Production shape: de69ca82 appears in both EUROCUP and EUROLEAGUE exclusions.
        from hybrid_engine.accuracy_view import count_lines
        forecasts = [dict(league='EUROLEAGUE', fixture_id='e1', model_digest='same'),
                     dict(league='EUROCUP', fixture_id='c1', model_digest='same')]
        report = dict(forecasts=forecasts, exclusions=[], pending=0,
                      groups=[dict(league='EUROLEAGUE', model_digest='same'), dict(league='EUROCUP', model_digest='same')])
        lines = count_lines(report)
        self.assertEqual(lines[0], 'Arşivdeki makbuzlu tahmin kaydı: 2 | maç: 2 | lig·sürüm çifti: 2')
        self.assertTrue(lines[2].startswith('Sonuçlanmış tahmini olan lig·sürüm çifti: 2 '))

    def test_partial_report_keeps_records_and_matches_apart(self):
        # Production-like EuroLeague shape: 6 in report (6 matches), 27 excluded records on 25 matches, 7 versions.
        from hybrid_engine.accuracy_view import count_lines
        forecasts = [dict(league='EUROLEAGUE', fixture_id=f'r{i}', model_digest='run') for i in range(6)]
        excluded = [dict(league='EUROLEAGUE', fixture_id=f'x{i % 25}', model_digest=f'old{i % 6}') for i in range(27)]
        report = dict(forecasts=forecasts, exclusions=excluded, pending=0,
                      groups=[dict(league='EUROLEAGUE', model_digest='run')])
        self.assertEqual(count_lines(report), [
            'Arşivdeki makbuzlu tahmin kaydı: 33 | maç: 31 | lig·sürüm çifti: 7',
            'Rapor kapsamındaki tahmin kaydı: 6 | maç: 6 | sonucu beklenen tahmin: 0',
            'Hariç tutulan tahmin kaydı: 27 | maç: 25',
            'Sonuçlanmış tahmini olan lig·sürüm çifti: 1 (aşağıdaki metrik blokları bu çiftlerindir; aynı MODEL_DIGEST her ligde ayrı sayılır)'])
