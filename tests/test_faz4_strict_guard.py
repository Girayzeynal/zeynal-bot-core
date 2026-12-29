"""Faz 4 step 1: strict fit / disjoint-audit guard for the frozen model (no live fitting)."""
import json
import time
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from core.team_identity import digest
from hybrid_engine import calibration_guard as cg
from hybrid_engine.evaluation import probability_metrics

D = cg.FAZ4_PLAN_DEFAULTS['model_digest']
START = cg.FAZ4_PLAN_DEFAULTS['production_start_utc']
Q = dict(p05=190, p10=195, p25=200, p50=210, p75=220, p90=225, p95=230)


def record(i, *, league='NBA', start=None, label_delay=10800, probabilities=(.6, .1, .3), outcome=0, total=210,
           model_digest=D, label=True):
    tip = (START + 3600 + i * 3600) if start is None else start
    return dict(fixture_id=f'{league}-{i}', league=league, season='2026/2027', model_digest=model_digest,
                snapshot_sha256=f's{i}', probabilities=list(probabilities), outcome=outcome, actual_total=total,
                total_quantiles=dict(Q), prediction_utc=tip - 1800, tipoff_utc=tip,
                label_available_utc=tip + label_delay if label else None, inputs_available_max_utc=tip - 2000,
                model_fit_cutoff_utc=tip - 1800, model_training_ids=['other'], data_class='SYNTHETIC_TEST')


def plan_at(stamp):
    with patch('time.time', return_value=stamp):
        return cg.Faz4Plan.register()


class PlanTests(TestCase):
    def test_plan_is_pinned_to_the_frozen_digest_strict_split_and_no_interval_acceptance(self):
        p = plan_at(START + 10).payload
        self.assertEqual((p['model_digest'], p['split'], p['fit_records'], p['minimum_cell_fit']),
                         (D, 'STRICT_FIT_THEN_DISJOINT_AUDIT', 100, 30))
        self.assertIsNone(p['total_interval_acceptance'])
        self.assertEqual(p['pit_masses'], [.05, .05, .15, .25, .25, .15, .05, .05])
        self.assertAlmostEqual(sum(p['pit_masses']), 1.0)
        bad = dict(p, fit_records=50)
        with self.assertRaisesRegex(ValueError, 'POLICY_MUTATED'):
            cg.Faz4Plan(bad, digest(bad)).validate()
        registered = plan_at(START + 10)
        with patch('hybrid_engine.calibration_guard.Path.read_bytes', return_value=b'changed'):
            with self.assertRaisesRegex(ValueError, 'IMPLEMENTATION_CHANGED'):
                registered.validate()


class SealedImplementationTests(TestCase):
    """Decision 29.12.2026: the plan seals both the guard and the reader."""

    def test_the_seal_covers_the_guard_and_the_reader(self):
        self.assertEqual(cg.FAZ4_IMPLEMENTATION_FILES, ('calibration_guard.py', 'faz4_reader.py'))
        self.assertEqual(set(plan_at(START + 10).payload['implementation_sha256']), set(cg.FAZ4_IMPLEMENTATION_FILES))

    def test_changing_only_the_reader_voids_the_plan(self):
        registered = plan_at(START + 10)
        real = cg.Path.read_bytes

        def reader_changed(path):
            return b'changed' if path.name == 'faz4_reader.py' else real(path)
        with patch('time.time', return_value=START + 20), patch.object(cg.Path, 'read_bytes', reader_changed):
            with self.assertRaisesRegex(ValueError, 'IMPLEMENTATION_CHANGED'):
                registered.validate()
        with patch('time.time', return_value=START + 20):
            registered.validate()

    def test_the_registration_file_round_trips_and_any_edit_is_refused(self):
        plan = plan_at(START + 10)
        text = plan.to_json()
        with patch('time.time', return_value=START + 20):
            cg.Faz4Plan.from_json(text).validate()
            data = json.loads(text)
            for name, edit in (('stamp', lambda d: d['payload'].update(registered_at_utc=START)),
                               ('policy', lambda d: d['payload'].update(fit_records=50)),
                               ('extra key', lambda d: d['payload'].update(note='x')),
                               ('hash', lambda d: d['payload']['implementation_sha256'].update({'faz4_reader.py': '0' * 64}))):
                with self.subTest(name):
                    bad = json.loads(text)
                    edit(bad)
                    with self.assertRaises(ValueError):
                        cg.Faz4Plan.from_json(json.dumps(bad)).validate()
                    if name != 'stamp':                          # also with a recomputed hash
                        bad['sha256'] = digest(bad['payload'])
                        with self.assertRaises(ValueError):
                            cg.Faz4Plan.from_json(json.dumps(bad)).validate()
            for bad in ('', '[]', '{"payload": {}}', json.dumps(dict(data, extra=1))):
                with self.subTest(bad=bad[:20]), self.assertRaisesRegex(ValueError, 'PLAN_REGISTRATION_FILE_INVALID'):
                    cg.Faz4Plan.from_json(bad)
        with patch('time.time', return_value=START + 5), self.assertRaisesRegex(ValueError, 'CLOCK_INVALID'):
            cg.Faz4Plan.from_json(text).validate()                           # a registration in the future


