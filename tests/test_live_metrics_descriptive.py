"""PR-6b descriptive metrics: hand-computed values, per-record validation, regulation scope, output limits."""
import math
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.live_evaluation as ev
from tests.test_archive_inventory import A, B, Base, payload_for
from tests.test_season_archive_audit import START

Q = dict(p05=190.0, p25=200.0, p50=210.0, p75=220.0, p95=230.0)


def sim(home=.5, draw=.2, away=.3, quantiles=Q):
    s = dict(home_regulation_win_probability=home, regulation_tie_probability=draw,
             away_regulation_win_probability=away)
    if quantiles is not None:
        s['total_quantiles'] = dict(quantiles)
    return s


DEFAULT = object()


def record(prediction=(110, 100), actual=(108, 107), simulation=DEFAULT, start=START):
    return dict(prediction=list(prediction), actual=list(actual), start_utc=start,
                simulation=sim() if simulation is DEFAULT else simulation)


class HandComputedTests(TestCase):
    def test_brier_and_log_loss(self):
        m = ev.cell_metrics([record(actual=(108, 100), simulation=sim(.5, .2, .3)),
                             record(actual=(95, 101), simulation=sim(.1, .1, .8))])
        self.assertAlmostEqual(m['brier'], (0.38 + 0.06) / 2, places=12)
        self.assertAlmostEqual(m['log_loss'], (-math.log(.5) - math.log(.8)) / 2, places=12)
        self.assertEqual((m['probability_n'], m['log_floor_hits']), (2, 0))

    def test_zero_probability_is_valid_and_floored_and_counted(self):
        m = ev.cell_metrics([record(actual=(100, 100), simulation=sim(.6, 0.0, .4))])    # regulation tie
        self.assertEqual(m['log_floor_hits'], 1)
        self.assertAlmostEqual(m['log_loss'], -math.log(ev.LOG_FLOOR), places=9)
        self.assertEqual(m['exclusions'], {})

    def test_regulation_tie_is_the_draw_class_and_overtime_never_enters(self):
        self.assertEqual([ev.outcome_class(a) for a in ([101, 99], [99, 99], [98, 99])], [0, 1, 2])
        forecast = dict(league='NBA', fixture_id='f1', model_digest=A, model_version='V', prediction=[110, 100],
                        actual=[100, 100], final_with_ot=[112, 104])
        notes = {('NBA', 'f1', A): dict(start_utc=START, receipt_utc=START - 100, simulation=sim(.4, .2, .4))}
        cell = ev.build_metrics(dict(forecasts=[forecast]), notes)['cells'][0]
        self.assertAlmostEqual(cell['brier'], .16 + .64 + .16, places=12)                 # draw observed
        self.assertEqual(cell['total_error']['mae'], 10)                                  # 210 - 200, not 216
        self.assertEqual(cell['coverage']['P05_P95']['hits'], 1)                          # 200 inside [190,230]

    def test_wilson_reference_values(self):
        lo, hi = ev.wilson(5, 10)
        self.assertAlmostEqual(lo, 0.2366, places=4)
        self.assertAlmostEqual(hi, 0.7634, places=4)
        lo, hi = ev.wilson(0, 10)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.2775, places=4)
        self.assertIsNone(ev.wilson(0, 0))

    def test_coverage_and_pinball(self):
        m = ev.cell_metrics([record(actual=(110, 105))])                                   # total 215
        self.assertEqual(m['coverage']['P05_P95']['hits'], 1)
        self.assertEqual(m['coverage']['P25_P75']['hits'], 1)
        expected = dict(p05=1.25, p25=3.75, p50=2.5, p75=1.25, p95=0.75)
        for k, v in expected.items():
            self.assertAlmostEqual(m['pinball'][k]['mean'], v, places=12)
        m = ev.cell_metrics([record(actual=(120, 110))])                                   # total 230: boundary
        self.assertEqual((m['coverage']['P05_P95']['hits'], m['coverage']['P25_P75']['hits']), (1, 0))

    def test_point_errors(self):
        m = ev.cell_metrics([record((110, 100), (100, 100)), record((100, 104), (110, 100))])
        # totals: 210 - 200 = +10 and 204 - 210 = -6; margins: 10 - 0 = +10 and -4 - 10 = -14
        self.assertEqual(m['total_error'], dict(n=2, mae=8.0, rmse=math.sqrt((100 + 36) / 2), bias=2.0))
        self.assertEqual(m['margin_error'], dict(n=2, mae=12.0, rmse=math.sqrt((100 + 196) / 2), bias=-2.0))

    def test_cox_recovers_a_perfectly_calibrated_sample(self):
        pairs = []
        for p, positives in ((.2, 4), (.5, 10), (.8, 16)):
            pairs += [(p, 1)] * positives + [(p, 0)] * (20 - positives)
        c = ev.cox_calibration(pairs)
        self.assertEqual(c['status'], 'COMPUTED')
        self.assertAlmostEqual(c['slope'], 1.0, places=6)
        self.assertAlmostEqual(c['intercept'], 0.0, places=6)

    def test_cox_thresholds(self):
        few = [(.5, 1)] * 25 + [(.5, 0)] * 24
        self.assertEqual(ev.cox_calibration(few)['status'], 'NOT_COMPUTED')              # n = 49
        rare = [(.1, 1)] * 9 + [(.1, 0)] * 91
        c = ev.cox_calibration(rare)
        self.assertEqual(c['status'], 'NOT_COMPUTED')                                     # 9 positives
        self.assertIn('pozitif=9', c['reason'])
        mostly = [(.9, 1)] * 45 + [(.9, 0)] * 5
        c = ev.cox_calibration(mostly)
        self.assertEqual(c['status'], 'NOT_COMPUTED')                                     # 5 negatives
        self.assertIn('negatif=5', c['reason'])
        balanced = [(.3, 1)] * 10 + [(.3, 0)] * 30 + [(.6, 1)] * 6 + [(.6, 0)] * 4
        self.assertEqual(ev.cox_calibration(balanced)['status'], 'COMPUTED')              # n=50, 16/34

    def test_reliability_bins_and_boundaries(self):
        cases = {0.0: 0, 0.0999: 0, 0.1: 1, 0.3: 3, 0.7: 7, 0.8999: 8, 0.9: 9, 1.0: 9}
        for p, b in cases.items():
            with self.subTest(p=p):
                self.assertEqual(ev.probability_bin(p), b)
        bins = ev.reliability([(.15, 1)] * 10 + [(.95, 0)] * 3)
        self.assertEqual([(b['bin'], b['n'], b['sufficient']) for b in bins], [(1, 10, True), (9, 3, False)])
        self.assertEqual(bins[0]['observed_rate'], 1.0)
        self.assertAlmostEqual(bins[0]['mean_probability'], .15, places=12)

    def test_top_label_ties_take_the_first_class(self):
        m = ev.cell_metrics([record(actual=(100, 101), simulation=sim(.4, .2, .4))])
        top = m['reliability_top_label'][0]
        self.assertEqual((top['bin'], top['observed_rate']), (4, 0.0))                    # EV chosen, away won


