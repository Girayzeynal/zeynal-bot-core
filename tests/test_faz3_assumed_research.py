"""Faz 3.0 option A: assumed-availability runner, manifest, report runner, date chunks and workflow."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import assumed_walkforward as aw
from hybrid_engine import walkforward as wf
from hybrid_engine.data import ASSUMED, available_at, load_manifest
from season_archive_collect import collect_archives, publish_collection
from season_archive_inventory import _hash
from tests.test_season_archive_audit import NOW, nba

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import build_research_manifest as bm  # noqa: E402
import faz3_dates as fd  # noqa: E402
import run_faz3_walkforward as rr  # noqa: E402

FIRST = date(2026, 10, 8)
DAYS = 32                     # two collections (31 + 1); >= 20 distinct kickoffs after the 6-game minimum
MATCHINGS = [(('1', '2'), ('3', '4'), ('5', '6')), (('1', '3'), ('2', '5'), ('4', '6')), (('1', '4'), ('2', '6'), ('3', '5'))]


def scoreboard(day_index, non_regular=False):
    """Three games a day; every team plays exactly once; deterministic, varied, never tied."""
    events = []
    day = FIRST + timedelta(days=day_index)
    for g, (a, b) in enumerate(MATCHINGS[day_index % 3]):
        home, away = (a, b) if day_index % 2 == 0 else (b, a)
        e = nba(str(402000000 + day_index * 10 + g))
        e['competitions'][0]['id'] = e['id']
        e['date'] = datetime(day.year, day.month, day.day, 23, tzinfo=timezone.utc).isoformat()
        quarters = {}
        for tid in (home, away):
            base = 24 + (int(tid) * 7 + day_index * 3 + g) % 6
            quarters[tid] = [base + (k * 5 + int(tid) + day_index) % 4 for k in range(4)]
        if sum(quarters[home]) == sum(quarters[away]):
            quarters[away][3] += 1
        for t, tid in zip(e['competitions'][0]['competitors'], (home, away)):
            t['team']['id'] = tid
            t['linescores'] = [{'value': v} for v in quarters[tid]]
            t['score'] = str(sum(quarters[tid]))
        if non_regular and g == 0:
            e['season']['type'] = 3
        events.append(e)
    return {'events': events}


def fetcher(non_regular_day=None):
    def fetch(provider, url):
        d = datetime.strptime(re.search(r'dates=(\d{8})', url)[1], '%Y%m%d').date()
        doc = scoreboard((d - FIRST).days, non_regular=(d - FIRST).days == non_regular_day)
        return dict(provider=provider, source_url=url, http_status=200, status='DOCUMENT_RECEIVED',
                    observed_at_utc=NOW - 1, ingested_at_utc=NOW, document=doc, document_sha256=_hash(doc), body_sha256='a' * 64)
    return fetch


def collect(directory, non_regular_day=None, days=DAYS):
    dates = [(FIRST + timedelta(days=i)).strftime('%Y%m%d') for i in range(days)]
    paths = []
    for chunk in (dates[i:i + 31] for i in range(0, len(dates), 31)):
        bundle = collect_archives(chunk, live=True, fetcher=fetcher(non_regular_day))
        paths.append(publish_collection(directory, bundle)['path'])
    return paths


class Base(TestCase):
    def setUp(self):
        timer = patch('time.time', return_value=NOW)
        timer.start()
        self.addCleanup(timer.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()


class AssumedRunnerTests(Base):
    @classmethod
    def setUpClass(cls):
        timer = patch('time.time', return_value=NOW)
        timer.start()
        tmp = TemporaryDirectory()
        cls._tmp = tmp
        d = Path(tmp.name).resolve()
        paths = collect(d)
        manifest = d / 'manifest.json'
        manifest.write_text(json.dumps(bm.build(paths)))
        cls.cohort, cls.provenance = load_manifest(manifest)
        cls.report = aw.evaluate_assumed(cls.cohort, cls.provenance)
        cls.strict = wf.evaluate(cls.cohort, cls.provenance)
        timer.stop()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_retrospective_data_gives_no_strict_cohort_which_is_why_the_assumed_runner_exists(self):
        self.assertEqual(self.strict['cohorts'], {})
        self.assertIn('NO_PRE_CUTOFF_FIXTURE_AND_HISTORY_COHORT', self.strict['acceptance']['blockers'])

    def test_assumed_report_is_labelled_and_states_its_assumptions(self):
        r = self.report
        self.assertEqual((r['label'], r['evaluation_class']), ('AVAILABILITY_ASSUMED_RESEARCH', ASSUMED))
        self.assertEqual(r['assumptions']['final_score_available_after_tipoff_seconds'], 86400)
        self.assertTrue(r['assumptions']['fixture_known_before_tipoff'])
        self.assertEqual(r['source_permission'], 'NOT_ESTABLISHED')
        self.assertEqual(r['market_comparison'], 'NOT_PERFORMED_NO_BOOKMAKER_QUOTES')

    def test_production_reference_is_scored_on_the_same_games_and_never_selected(self):
        cohort = self.report['cohorts']['NBA 2026/2027']
        rows = cohort['model_rows']
        self.assertGreater(len(rows['PRODUCTION_V1']), 0)
        self.assertIn('PRODUCTION_V1', cohort['common_cohort_metrics'])
        for fold in cohort['folds']:
            self.assertNotEqual(fold.get('validation_selected'), 'PRODUCTION_V1')
        prod = {r['fixture_id'] for r in rows['PRODUCTION_V1']}
        self.assertEqual(prod, {r['fixture_id'] for r in rows['RECENT_POINTS_FOR']})   # same test games

    def test_reference_and_baselines_are_never_validation_candidates(self):
        folds = [f for f in self.report['cohorts']['NBA 2026/2027']['folds'] if f.get('validation_candidate_mae')]
        self.assertTrue(folds)
        for fold in folds:
            self.assertNotIn('PRODUCTION_V1', fold['validation_candidate_mae'])
            self.assertFalse(set(fold['validation_candidate_mae']) & set(wf.BASELINES))

    def test_common_cohort_drops_a_game_any_model_abstained_on(self):
        rows = self.report['cohorts']['NBA 2026/2027']['model_rows']
        skipped = rows['PRODUCTION_V1'][0]['fixture_id']
        real = wf.forecast_all

        def forecast_all(cut, *args):
            forecasts, elapsed = real(cut, *args)
            if cut.target['fixture_id'] == skipped:
                forecasts.pop('RECENT_POINTS_FOR', None)
            return forecasts, elapsed
        with patch('time.time', return_value=NOW), patch.object(aw, 'forecast_all', forecast_all):
            cohort = aw.evaluate_assumed(self.cohort, self.provenance)['cohorts']['NBA 2026/2027']
        self.assertEqual(cohort['common_games'], self.report['cohorts']['NBA 2026/2027']['common_games'] - 1)
        self.assertEqual(cohort['common_cohort_metrics']['RECENT_POINTS_FOR']['n'],
                         cohort['common_cohort_metrics']['PRODUCTION_V1']['n'])

    def test_acceptance_is_never_a_proven_improvement(self):
        a = self.report['acceptance']
        self.assertEqual(a['status'], 'ASSUMED_RESEARCH_ONLY')
        self.assertIn('NO_PROVEN_STRICT_OUT_OF_SAMPLE_IMPROVEMENT', a['blockers'])
        self.assertIn('AVAILABILITY_ASSUMED_NOT_PROVEN', a['blockers'])
        self.assertFalse(a['production_deploy_permitted'])
        gates = self.report['cohorts']['NBA 2026/2027']['gates_under_assumption']
        self.assertFalse(gates['all_met'])                     # a small synthetic season cannot meet 50 games / 20 days

    def test_every_test_forecast_used_only_assumed_pre_cutoff_history(self):
        from hybrid_engine.data import feature_cut
        for versions in self.cohort[-6:]:
            cut = feature_cut(self.cohort, versions[0], mode=ASSUMED)
            self.assertTrue(all(available_at(r, ASSUMED) <= cut.cutoff_utc for r in cut.history))
            self.assertTrue(all(r['fixture_start_utc'] < cut.target['fixture_start_utc'] for r in cut.history))
            wf.production_v1_forecast(cut)                     # the guard accepts the assumed slice


class GateTests(TestCase):
    def test_gates_use_the_existing_thresholds(self):
        ok = dict(n=50, day_clusters=20)
        metric = dict(candidate=9.8, baseline=10.0, interval=[-0.5, -0.1])
        self.assertTrue(all(aw._gates(ok, metric, 60).values()))
        cases = [(dict(n=49, day_clusters=20), metric, 60, 'paired_games_at_least_50'),
                 (dict(n=50, day_clusters=19), metric, 60, 'day_clusters_at_least_20'),
                 (ok, metric, 63, 'coverage_at_least_80_percent'),
                 (ok, dict(metric, interval=[-0.5, 0.0]), 60, 'interval_upper_below_zero'),
                 (ok, dict(metric, candidate=9.81), 60, 'mae_improvement_at_least_2_percent')]
        for comparison, m, ref, failed in cases:
            with self.subTest(failed=failed):
                gates = aw._gates(comparison, m, ref)
                self.assertFalse(gates[failed])
                self.assertEqual(sum(not v for v in gates.values()), 1)


class ManifestTests(Base):
    def test_manifest_pins_collections_and_keeps_permission_not_established(self):
        paths = collect(self.dir, days=3)
        m = bm.build(paths)
        self.assertEqual((m['format'], m['data_class'], m['source_permission']),
                         ('HYBRID_DATASET_MANIFEST_V1', 'REAL_HISTORICAL', 'NOT_ESTABLISHED'))
        self.assertEqual([f['kind'] for f in m['files']], ['COLLECTION'])
        import hashlib
        self.assertEqual(m['files'][0]['sha256'], hashlib.sha256(Path(paths[0]).read_bytes()).hexdigest())

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, 'COLLECTION_FILES_REQUIRED'):
            bm.build([])
        with self.assertRaisesRegex(ValueError, 'PRODUCTION_DATA_PATH_REFUSED'):
            bm.build(['/data/archive.json'])
        other = self.dir / 'x.json'
        other.write_text('{"payload": {"format": "OTHER"}}')
        with self.assertRaisesRegex(ValueError, 'COLLECTION_FORMAT_REQUIRED'):
            bm.build([str(other)])


class ReportRunnerTests(Base):
    def write_manifest(self, **kw):
        paths = collect(self.dir, **kw)
        manifest = self.dir / 'manifest.json'
        manifest.write_text(json.dumps(bm.build(paths)))
        return manifest, paths

    def test_report_and_summary_carry_label_reproducibility_and_failed_dates(self):
        manifest, _ = self.write_manifest(days=8, non_regular_day=3)
        out = self.dir / 'out'
        self.assertEqual(rr.main(['x', str(manifest), str(out)]), 0)
        self.assertEqual(sorted(p.name for p in out.iterdir()), [rr.REPORT_NAME, rr.SUMMARY_NAME])
        report_text = (out / rr.REPORT_NAME).read_text()
        report = json.loads(report_text)
        self.assertEqual(report['reproducibility'], 'REPRODUCIBILITY_NOT_GUARANTEED')
        self.assertEqual(report['label'], 'AVAILABILITY_ASSUMED_RESEARCH')
        self.assertEqual((report['cohort_games'], report['scored_reference_games'], report['unscored_cohort_games']), (21, 0, 21))
        c = report['collection']
        self.assertEqual((c['requested_dates'], c['validated_dates']), (8, 7))
        self.assertEqual([f['date'] for f in c['failed_dates']], ['20261011'])          # the non-regular day
        self.assertEqual(c['independent_completeness'], 'NOT_VERIFIED')
        self.assertNotIn('"events"', report_text)                                        # no raw documents
        from verified_analysis import MODEL_DIGEST
        self.assertEqual(report['model_digest'], MODEL_DIGEST)
        summary = (out / rr.SUMMARY_NAME).read_text()
        self.assertIn(f"- Kod kimliği: MODEL_DIGEST {MODEL_DIGEST} · commit {report['code_commit']}.", summary)
        for text in ('AVAILABILITY_ASSUMED_RESEARCH', 'REPRODUCIBILITY_NOT_GUARANTEED', 'Doğrulanamayan günler',
                     '20261011', 'NOT_ESTABLISHED', 'NO_ASSUMED_FIXTURE_AND_HISTORY_COHORT',
                     'Kohort 21 maç; referans modelle skorlanan 0, skorlanmayan 21'):
            self.assertIn(text, summary)                                                 # 8 days: no cohort at all

    def assert_nothing_published(self, out):
        self.assertFalse(out.exists())
        self.assertEqual(list(self.dir.glob('.*.tmp')), [])

    def test_a_file_changed_after_pinning_publishes_nothing(self):
        manifest, paths = self.write_manifest(days=3)
        original = rr.collection_summary

        def tamper(m):
            Path(paths[0]).write_text(Path(paths[0]).read_text() + ' ')
            return original(m)
        out = self.dir / 'out'
        with patch.object(rr, 'collection_summary', tamper):
            self.assertEqual(rr.main(['x', str(manifest), str(out)]), 1)
        self.assert_nothing_published(out)

    def test_a_missing_label_publishes_nothing(self):
        manifest, _ = self.write_manifest(days=3)
        real = rr.evaluate_assumed
        out = self.dir / 'out'
        with patch.object(rr, 'evaluate_assumed', lambda c, p: dict(real(c, p), label='OTHER')):
            self.assertEqual(rr.main(['x', str(manifest), str(out)]), 1)
        self.assert_nothing_published(out)

    def test_failure_after_the_first_file_publishes_neither(self):
        manifest, _ = self.write_manifest(days=3)
        out = self.dir / 'out'
        with patch.object(rr, 'summary_markdown', side_effect=OSError('disk full')):
            self.assertEqual(rr.main(['x', str(manifest), str(out)]), 1)
        self.assert_nothing_published(out)

    def test_existing_output_dir_is_never_overwritten(self):
        manifest, _ = self.write_manifest(days=3)
        out = self.dir / 'out'
        out.mkdir()
        (out / 'old.txt').write_text('keep')
        with patch.object(rr, 'evaluate_assumed', side_effect=AssertionError('must stop before the study')) as study:
            self.assertEqual(rr.main(['x', str(manifest), str(out)]), 1)
        study.assert_not_called()                                                        # refused before the long run
        self.assertEqual([p.name for p in out.iterdir()], ['old.txt'])


class IntegrityTests(TestCase):
    cohort = [[{'fixture_id': 'a'}], [{'fixture_id': 'b'}], [{'fixture_id': 'c'}]]

    def report(self, rows):
        return dict(label=rr.LABEL, cohorts={'NBA': {'model_rows': {'PRODUCTION_V1': [{'fixture_id': f} for f in rows]}}})

    def test_distinct_cohort_games_pass_even_when_some_are_unscored(self):
        rr.check_integrity({'files': []}, self.cohort, self.report(['a', 'c']))

    def test_duplicates_and_outside_games_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'DUPLICATE_SCORED_GAME:PRODUCTION_V1'):
            rr.check_integrity({'files': []}, self.cohort, self.report(['a', 'a']))
        with self.assertRaisesRegex(ValueError, 'SCORED_GAME_OUTSIDE_COHORT:PRODUCTION_V1'):
            rr.check_integrity({'files': []}, self.cohort, self.report(['a', 'z']))


class DateChunkTests(TestCase):
    def test_chunks_of_31_in_one_season(self):
        out = fd.chunks('20261021', '20261227', today=date(2026, 12, 28))
        self.assertEqual([len(c) for c in out], [31, 31, 6])
        self.assertEqual((out[0][0], out[-1][-1]), ('20261021', '20261227'))

    def test_refusals(self):
        for a, b, code in (('20261227', '20261021', 'FIRST_DATE_AFTER_LAST_DATE'),
                           ('20261021', '20261228', 'LAST_DATE_MUST_BE_IN_THE_PAST'),
                           ('20260601', '20260801', 'RANGE_MUST_STAY_IN_ONE_SEASON'),
                           ('20260701', '20270301', 'RANGE_TOO_LONG')):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, code):
                fd.chunks(a, b, today=date(2027, 6, 1) if code != 'LAST_DATE_MUST_BE_IN_THE_PAST' else date(2026, 12, 28))


class WorkflowTests(TestCase):
    def setUp(self):
        self.text = (ROOT / '.github/workflows/faz3-research-walkforward.yml').read_text(encoding='utf-8')

    def test_manual_only_read_only_and_no_secrets(self):
        on = self.text[self.text.index('\non:'):self.text.index('\npermissions:')]
        self.assertIn('workflow_dispatch:', on)
        for trigger in ('push:', 'schedule:', 'pull_request', 'workflow_run'):
            self.assertNotIn(trigger, on)
        self.assertRegex(self.text, r'permissions:\n  contents: read\n\n')
        for word in ('secrets.', 'FLY_API_TOKEN', 'flyctl', 'TELEGRAM', '/data'):
            self.assertNotIn(word, self.text)

    def test_run_confirmation_precedes_any_request_and_only_the_report_is_uploaded(self):
        t = self.text
        self.assertLess(t.index('test "$CONFIRM_RUN" = "RUN"'), t.index('season_archive_collect.py --live'))
        upload = t[t.index('- name: Upload the report only'):t.index('- name: Delete raw source documents')]
        self.assertIn('path: ${{ runner.temp }}/faz3-report/', upload)
        self.assertIn('if: ${{ success() }}', upload)
        delete = t[t.index('- name: Delete raw source documents'):]
        self.assertIn('if: ${{ always() }}', delete)
        self.assertIn('rm -rf "$RUNNER_TEMP/faz3-data"', delete)
        self.assertIn('python-version: "3.11"', t)