class SplitTests(TestCase):
    def test_fit_is_the_first_100_settlements_and_never_changes_and_audit_never_joins_it(self):
        plan = plan_at(START + 200 * 3600)                               # registered after many records
        rows = [record(i) for i in range(300)]
        now = START + 400 * 3600
        late = [record(1000 + i, start=START + 500 * 3600 + i * 3600) for i in range(50)]
        with patch('time.time', return_value=now + 300 * 3600):             # the clock is after the registration
            a = cg.faz4_split(rows, plan, asof_utc=now)['NBA']
            b = cg.faz4_split(rows + late, plan, asof_utc=now + 200 * 3600)['NBA']
        ids = lambda xs: [r['fixture_id'] for r in xs]
        self.assertEqual(ids(a['fit']), [f'NBA-{i}' for i in range(100)])
        self.assertEqual(ids(a['fit']), ids(b['fit']))                     # closed U is fixed
        self.assertTrue(a['fit_closed'])
        start = a['audit_start_after_utc']
        self.assertEqual(start, max(plan.payload['registered_at_utc'], a['fit_closed_at_utc']))
        self.assertTrue(all(r['prediction_utc'] > start for r in a['audit_settled']))
        self.assertFalse(set(ids(a['fit'])) & set(ids(b['audit_settled'])))
        self.assertEqual(len(a['fit']) + len(a['audit_settled']) + a['audit_pending'] + a['gap'], 300)
        self.assertEqual(a['fit_before_plan'], 100)

    def test_fit_is_chosen_by_prediction_time_and_a_pending_member_keeps_it_open(self):
        plan = plan_at(START + 10)
        rows = [record(0, label_delay=500 * 3600)] + [record(i) for i in range(1, 101)]   # first predicted, last settled
        before, after = START + 300 * 3600, START + 600 * 3600
        with patch('time.time', return_value=after):
            open_ = cg.faz4_split(rows, plan, asof_utc=before)['NBA']
            closed = cg.faz4_split(rows, plan, asof_utc=after)['NBA']
        ids = lambda xs: [r['fixture_id'] for r in xs]
        self.assertEqual(ids(open_['fit']), ids(closed['fit']))            # membership does not wait for settlement
        self.assertIn('NBA-0', ids(closed['fit']))
        self.assertNotIn('NBA-100', ids(closed['fit']))
        self.assertEqual((open_['fit_closed'], open_['fit_pending'], open_['audit_start_after_utc']), (False, 1, None))
        self.assertEqual((closed['fit_closed'], closed['fit_pending']), (True, 0))
        self.assertEqual(closed['fit_closed_at_utc'], rows[0]['label_available_utc'])   # the latest member's settlement

    def test_equal_prediction_times_are_ordered_by_fixture_id_whatever_the_input_order(self):
        plan = plan_at(START + 10)
        rows = [record(i) for i in range(101)]
        for key in ('prediction_utc', 'inputs_available_max_utc', 'model_fit_cutoff_utc'):   # NBA-99 and NBA-100 tie
            rows[100][key] = rows[99][key]
        with patch('time.time', return_value=START + 10 ** 6):
            a = cg.faz4_split(rows, plan, asof_utc=START + 10 ** 6)['NBA']['fit']
            b = cg.faz4_split(list(reversed(rows)), plan, asof_utc=START + 10 ** 6)['NBA']['fit']
        ids = lambda xs: [r['fixture_id'] for r in xs]
        self.assertEqual(ids(a), ids(b))
        self.assertIn('NBA-100', ids(a))                                   # 'NBA-100' < 'NBA-99'
        self.assertNotIn('NBA-99', ids(a))

    def test_leagues_digests_and_pending_records_are_kept_apart(self):
        plan = plan_at(START + 10)
        rows = [record(i) for i in range(5)] + [record(i, league='EUROLEAGUE') for i in range(3)]
        rows += [record(50, model_digest='b' * 64), record(60, label=False), record(70, label_delay=10 ** 7)]
        s = cg.faz4_split(rows, plan, asof_utc=START + 10 ** 6)
        self.assertEqual((len(s['NBA']['fit']), len(s['EUROLEAGUE']['fit']), len(s['EUROCUP']['fit'])), (7, 3, 0))
        self.assertFalse(s['NBA']['fit_closed'])
        self.assertEqual(s['NBA']['fit_pending'], 2)                       # unlabelled, and labelled after asof
        self.assertEqual(s['NBA']['gap'], 0)
        self.assertIsNone(s['NBA']['audit_start_after_utc'])

    def test_a_record_that_saw_its_own_game_or_later_inputs_is_refused(self):
        plan = plan_at(START + 10)
        for mutate in (lambda r: r.update(model_training_ids=[r['fixture_id']]),
                       lambda r: r.update(inputs_available_max_utc=r['prediction_utc'] + 1),
                       lambda r: r.update(label_available_utc=r['tipoff_utc'])):
            r = record(1)
            mutate(r)
            with self.subTest(r=r), self.assertRaises(ValueError):
                cg.faz4_split([r], plan, asof_utc=START + 10 ** 6)