class ValidationTests(TestCase):
    def codes(self, simulation):
        return ev.cell_metrics([record(simulation=simulation)])['exclusions']

    def test_probability_exclusions(self):
        cases = [
            (None, 'PROBABILITY_MISSING'),
            (dict(total_quantiles=Q), 'PROBABILITY_MISSING'),
            (sim(home=None), 'PROBABILITY_MISSING'),
            (sim(home=-0.1, away=.9), 'PROBABILITY_INVALID'),
            (sim(home=float('nan')), 'PROBABILITY_INVALID'),
            (sim(home=True, draw=0, away=0), 'PROBABILITY_INVALID'),
            (sim(home='0.5'), 'PROBABILITY_INVALID'),
            (sim(home=1.5, draw=-.2, away=-.3), 'PROBABILITY_INVALID'),
            (sim(home=1.2, draw=0, away=0), 'PROBABILITY_INVALID'),                       # above 1, not a sum issue
            (sim(.5, .2, .3 + 2e-6), 'PROBABILITY_SUM_NOT_ONE'),
        ]
        for simulation, code in cases:
            with self.subTest(code=code, simulation=repr(simulation)[:60]):
                self.assertIn(code, self.codes(simulation))
        self.assertEqual(self.codes(sim(.5, .2, .3 + 5e-7)), {})                          # within 1e-6

    def test_quantile_exclusions(self):
        cases = [
            (sim(quantiles=None), 'TOTAL_QUANTILES_MISSING'),
            (sim(quantiles=dict(Q, p95=None)), 'TOTAL_QUANTILES_MISSING'),
            (sim(quantiles=dict(Q, p50=float('inf'))), 'TOTAL_QUANTILES_INVALID'),
            (sim(quantiles=dict(Q, p25=False)), 'TOTAL_QUANTILES_INVALID'),
            (sim(quantiles=dict(Q, p25=225.0)), 'TOTAL_QUANTILES_NOT_ORDERED'),
        ]
        for simulation, code in cases:
            with self.subTest(code=code):
                self.assertEqual(self.codes(simulation), {code: 1})

    def test_excluded_records_leave_only_their_family_and_are_counted(self):
        m = ev.cell_metrics([record(simulation=sim(home=None)), record(simulation=sim(quantiles=None)), record()])
        self.assertEqual((m['n'], m['probability_n'], m['interval_n']), (3, 2, 2))
        self.assertEqual(m['exclusions'], {'PROBABILITY_MISSING': 1, 'TOTAL_QUANTILES_MISSING': 1})
        self.assertEqual(m['total_error']['n'], 3)                                         # point errors use all

    def test_nothing_is_derived_for_missing_quantiles(self):
        m = ev.cell_metrics([record(simulation=sim(quantiles=dict(Q, p10=195.0, p90=225.0)))])
        self.assertEqual(set(m['pinball']), {'p05', 'p25', 'p50', 'p75', 'p95'})
        self.assertEqual(set(m['coverage']), {'P05_P95', 'P25_P75'})


class BuildAndRenderTests(TestCase):
    def forecasts(self, n, digest=A, league='NBA', settled=True):
        out, notes = [], {}
        for i in range(n):
            f = dict(league=league, fixture_id=f'{digest[:4]}{i}', model_digest=digest, model_version='VER',
                     prediction=[110, 100], actual=[105 + i % 7, 100] if settled else None)
            out.append(f)
            notes[(league, f['fixture_id'], digest)] = dict(start_utc=START + 86400 * (i % 5),
                                                            receipt_utc=START + 86400 * (i % 5) - 3600 * (i % 30),
                                                            simulation=sim())
        return out, notes

    def test_only_settled_records_enter_and_cells_are_per_version(self):
        a, na = self.forecasts(12)
        b, nb = self.forecasts(3, digest='b' * 64)
        p, np_ = self.forecasts(4, digest='c' * 64, settled=False)
        m = ev.build_metrics(dict(forecasts=a + b + p), {**na, **nb, **np_})
        self.assertEqual({c['model_digest']: c['n'] for c in m['cells']}, {A: 12, 'b' * 64: 3})
        self.assertEqual((m['label'], m['calibration']), ('DESCRIPTIVE', 'NOT_CALIBRATED'))
        cell = next(c for c in m['cells'] if c['model_digest'] == A)
        self.assertEqual(sum(h['n'] for h in cell['horizon'].values()), 12)

    def test_missing_note_stops(self):
        a, _ = self.forecasts(1)
        with self.assertRaisesRegex(ValueError, '^REPORT_EVALUATION_COUNT_SET_MISMATCH$'):
            ev.build_metrics(dict(forecasts=a), {})

    def test_render_labels_and_small_cells(self):
        a, na = self.forecasts(12)
        b, nb = self.forecasts(3, digest='b' * 64)
        text = ev.render_metrics(ev.build_metrics(dict(forecasts=a + b), {**na, **nb}), A)
        for label in ('BETİMSEL METRİKLER (PR-6b) · DESCRIPTIVE · NOT_CALIBRATED', 'kalibrasyon kanıtı değildir',
                      'P10/P90 ve fark yüzdelikleri: eski sürüm kayıtlarında saklanmıyor (türetilmez)', 'ÇALIŞAN SÜRÜM VER', 'Brier', 'log-loss',
                      'Toplam P05–P95 kapsaması: 12/12', 'Wilson95', 'Pinball', 'Güvenilirlik', 'Cox',
                      'EV hesaplanmadı (n=12 pozitif=', 'BERABERLİK hesaplanmadı (n=12 pozitif=0 negatif=12)', 'Ufuk', 'uzatma hiçbir sınıflandırmaya ve hataya girmez'):
            self.assertIn(label, text)
        self.assertIn(f"NBA·bbbbbbbb n=3 (gün 3) · örneklem yetersiz (eşik n>={ev.MIN_CELL_N})", text)

    def test_running_version_without_settled_records_is_said(self):
        b, nb = self.forecasts(12, digest='b' * 64)
        text = ev.render_metrics(ev.build_metrics(dict(forecasts=b), nb), A)
        self.assertIn(f'ÇALIŞAN SÜRÜM {A[:8]}: sonuçlanmış kaydı yok.', text)

    def test_missing_probabilities_show_no_data_not_a_value(self):
        a, na = self.forecasts(12)
        for k in na:
            na[k]['simulation'] = None
        text = ev.render_metrics(ev.build_metrics(dict(forecasts=a), na), A)
        self.assertIn('Olasılık: VERİ YOK (geçerli olasılık 0/12)', text)
        self.assertIn('Toplam aralık kapsaması: VERİ YOK (geçerli yüzdelik 0/12)', text)
        self.assertIn('PROBABILITY_MISSING 12', text)
        self.assertNotIn('Brier', text)

    def test_output_fits_one_message_and_folds_with_a_count(self):
        forecasts, notes = self.forecasts(30)
        for i in range(60):
            f, n = self.forecasts(10 + i % 3, digest=f'{i:064x}')
            forecasts += f
            notes.update(n)
        text = ev.render_metrics(ev.build_metrics(dict(forecasts=forecasts), notes), A)
        self.assertLessEqual(len(text.encode('utf-16-le')) // 2, ev.TEXT_LIMIT)
        self.assertRegex(text, r'… gösterilmeyen \d+ eski sürüm \(\d+ sonuçlanmış kayıt\)')

    def test_no_cells(self):
        self.assertIn('Sonuçlanmış kayıt yok', ev.render_metrics(dict(cells=[]), A))


class EndToEndTests(Base):
    """Real temporary ledger: simulation stored in the sealed snapshot is read back through the reader."""

    def test_simulation_in_sealed_snapshots_feeds_the_metrics(self):
        self.settle()
        p = payload_for(self.games[1], 'c' * 64)
        p['prediction']['simulation'] = sim(.7, .1, .2)
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)
        report = ev.EvaluationReader(self.path).read('NBA')
        metrics = report['evaluation_metrics']
        cells = {c['model_digest']: c for c in metrics['cells']}
        self.assertEqual(set(cells), {A, B, 'c' * 64})
        for digest in (A, B):                                     # fixture snapshots carry no simulation
            c = cells[digest]
            self.assertEqual(c['exclusions'], {'PROBABILITY_MISSING': c['n'], 'TOTAL_QUANTILES_MISSING': c['n']})
            self.assertEqual((c['probability_n'], c['interval_n']), (0, 0))
        new = cells['c' * 64]
        self.assertEqual((new['n'], new['probability_n'], new['interval_n'], new['exclusions']), (1, 1, 1, {}))
        settled = [f for f in report['forecasts'] if f['model_digest'] == 'c' * 64]
        y = ev.outcome_class(settled[0]['actual'])
        p = [.7, .1, .2]
        self.assertAlmostEqual(new['brier'], sum((p[k] - (k == y)) ** 2 for k in range(3)), places=12)
        again = ev.EvaluationReader(self.path).read('NBA')['evaluation_metrics']
        self.assertEqual(again, metrics)                                                   # deterministic

    def test_margin_and_total_errors_come_from_the_sealed_projection_and_the_regulation_score(self):
        g = self.games[1]
        event = next(e for e in self.events if e['id'] in g['provider_fixture_ids'])
        for t in event['competitions'][0]['competitors']:                 # 115-115 after four periods, 125-121 after OT
            t['linescores'] = [{'value': v} for v in (25, 30, 30, 30, 10 if t['homeAway'] == 'home' else 6)]
            t['score'] = str(sum(x['value'] for x in t['linescores']))
        p = payload_for(g, 'c' * 64)
        p['prediction'].update(home=118, away=110, simulation=sim(.7, .1, .2))
        with patch('time.time', return_value=START - 100):
            self.ledger.commit(p)
        self.settle()
        report = ev.EvaluationReader(self.path).read('NBA')
        row = next(f for f in report['forecasts'] if f['model_digest'] == 'c' * 64)
        self.assertEqual((row['prediction'], row['actual'], row['final_with_ot']), ([118, 110], [115, 115], [125, 121]))
        cell = next(c for c in report['evaluation_metrics']['cells'] if c['model_digest'] == 'c' * 64)
        # predicted margin 118-110=8, regulation margin 0 -> +8 (with overtime it would be 8-4=+4)
        self.assertEqual(cell['margin_error'], dict(n=1, mae=8.0, rmse=8.0, bias=8.0))
        # predicted total 228, regulation total 230 -> -2 (with overtime it would be 228-246=-18)
        self.assertEqual(cell['total_error'], dict(n=1, mae=2.0, rmse=2.0, bias=-2.0))
        self.assertIn('NBA·cccccccc n=1 (gün 1) · örneklem yetersiz (eşik n>=10)',
                      ev.render_metrics(report['evaluation_metrics'], 'c' * 64))               # n=1 hidden by default
        with patch.object(ev, 'MIN_CELL_N', 1):                                            # test-only: show the n=1 line
            text = ev.render_metrics(report['evaluation_metrics'], 'c' * 64)
        self.assertIn('Toplam hata (n=1): MAE 2.00 | RMSE 2.00 | bias -2.00', text)
        self.assertIn('Fark hata (n=1): MAE 8.00 | RMSE 8.00 | bias +8.00', text)
        self.assertIn('Kaynak: tahmin prediction.home ± prediction.away (nokta projeksiyonu); '
                      'gerçek normal süre skoru (uzatma hariç)', text)

    def test_a_sealed_record_without_a_projection_stops_the_whole_read(self):
        import json
        from core.team_identity import digest
        from tests.test_archive_inventory import raw_insert
        self.settle()
        q = payload_for(self.games[0], 'd' * 64)
        q.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        del q['prediction']['home']
        with patch('time.time', return_value=START - 100), \
                self.assertRaisesRegex(ValueError, 'ACTUAL_PREDICTION_OUTPUT_REQUIRED'):   # the writer refuses it
            self.ledger.commit(dict(q))
        # Test-only: seal it directly into the temporary ledger, as if an older writer had stored it.
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', q['fixture_id'], 'd' * 64, START - 100, json.dumps(q, sort_keys=True), digest(q)))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', q['fixture_id'], 'd' * 64, digest(q), START - 99))
        with self.assertRaisesRegex(ValueError, 'ACTUAL_PREDICTION_OUTPUT_REQUIRED'):   # the reader stops; no partial metrics
            ev.EvaluationReader(self.path).read('NBA')