class CandidateTests(TestCase):
    def test_a_cell_below_30_fit_records_gets_no_candidate_and_is_never_merged(self):
        plan = plan_at(START + 10)
        fit = [record(i, probabilities=(.65, .05, .3)) for i in range(71)] + \
              [record(100 + i, probabilities=(.55, .05, .4)) for i in range(29)]   # cells (0,6) x71 and (0,5) x29
        cells = cg._candidate_map(fit, plan)
        self.assertEqual(list(cells), [(0, 6)])
        self.assertEqual(sorted(cg._candidate_map(fit[:71] + fit[71:] + [record(999, probabilities=(.55, .05, .4))], plan)),
                         [(0, 5), (0, 6)])                                  # 30 records: the cell appears


class MetricTests(TestCase):
    def test_brier_is_the_0_to_2_three_class_sum_used_by_the_existing_reports(self):
        self.assertAlmostEqual(probability_metrics([[.6, .1, .3]], [2])['brier'], .36 + .01 + .49)

    def test_class_reliability_bins_are_one_vs_rest_with_upper_boundary(self):
        r = cg.class_reliability([[.1, .3, .6], [.19, .21, .6]], [0, 2])
        self.assertEqual(r['home'][1]['n'], 2)                             # 0.1 goes to the upper bin [0.1, 0.2)
        self.assertEqual(r['away'][6]['observed_rate'], .5)
        self.assertFalse(r['home'][1]['sufficient'])

    def test_pit_uses_unequal_nominal_masses_and_splits_ties(self):
        self.assertEqual(cg.pit_shares(205, Q), [0, 0, 0, 1, 0, 0, 0, 0])
        self.assertEqual(cg.pit_shares(210, Q), [0, 0, 0, .5, .5, 0, 0, 0])   # equal to p50
        self.assertEqual(cg.pit_shares(240, Q)[7], 1)
        q = dict(Q, p25=200, p50=200)
        self.assertEqual(cg.pit_shares(200, q), [0, 0, 1 / 3, 1 / 3, 1 / 3, 0, 0, 0])

    def test_total_interval_report_is_report_only_with_alpha_per_band(self):
        plan = plan_at(START + 10)
        rows = [record(i, total=t) for i, t in enumerate([200, 235, 210, 185])]
        rep = cg.total_interval_report(rows, plan)
        self.assertIsNone(rep['acceptance'])
        b = rep['bands']
        self.assertEqual([b[k]['alpha'] for k in ('P25_P75', 'P10_P90', 'P05_P95')], [.5, .2, .1])
        self.assertEqual(b['P25_P75']['hits'], 2)                          # 200 on the bound counts
        # P05-P95: 235 is 5 above and 185 is 5 below: width 40 + 2/0.1 * 5 = 140 each; the others 40
        self.assertAlmostEqual(b['P05_P95']['mean_interval_score'], (40 + 140 + 40 + 140) / 4)
        self.assertAlmostEqual(sum(x['observed_share'] for x in rep['pit']), 1.0)