from tests.test_live_evaluation import Fixture as _CountsFixture  # noqa: E402  (fixture base, no tests)


class CommandTests(_CountsFixture):
    def test_production_reader_without_metrics_stops_the_reply(self):
        import asyncio
        from hybrid_engine import ledger_report_diagnostics as diag
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from tests.test_accuracy_runtime_reader import context, update
        original = ev.EvaluationReader.read

        def without(self, *a, **k):
            report = original(self, *a, **k)
            report.pop('evaluation_metrics')
            return report
        sent = []
        with self.nba_list(), patch.object(ev.EvaluationReader, 'read', without):
            asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
        text = ''.join(sent)
        self.assertIn('Hata: REPORT_EVALUATION_COUNTS_MISSING', text)
        self.assertNotIn('BETİMSEL METRİKLER', text)

    def test_a_sealed_record_without_a_projection_stops_the_reply_without_metrics(self):
        import asyncio, json
        from core.team_identity import digest
        from hybrid_engine import ledger_report_diagnostics as diag
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from tests.test_accuracy_runtime_reader import context, update
        from tests.test_archive_inventory import raw_insert
        q = payload_for(self.games[0], 'd' * 64)
        q.update(created_at_utc=START - 100, cutoff_utc=START - 100)
        del q['prediction']['home']
        raw_insert(self.path, 'INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                   ('NBA', q['fixture_id'], 'd' * 64, START - 100, json.dumps(q, sort_keys=True), digest(q)))
        raw_insert(self.path, 'INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                   ('NBA', q['fixture_id'], 'd' * 64, digest(q), START - 99))
        sent = []
        with self.nba_list():
            asyncio.run(diag.accuracy_command(update(sent), context(accuracy_reports=RuntimeLedgerReports(self.path)), 'NBA'))
        text = ''.join(sent)
        self.assertIn('performans sonucu üretilmedi. Hata: REPORT_VALIDATION_FAILED', text)
        self.assertIn('Konum: research_record_store.py:validate_record', text)
        for absent in ('BETİMSEL METRİKLER', 'Fark hata', 'Toplam hata'):
            self.assertNotIn(absent, text)