class ReviewTests(TestCase):
    def test_review_never_calibrates_and_reports_candidate_coverage(self):
        plan = plan_at(START + 10)
        rows = [record(i, probabilities=(.65, .05, .3), outcome=(0 if i % 3 else 2)) for i in range(160)]
        rep = cg.faz4_review(rows, plan, asof_utc=START + 10 ** 6)
        nba = rep['leagues'][0]
        self.assertEqual(nba['calibration_status'], 'NOT_CALIBRATED')
        self.assertFalse(nba['automatic_refit'] or nba['automatic_promotion'] or rep['calibration_applied_to_forecasts'])
        self.assertEqual(nba['fit']['records'], 100)
        self.assertEqual(nba['candidate']['audit_with_candidate'] + nba['candidate']['audit_without_candidate'],
                         nba['audit']['settled'])
        self.assertFalse(nba['eligible_for_explicit_user_review'])            # synthetic data never qualifies
        self.assertEqual([x['league'] for x in rep['leagues']], ['NBA', 'EUROLEAGUE', 'EUROCUP'])


class ResultStatusContractTests(TestCase):
    def split(self, rows, asof=START + 10 ** 6):
        with patch('time.time', return_value=asof):
            return cg.faz4_split(rows, plan_at(START + 10), asof_utc=asof)['NBA']

    def test_missing_status_keeps_todays_behaviour_and_never_means_cancelled(self):
        s = self.split([record(1), record(2, label=False)])
        self.assertEqual((len(s['fit']), s['fit_pending'], s['cancelled']), (2, 1, 0))

    def test_final_needs_a_verified_result_and_pending_or_unknown_keep_u_open(self):
        rows = [record(i) for i in range(100)]
        for status in ('PENDING_RESULT', 'UNKNOWN'):
            changed = [dict(r) for r in rows]
            changed[5].update(result_status=status)
            with self.subTest(status=status):
                s = self.split(changed)
                self.assertEqual((len(s['fit']), s['fit_pending'], s['fit_closed']), (100, 1, False))
        explicit = [dict(r, result_status='FINAL') for r in rows]
        self.assertTrue(self.split(explicit)['fit_closed'])
        future = [dict(r, result_status='FINAL') for r in rows]
        future[7]['label_available_utc'] = START + 10 ** 7                 # a FINAL recorded after asof is not known yet
        self.assertEqual((self.split(future)['fit_pending'], self.split(future)['fit_closed']), (1, False))
        broken = dict(rows[0], result_status='FINAL', label_available_utc=None)
        with self.assertRaisesRegex(ValueError, 'VERIFIED_REGULATION_OUTCOME_REQUIRED'):
            self.split([broken])
        with self.assertRaisesRegex(ValueError, 'RESULT_STATUS_UNSUPPORTED'):
            self.split([dict(rows[0], result_status='VOID')])

    def test_an_official_cancellation_leaves_u_and_d_and_the_next_candidate_moves_up(self):
        rows = [record(i) for i in range(102)] + [record(200)]                 # NBA-200 is predicted inside D
        for i in (3, 102):
            rows[i].update(result_status='OFFICIALLY_CANCELLED', label_available_utc=None,
                           cancellation_source='OFFICIAL_LEAGUE_NOTICE', cancellation_verified_at_utc=START + 3600)
        s = self.split(rows)
        ids = [r['fixture_id'] for r in s['fit']]
        self.assertNotIn('NBA-3', ids)
        self.assertIn('NBA-100', ids)                                      # the next candidate by prediction time
        self.assertNotIn('NBA-101', ids)
        self.assertTrue(s['fit_closed'])
        self.assertGreater(rows[102]['prediction_utc'], s['audit_start_after_utc'])
        self.assertEqual((s['cancelled'], s['audit_pending'], len(s['audit_settled'])), (2, 0, 0))   # not in D either
        self.assertEqual(len(s['fit']) + len(s['audit_settled']) + s['audit_pending'] + s['gap'] + s['cancelled'], 103)

    def test_a_cancellation_needs_its_source_and_is_not_known_before_it_was_verified(self):
        r = record(1, label=False)
        with self.assertRaisesRegex(ValueError, 'VERIFIED_CANCELLATION_SOURCE_REQUIRED'):
            self.split([dict(r, result_status='OFFICIALLY_CANCELLED', cancellation_verified_at_utc=START)])
        later = dict(r, result_status='OFFICIALLY_CANCELLED', cancellation_source='OFFICIAL_LEAGUE_NOTICE',
                     cancellation_verified_at_utc=START + 10 ** 7)
        s = self.split([later])
        self.assertEqual((s['cancelled'], s['fit_pending']), (0, 1))          # at asof it is still pending
