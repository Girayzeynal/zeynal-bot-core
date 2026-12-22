"""V3 training store: native ESPN receipts -> point-in-time cohort -> real nba_dynamic.

* RealCaptureTests use the repository's captured ESPN documents
  (docs/evidence/issue90-native-20261118.json.gz). Expected fixtures and the row
  schema are pinned, and possessions are recomputed straight from the raw ESPN
  statistics in the test, independently of the store and of boxes.py.
* SyntheticLeagueTests build a small synthetic NBA league in native ESPN shape and
  run the real (unmodified) nba_dynamic.fit / predict on the store's cohort.
* SafetyTests cover the production-volume guard, request budget, cooldown,
  rejected documents, point-in-time admission and tampering.
Synthetic accuracy here is never evidence of real model quality.
"""
import ast
from contextlib import ExitStack
import fcntl
import os
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import nba_dynamic
from hybrid_engine.boxes import publish_json, url_for
from hybrid_engine.data import Abstain
from hybrid_engine.v3_training_store import SCOREBOARD, V3TrainingStore

ROOT = Path(__file__).resolve().parents[1]


def captured():
    with gzip.open(ROOT / 'docs/evidence/issue90-native-20261118.json.gz', 'rt') as f:
        w = json.load(f)
    if digest(w['payload']) != w['sha256']:
        raise ValueError('REAL_CAPTURE_PIN')
    return w['payload']


def text_with(value, key, literal):
    """JSON text with one value replaced by a raw literal such as NaN or Infinity."""
    return json.dumps(dict(value, **{key: '__X__'})).replace('"__X__"', literal)


def by_url(receipts, *, missing_status='NOT_FOUND'):
    table = {r['source_url']: r for r in receipts}
    calls = []

    def fetch(provider, url):
        calls.append(url)
        if url in table:
            return deepcopy(table[url])
        return dict(provider=provider, source_url=url, status=missing_status, http_status=404)
    fetch.calls = calls
    return fetch


class RealCaptureTests(TestCase):
    def setUp(self):
        self.capture = captured()
        self.now = self.capture['captured_at_utc'] + 60
        clock = patch('time.time', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.receipts = [dict(r, status=r.get('status', 'DOCUMENT_RECEIVED')) for r in self.capture['receipts']]
        self.scoreboard = next(r for r in self.receipts if '/scoreboard?' in r['source_url'])

    def store(self, fetch=None):
        return V3TrainingStore(Path(self.tmp.name) / 'v3', fetch or by_url(self.receipts),
                               request_interval_seconds=0)

    def test_real_scoreboard_and_summaries_produce_verified_boxes(self):
        store = self.store()
        added = store.add_scoreboard(self.scoreboard, 2026)
        self.assertGreaterEqual(added['completed_finals'], 5)
        report = store.acquire_boxes(2026, maximum=50)
        rows = store.cohort(2026, self.now)
        boxed = [r for (r,) in rows if r.get('box')]
        self.assertEqual(report['verified'], len(boxed))
        self.assertGreaterEqual(len(boxed), 4)
        for row in boxed:
            for side in ('home', 'away'):
                self.assertTrue(50 < row['box']['teams'][side]['possessions_estimate'] < 160)
            self.assertEqual(row['box']['possession_measurement'],
                             'BOX_ESTIMATE_FGA_PLUS_0.44FTA_MINUS_ORB_PLUS_TOTAL_TOV')

    def test_overtime_final_is_not_requested_as_box_training(self):
        store = self.store()
        store.add_scoreboard(self.scoreboard, 2026)
        rows = [r for (r,) in store.cohort(2026, self.now)]
        overtime = [r for r in rows if any(len(r['periods'][s]) != 4 for s in ('home', 'away'))]
        fetch = by_url(self.receipts)
        V3TrainingStore(Path(self.tmp.name) / 'v3', fetch, request_interval_seconds=0).acquire_boxes(2026, maximum=50)
        for row in overtime:
            self.assertNotIn(url_for(row), fetch.calls)

    ROW_KEYS = {'additional_fields_status', 'availability_evidence', 'away_team_id', 'box', 'box_versions',
                'efficiency', 'final_scores', 'fixture_id', 'fixture_start_utc', 'home_team_id',
                'ingested_at_utc', 'injuries', 'league', 'lineups', 'observed_at_utc', 'pace', 'periods',
                'player_statistics', 'prediction', 'provider', 'provider_fixture_ids', 'record_type',
                'rotation', 'season', 'source_available_at_utc', 'source_catalog_sha256', 'team_statistics',
                'team_statistics_status'}

    def test_pinned_fixtures_schema_and_raw_possessions(self):
        store = self.store()
        store.add_scoreboard(self.scoreboard, 2026)
        store.acquire_boxes(2026, maximum=50)
        rows = {r['provider_fixture_ids'][0]: r for (r,) in store.cohort(2026, self.now)}
        self.assertEqual(sorted(rows), ['401910002', '401910003', '401910004', '401910005', '401910006'])
        self.assertEqual(sorted(k for k, r in rows.items() if r.get('box')),
                         ['401910002', '401910003', '401910004', '401910006'])
        self.assertEqual(len(rows['401910005']['periods']['home']), 5)      # overtime final: no box
        for row in rows.values():
            self.assertEqual(set(row) | {'box', 'box_versions'}, self.ROW_KEYS)
        summaries = {r['source_url'].rsplit('=', 1)[1]: r['document'] for r in self.receipts
                     if '/summary?event=' in r['source_url']}
        for pid, row in rows.items():
            if not row.get('box'):
                continue
            for side in ('home', 'away'):
                team_id = row[side + '_team_id']
                team = next(t for t in summaries[pid]['boxscore']['teams'] if t['team']['id'] == team_id)
                stat = {v['name']: v['displayValue'] for v in team['statistics']}
                fga = int(stat['fieldGoalsMade-fieldGoalsAttempted'].split('-')[1])
                fta = int(stat['freeThrowsMade-freeThrowsAttempted'].split('-')[1])
                expected = fga + 0.44 * fta - int(stat['offensiveRebounds']) + int(stat['totalTurnovers'])
                with self.subTest(fixture=pid, side=side):
                    self.assertAlmostEqual(row['box']['teams'][side]['possessions_estimate'], expected, places=6)


# ---- synthetic native league -------------------------------------------------
TEAMS = ['1', '2', '3', '4', '5', '6']
DAY0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def team_box(points, rng):
    fgm3 = rng.randint(9, 15)
    ftm = rng.randint(12, 20)
    if (points - 3 * fgm3 - ftm) % 2:
        ftm += 1
    fgm2 = (points - 3 * fgm3 - ftm) // 2
    stats = {
        'fieldGoalsMade-fieldGoalsAttempted': f'{fgm2 + fgm3}-{fgm2 + fgm3 + rng.randint(38, 48)}',
        'threePointFieldGoalsMade-threePointFieldGoalsAttempted': f'{fgm3}-{fgm3 + rng.randint(18, 26)}',
        'freeThrowsMade-freeThrowsAttempted': f'{ftm}-{ftm + rng.randint(2, 7)}',
        'offensiveRebounds': str(rng.randint(7, 13)), 'defensiveRebounds': str(rng.randint(28, 38)),
        'turnovers': str(rng.randint(10, 16)), 'teamTurnovers': '1', 'fouls': str(rng.randint(15, 23)),
    }
    stats['totalTurnovers'] = str(int(stats['turnovers']) + 1)
    return [dict(name=k, displayValue=v) for k, v in stats.items()]


def synthetic_league(days=15, seed=7):
    """Three games a day for `days` days; every team plays daily."""
    rng = random.Random(seed)
    strength = {t: rng.uniform(-6, 6) for t in TEAMS}
    scoreboards, summaries, pid = [], [], 401700000
    for d in range(days):
        start = DAY0 + timedelta(days=d, hours=23)
        order = TEAMS[:]
        rng.shuffle(order)
        events = []
        for home, away in zip(order[::2], order[1::2]):
            pid += 1
            parts = {}
            for side, team, other in (('home', home, away), ('away', away, home)):
                mean = 27.5 + (strength[team] - strength[other]) / 4 + (0.8 if side == 'home' else 0)
                parts[side] = [max(15, int(rng.gauss(mean, 4))) for _ in range(4)]
            if sum(parts['home']) == sum(parts['away']):
                parts['home'][3] += 1
            status = {'type': {'state': 'post', 'completed': True, 'name': 'STATUS_FINAL'}}
            competitors = [dict(homeAway=s, team={'id': t}, score=str(sum(parts[s])),
                                linescores=[{'value': v} for v in parts[s]])
                           for s, t in (('home', home), ('away', away))]
            iso = start.strftime('%Y-%m-%dT%H:%MZ').replace('Z', ':00Z')
            event = dict(id=str(pid), date=iso, season={'year': 2027, 'type': 2}, status=deepcopy(status),
                         competitions=[dict(id=str(pid), date=iso, status=deepcopy(status),
                                            competitors=deepcopy(competitors))])
            events.append(event)
            header = dict(id=str(pid), league={'slug': 'nba'}, season={'year': 2027, 'type': 2},
                          competitions=[dict(id=str(pid), date=iso, status=deepcopy(status),
                                             competitors=deepcopy(competitors))])
            document = dict(header=header, boxscore=dict(teams=[
                dict(team={'id': t}, statistics=team_box(sum(parts[s]), rng))
                for s, t in (('home', home), ('away', away))]))
            observed = int(start.timestamp()) + 6 * 3600   # box fetched after the scoreboard
            summaries.append(dict(provider='ESPN', status='DOCUMENT_RECEIVED', http_status=200,
                                  source_url=f'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={pid}',
                                  document=document, document_sha256=digest(document),
                                  observed_at_utc=observed, ingested_at_utc=observed))
        document = dict(events=events)
        observed = int((start + timedelta(hours=5)).timestamp())
        scoreboards.append(dict(provider='ESPN', status='DOCUMENT_RECEIVED', http_status=200,
                                source_url=SCOREBOARD.format(day=start.strftime('%Y%m%d')),
                                document=document, document_sha256=digest(document),
                                observed_at_utc=observed, ingested_at_utc=observed))
    return scoreboards, summaries


class SyntheticLeagueTests(TestCase):
    def setUp(self):
        self.scoreboards, self.summaries = synthetic_league()
        self.now = max(r['ingested_at_utc'] for r in self.scoreboards + self.summaries) + 600
        clock = patch('time.time', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = V3TrainingStore(Path(self.tmp.name) / 'v3', by_url(self.scoreboards + self.summaries),
                                     daily_request_budget=500, request_interval_seconds=0)
        for d in range(15):
            self.store.observe_day((DAY0 + timedelta(days=d)).date(), 2026)
        self.report = self.store.acquire_boxes(2026, maximum=50)

    def test_all_regulation_finals_get_verified_boxes(self):
        status = self.store.status(2026, self.now)
        self.assertEqual(status['completed_finals'], 45)
        self.assertEqual(status['box_games'], 45)
        self.assertEqual(self.report['failures'], {})
        self.assertFalse(status['production_volume_used'])

    def test_real_v3_fit_and_predict_run_on_the_store_cohort(self):
        cohort = self.store.cohort(2026, self.now)
        model = nba_dynamic.fit(cohort, cutoff_utc=self.now)
        self.assertEqual(model['payload']['format'], nba_dynamic.VERSION)
        self.assertEqual(len(model['payload']['training_ids']), 45)
        self.assertEqual(model['sha256'], digest(model['payload']))
        target = dict(fixture_id='SYNTHETIC_FUTURE', league='NBA', season='2026/2027',
                      fixture_start_utc=self.now + 6 * 3600, home_team_id='1', away_team_id='2')
        forecast = nba_dynamic.predict(model, target, cutoff_utc=self.now)
        self.assertEqual(forecast.metadata['scenarios'], 10000)
        self.assertEqual(forecast.metadata['model_sha256'], model['sha256'])
        self.assertEqual(forecast.metadata['calibration_status'], 'NOT_CALIBRATED')

    def test_cohort_is_point_in_time(self):
        early = self.scoreboards[5]['ingested_at_utc']
        rows = self.store.cohort(2026, early)
        self.assertEqual(len(rows), 18)          # six days of three finals, nothing later
        self.assertTrue(all(r['fixture_start_utc'] < early for (r,) in rows))
        # Day-one finals are known (scoreboard) but their boxes are not yet observed.
        between = self.scoreboards[0]['ingested_at_utc']
        self.assertLess(between, min(r['ingested_at_utc'] for r in self.summaries))
        rows = self.store.cohort(2026, between)
        self.assertEqual(len(rows), 3)
        self.assertEqual([bool(r.get('box')) for (r,) in rows], [False, False, False])


class SafetyTests(TestCase):
    def setUp(self):
        self.scoreboards, self.summaries = synthetic_league(days=2)
        self.now = max(r['ingested_at_utc'] for r in self.scoreboards + self.summaries) + 600
        clock = patch('time.time', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'v3'

    def test_production_volume_is_refused(self):
        for path in ('/data', '/data/v3-training'):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'ISOLATED_FROM_PRODUCTION_VOLUME'):
                V3TrainingStore(path, by_url([]))

    def test_daily_request_budget_stops_collection_and_is_reported(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards + self.summaries),
                                daily_request_budget=3, request_interval_seconds=0)
        for d in range(2):
            store.observe_day((DAY0 + timedelta(days=d)).date(), 2026)
        report = store.acquire_boxes(2026, maximum=6)
        self.assertEqual(report['verified'], 1)
        self.assertEqual(report['failures'], {'V3_DAILY_REQUEST_BUDGET_EXHAUSTED': 1})
        self.assertEqual(store.requests_today(), 3)

    def test_rate_limit_sets_cooldown_and_blocks_further_requests(self):
        def limited(provider, url):
            return dict(provider=provider, source_url=url, status='RATE_LIMITED', http_status=429)
        store = V3TrainingStore(self.path, limited, request_interval_seconds=0)
        with self.assertRaisesRegex(Abstain, 'RATE_LIMITED'):
            store.observe_day(DAY0.date(), 2026)
        with self.assertRaisesRegex(Abstain, 'COOLDOWN_ACTIVE'):
            store.observe_day(DAY0.date(), 2026)
        self.assertEqual(store.requests_today(), 1)

    def test_rejected_box_document_is_never_stored(self):
        broken = deepcopy(self.summaries)
        target = broken[0]
        stats = target['document']['boxscore']['teams'][0]['statistics']
        next(s for s in stats if s['name'] == 'freeThrowsMade-freeThrowsAttempted')['displayValue'] = '0-5'
        target['document_sha256'] = digest(target['document'])
        store = V3TrainingStore(self.path, by_url(self.scoreboards + broken), request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        report = store.acquire_boxes(2026, maximum=6)
        self.assertEqual(report['verified'], 2)
        self.assertEqual(sum(report['failures'].values()), 1)
        self.assertEqual(len(list(store.boxes.glob('*.json'))), 2)
        rows = store.cohort(2026, self.now)
        self.assertEqual(sum(1 for (r,) in rows if r.get('box')), 2)

    def test_tampered_stored_scoreboard_fails_closed(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        path = next(store.sources.glob('scoreboard-*.json'))
        value = json.loads(path.read_text())
        value['record']['receipt']['document']['events'][0]['competitions'][0]['competitors'][0]['score'] = '999'
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'V3_STORE_RECORD_HASH_MISMATCH'):
            store.cohort(2026, self.now)

    def test_backdated_clock_in_any_stored_record_fails_closed(self):
        for folder, pattern in (('sources', 'scoreboard-*.json'), ('boxes', '*.json')):
            with self.subTest(folder=folder):
                path = Path(self.tmp.name) / ('clock-' + folder)
                store = V3TrainingStore(path, by_url(self.scoreboards + self.summaries), request_interval_seconds=0)
                store.observe_day(DAY0.date(), 2026)
                store.acquire_boxes(2026, maximum=6)
                target = sorted(getattr(store, folder).glob(pattern))[0]
                value = json.loads(target.read_text())
                value['record']['receipt']['ingested_at_utc'] -= 86400      # document hash unchanged
                value['record']['receipt']['observed_at_utc'] -= 86400
                target.write_text(json.dumps(value))
                with self.assertRaisesRegex(ValueError, 'V3_STORE_RECORD_HASH_MISMATCH'):
                    store.cohort(2026, self.now)

    def test_total_run_cap_holds_across_utc_midnight(self):
        fetch = by_url(self.scoreboards + self.summaries)
        midnight = (DAY0 + timedelta(days=3)).timestamp()
        with patch('time.time', return_value=midnight - 10):
            store = V3TrainingStore(self.path, fetch, daily_request_budget=50, total_request_cap=2,
                                    request_interval_seconds=0)
            store.observe_day(DAY0.date(), 2026)
        with patch('time.time', return_value=midnight + 10):
            self.assertEqual(store.requests_today(), 0)          # daily counter reset
            store.observe_day((DAY0 + timedelta(days=1)).date(), 2026)
            report = store.acquire_boxes(2026, maximum=3)
            self.assertEqual(report['failures'], {'V3_TOTAL_REQUEST_CAP_REACHED': 1})
            with self.assertRaisesRegex(Abstain, 'V3_TOTAL_REQUEST_CAP_REACHED'):
                store.observe_day(DAY0.date(), 2026)
        self.assertEqual(len(fetch.calls), 2)
        self.assertEqual(store.requests_total(), 2)

    def test_invalid_state_files_fail_closed(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        state = self.path / 'source-state.json'
        good = dict(day='20261101', count=1, total=1, last_request_utc=0.0, cooldown_until_utc=0)
        cases = {'corrupt': '{not json', 'missing_field': json.dumps({k: v for k, v in good.items() if k != 'total'}),
                 'negative_count': json.dumps(dict(good, count=-1)), 'total_below_count': json.dumps(dict(good, total=0)),
                 'extra_field': json.dumps(dict(good, extra=1)), 'bad_day': json.dumps(dict(good, day='yesterday')),
                 'nan_clock': text_with(good, 'last_request_utc', 'NaN'),
                 'infinite_clock': text_with(good, 'last_request_utc', 'Infinity'),
                 'negative_infinite_clock': text_with(good, 'last_request_utc', '-Infinity'),
                 'far_future_clock': json.dumps(dict(good, last_request_utc=self.now + 10 * 86400)),
                 'far_future_cooldown': json.dumps(dict(good, cooldown_until_utc=int(self.now) + 10 * 86400)),
                 'not_a_calendar_day': json.dumps(dict(good, day='99999999')),
                 'february_30': json.dumps(dict(good, day='20270230')),
                 'month_13': json.dumps(dict(good, day='20261301')),
                 'future_day': json.dumps(dict(good, day=(datetime.fromtimestamp(self.now, timezone.utc)
                                                          + timedelta(days=3)).strftime('%Y%m%d')))}
        for name, text in cases.items():
            with self.subTest(case=name):
                state.write_text(text)
                with self.assertRaisesRegex(ValueError, 'V3_SOURCE_STATE_INVALID'):
                    store.observe_day(DAY0.date(), 2026)
        state.unlink()

    def test_valid_earlier_day_resets_only_the_daily_counter_not_the_run_cap(self):
        fetch = by_url(self.scoreboards)
        store = V3TrainingStore(self.path, fetch, daily_request_budget=1, total_request_cap=2,
                                request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        state = json.loads((self.path / 'source-state.json').read_text())
        state['day'] = '20261101'                                         # deliberate edit to an earlier day
        (self.path / 'source-state.json').write_text(json.dumps(state))
        store.observe_day((DAY0 + timedelta(days=1)).date(), 2026)        # daily counter reset (documented)
        state = json.loads((self.path / 'source-state.json').read_text())
        state['day'] = '20261101'
        (self.path / 'source-state.json').write_text(json.dumps(state))
        with self.assertRaisesRegex(Abstain, 'V3_TOTAL_REQUEST_CAP_REACHED'):
            store.observe_day(DAY0.date(), 2026)
        self.assertEqual(len(fetch.calls), 2)

    def test_wait_never_exceeds_the_request_interval(self):
        slept = []
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=2, sleep=slept.append)
        store.observe_day(DAY0.date(), 2026)
        state = json.loads((self.path / 'source-state.json').read_text())
        state['last_request_utc'] = self.now + 3600                     # within the accepted horizon
        (self.path / 'source-state.json').write_text(json.dumps(state))
        store.observe_day((DAY0 + timedelta(days=1)).date(), 2026)
        self.assertEqual(slept, [2])

    def test_state_is_never_written_with_non_finite_numbers(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        with self.assertRaises(ValueError):
            store._write_state(dict(day=None, count=0, total=0, last_request_utc=float('nan'), cooldown_until_utc=0))
        self.assertFalse((self.path / 'source-state.json').exists())

    def test_symlinked_lock_or_state_file_is_refused(self):
        outside = Path(self.tmp.name) / 'outside'
        outside.write_text('')
        for name in ('source-state.lock', 'source-state.json', 'store.lock'):
            with self.subTest(file=name):
                path = Path(self.tmp.name) / ('v3-' + name)
                store = V3TrainingStore(path, by_url(self.scoreboards), request_interval_seconds=0)
                os.symlink(outside, path / name)
                with self.assertRaisesRegex(ValueError, 'V3_STORE_SYMLINK_REFUSED'):
                    store.observe_day(DAY0.date(), 2026)
        self.assertEqual(outside.read_text(), '')

    def test_store_budget_counts_the_new_file(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        used = sum(p.stat().st_size for p in self.path.rglob('*.json'))
        with patch('hybrid_engine.v3_training_store.MAX_STORE_BYTES', used + 100):
            with self.assertRaisesRegex(ValueError, 'V3_STORE_BUDGET_EXCEEDED'):
                store.observe_day((DAY0 + timedelta(days=1)).date(), 2026)
        self.assertEqual(len(list(store.sources.glob('*.json'))), 1)

    def test_busy_store_lock_writes_nothing(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        with open(self.path / 'store.lock', 'a+') as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with self.assertRaisesRegex(Abstain, 'V3_STORE_LOCK_BUSY'):
                store.observe_day(DAY0.date(), 2026)
        self.assertEqual(list(store.sources.glob('*.json')), [])

    def test_state_writes_leave_no_fixed_temporary_file(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        self.assertFalse((self.path / 'source-state.tmp').exists())
        self.assertEqual(sorted(p.name for p in self.path.glob('.source-state-*')), [])

    def test_oversized_record_is_refused_before_writing(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        with patch('hybrid_engine.v3_training_store.MAX_FILE_BYTES', 1024):
            with self.assertRaisesRegex(ValueError, 'V3_STORE_FILE_TOO_LARGE'):
                store.observe_day(DAY0.date(), 2026)
        self.assertEqual(list(store.sources.glob('*.json')), [])

    def test_store_script_and_tests_do_not_import_v2(self):
        for name in ('hybrid_engine/v3_training_store.py', 'scripts/v3_training_readiness.py',
                     'tests/test_v3_training_store.py'):
            tree = ast.parse((ROOT / name).read_text())
            modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            with self.subTest(file=name):
                self.assertFalse({m for m in modules if m and ('adaptive' in m or 'issue90' in m)})

    def test_budget_and_spacing_are_shared_across_instances_and_restarts(self):
        fetch = by_url(self.scoreboards + self.summaries)
        first = V3TrainingStore(self.path, fetch, daily_request_budget=3, request_interval_seconds=0)
        first.observe_day(DAY0.date(), 2026)
        first.observe_day((DAY0 + timedelta(days=1)).date(), 2026)
        slept = []
        restarted = V3TrainingStore(self.path, fetch, daily_request_budget=3,
                                    request_interval_seconds=5, sleep=slept.append)
        self.assertEqual(restarted.requests_today(), 2)
        restarted.acquire_boxes(2026, maximum=1)
        self.assertEqual(len(slept), 1)             # spacing remembered from the earlier process
        self.assertAlmostEqual(slept[0], 5, places=3)
        with self.assertRaisesRegex(Abstain, 'BUDGET_EXHAUSTED'):
            restarted.observe_day(DAY0.date(), 2026)
        self.assertEqual(len(fetch.calls), 3)

    def test_busy_lock_sends_no_request(self):
        fetch = by_url(self.scoreboards)
        store = V3TrainingStore(self.path, fetch, request_interval_seconds=0)
        with open(self.path / 'source-state.lock', 'a+') as other:
            fcntl.flock(other, fcntl.LOCK_EX)        # another collector holds the lock
            with self.assertRaisesRegex(Abstain, 'V3_SOURCE_LOCK_BUSY'):
                store.observe_day(DAY0.date(), 2026)
        self.assertEqual(fetch.calls, [])
        self.assertEqual(store.requests_today(), 0)

    def test_symbolic_links_on_the_store_path_are_refused(self):
        real = Path(self.tmp.name) / 'real'
        real.mkdir()
        link = Path(self.tmp.name) / 'link'
        os.symlink(real, link)
        with self.assertRaisesRegex(ValueError, 'SYMLINK'):
            V3TrainingStore(link / 'v3', by_url([]))
        self.assertEqual(list(real.iterdir()), [])    # nothing created through the link
        to_data = Path(self.tmp.name) / 'to-data'
        os.symlink('/data', to_data)
        with self.assertRaisesRegex(ValueError, 'ISOLATED_FROM_PRODUCTION_VOLUME|SYMLINK'):
            V3TrainingStore(to_data / 'v3', by_url([]))
        store = V3TrainingStore(self.path, by_url(self.scoreboards), request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        stored = next(store.sources.glob('scoreboard-*.json'))
        outside = Path(self.tmp.name) / 'outside.json'
        outside.write_text(stored.read_text())
        stored.unlink()
        os.symlink(outside, stored)
        with self.assertRaisesRegex(ValueError, 'V3_STORE_FILE_REFUSED'):
            store.cohort(2026, self.now)

    def test_box_receipt_of_another_game_under_this_name_fails_closed(self):
        store = V3TrainingStore(self.path, by_url(self.scoreboards + self.summaries), request_interval_seconds=0)
        store.observe_day(DAY0.date(), 2026)
        store.acquire_boxes(2026, maximum=6)
        first, second = sorted(store.boxes.glob('*.json'))[:2]
        first_key, second_name = first.stem.split('-')[0], second.stem.split('-')[1]
        first.unlink()
        # A complete, self-consistent record of another game filed under this game's key.
        os.replace(second, store.boxes / (first_key + '-' + second_name + '.json'))
        with self.assertRaisesRegex(ValueError, 'V3_STORE_RECORD_HASH_MISMATCH'):
            store.cohort(2026, self.now)


class ReadinessTests(TestCase):
    def setUp(self):
        self.scoreboards, self.summaries = synthetic_league()
        self.last = max(r['ingested_at_utc'] for r in self.scoreboards + self.summaries)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with patch('time.time', return_value=self.last + 600):
            self.store = V3TrainingStore(Path(self.tmp.name) / 'v3', by_url(self.scoreboards + self.summaries),
                                         daily_request_budget=500, request_interval_seconds=0)
            for d in range(15):
                self.store.observe_day((DAY0 + timedelta(days=d)).date(), 2026)
            self.store.acquire_boxes(2026, maximum=50)

    def readiness(self, cutoff):
        with patch('time.time', return_value=cutoff):
            return self.store.readiness(2026, cutoff)

    def test_ready_when_fit_and_predict_gates_are_met(self):
        r = self.readiness(self.last + 600)
        self.assertEqual(r['status'], 'V3_TRAINING_DATA_READY', r)
        self.assertEqual((r['box_games'], r['teams_seen'], r['teams_not_ready']), (45, 6, []))
        self.assertTrue(all(v['games'] == 15 for v in r['per_team'].values()))

    def test_stale_teams_are_reported_after_fourteen_days(self):
        r = self.readiness(self.last + 15 * 86400)
        self.assertEqual(r['status'], 'V3_TRAINING_DATA_NOT_READY')
        self.assertEqual(r['reasons'], ['TEAMS_BELOW_PREDICT_HISTORY_GATE'])
        self.assertEqual(len(r['teams_not_ready']), 6)

    def test_too_few_box_games_are_reported(self):
        early = self.scoreboards[3]['ingested_at_utc'] + 7 * 3600
        r = self.readiness(early)
        self.assertLess(r['box_games'], 30)
        self.assertIn('BOX_GAMES_BELOW_MINIMUM', r['reasons'])

    def test_readiness_matches_real_fit_and_predict_outcomes(self):
        # READY: fit accepts exactly the counted games and predict works for every pairing.
        cutoff = self.last + 600
        r = self.readiness(cutoff)
        with patch('time.time', return_value=cutoff):
            model = nba_dynamic.fit(self.store.cohort(2026, cutoff), cutoff_utc=cutoff)
            self.assertEqual(len(model['payload']['training_ids']), r['box_games'])
            for home in TEAMS:
                for away in TEAMS:
                    if home != away:
                        nba_dynamic.predict(model, dict(fixture_id='F' + home + away, league='NBA',
                            season='2026/2027', fixture_start_utc=cutoff + 7200,
                            home_team_id=home, away_team_id=away), cutoff_utc=cutoff)
        # NOT READY (stale): predict refuses with the gate readiness reported.
        stale = self.last + 15 * 86400
        self.assertIn('TEAMS_BELOW_PREDICT_HISTORY_GATE', self.readiness(stale)['reasons'])
        with patch('time.time', return_value=stale):
            model = nba_dynamic.fit(self.store.cohort(2026, stale), cutoff_utc=stale)
            with self.assertRaisesRegex(Abstain, 'DYNAMIC_RECENT_TEAM_HISTORY_REQUIRED'):
                nba_dynamic.predict(model, dict(fixture_id='FX', league='NBA', season='2026/2027',
                    fixture_start_utc=stale + 7200, home_team_id='1', away_team_id='2'), cutoff_utc=stale)
        # NOT READY (too few boxes): fit refuses with the gate readiness reported.
        early = self.scoreboards[3]['ingested_at_utc'] + 7 * 3600
        self.assertIn('BOX_GAMES_BELOW_MINIMUM', self.readiness(early)['reasons'])
        with patch('time.time', return_value=early), self.assertRaisesRegex(Abstain, 'THIRTY_NATIVE_BOX_GAMES'):
            nba_dynamic.fit(self.store.cohort(2026, early), cutoff_utc=early)

    def test_readiness_thresholds_equal_the_literals_predict_enforces(self):
        import inspect
        source = inspect.getsource(nba_dynamic.predict)
        self.assertIn("len(entries)<6", source)
        self.assertIn("cutoff_utc-max(r['start'] for r in entries)>14*86400", source)
        self.assertEqual((nba_dynamic.POLICY['minimum_team_games'], nba_dynamic.POLICY['maximum_team_age_days'],
                          nba_dynamic.POLICY['minimum_games']), (6, 14, 30))

    def test_readiness_script_reports_without_writing_outside_a_temporary_directory(self):
        import scripts.v3_training_readiness as script
        fetch = by_url(self.scoreboards + self.summaries)
        with patch('time.time', return_value=self.last + 600), \
                patch.object(script, 'fetch_document', fetch), \
                patch('builtins.print') as printed:
            code = script.main(['--first-day', DAY0.date().isoformat(),
                                '--last-day', (DAY0 + timedelta(days=14)).date().isoformat(),
                                '--interval-seconds', '0'])
        report = json.loads(printed.call_args.args[0])
        self.assertEqual((code, report['status']), (0, 'READY'))
        self.assertEqual(report['model_gates']['status'], 'V3_TRAINING_DATA_READY')
        self.assertEqual((report['failed_days'], report['boxes_still_missing']), ([], 0))
        self.assertEqual((report['model_fitted'], report['forecasts_created']), (False, 0))

    def run_script(self, receipts, *extra, patches=()):
        import scripts.v3_training_readiness as script
        with ExitStack() as stack:
            stack.enter_context(patch('time.time', return_value=self.last + 600))
            stack.enter_context(patch.object(script, 'fetch_document', by_url(receipts)))
            printed = stack.enter_context(patch('builtins.print'))
            for p in patches:
                stack.enter_context(p)
            code = script.main(['--first-day', DAY0.date().isoformat(),
                                '--last-day', (DAY0 + timedelta(days=14)).date().isoformat(),
                                '--interval-seconds', '0', *extra])
        return code, json.loads(printed.call_args.args[0])

    def test_a_missing_day_is_a_source_error_never_ready(self):
        receipts = [r for r in self.scoreboards if '20261105' not in r['source_url']] + self.summaries
        code, report = self.run_script(receipts)
        self.assertEqual((code, report['status']), (4, 'SOURCE_ERROR'))
        self.assertEqual(report['failed_days'], ['2026-11-05'])
        self.assertEqual(report['model_gates']['status'], 'V3_TRAINING_DATA_READY')   # gates alone would say ready

    def test_an_invalid_day_document_is_an_incomplete_collection(self):
        receipts = deepcopy(self.scoreboards) + self.summaries
        receipts[4]['document_sha256'] = '0' * 64                               # fails the receipt pin
        code, report = self.run_script(receipts)
        self.assertEqual((code, report['status']), (3, 'COLLECTION_INCOMPLETE'))
        self.assertEqual(report['failed_days'], ['2026-11-05'])

    def test_missing_game_summaries_are_an_incomplete_collection(self):
        receipts = self.scoreboards + self.summaries[:-1]
        code, report = self.run_script(receipts)
        self.assertEqual((code, report['status']), (4, 'SOURCE_ERROR'))       # 404 summary = source failure
        self.assertEqual(report['boxes_still_missing'], 1)
        receipts = deepcopy(self.scoreboards + self.summaries)
        receipts[-1]['document']['boxscore']['teams'][0]['statistics'][0]['displayValue'] = '0-1'
        receipts[-1]['document_sha256'] = digest(receipts[-1]['document'])
        code, report = self.run_script(receipts)
        self.assertEqual((code, report['status']), (3, 'COLLECTION_INCOMPLETE'))
        self.assertEqual(report['boxes_still_missing'], 1)

    def test_request_cap_stop_is_an_incomplete_collection(self):
        code, report = self.run_script(self.scoreboards + self.summaries, '--request-budget', '20')
        self.assertEqual((code, report['status']), (3, 'COLLECTION_INCOMPLETE'))
        self.assertEqual(report['stopped_by'], 'V3_TOTAL_REQUEST_CAP_REACHED')
        self.assertEqual(report['requests_used'], 20)

    def test_broken_state_file_is_an_integrity_error_and_the_report_is_still_written(self):
        broken = patch('hybrid_engine.v3_training_store.V3TrainingStore._read_state',
                       side_effect=ValueError('V3_SOURCE_STATE_INVALID'))
        code, report = self.run_script(self.scoreboards + self.summaries, patches=[broken])
        self.assertEqual((code, report['status']), (5, 'STORE_INTEGRITY_ERROR'))
        self.assertEqual(report['store_integrity_error'], 'V3_SOURCE_STATE_INVALID')
        self.assertIsNone(report['requests_used'])
        days = list(report['scoreboard_days'].values())
        self.assertEqual(days[0], 'V3_SOURCE_STATE_INVALID')              # collection stops at the first one
        self.assertEqual(set(days[1:]), {'NOT_ATTEMPTED_V3_SOURCE_STATE_INVALID'})

    def test_store_verification_failure_is_an_integrity_error(self):
        broken = patch('hybrid_engine.v3_training_store.V3TrainingStore.readiness',
                       side_effect=ValueError('V3_STORE_RECORD_HASH_MISMATCH'))
        code, report = self.run_script(self.scoreboards + self.summaries, patches=[broken])
        self.assertEqual((code, report['status']), (5, 'STORE_INTEGRITY_ERROR'))
        self.assertEqual(report['store_integrity_error'], 'V3_STORE_RECORD_HASH_MISMATCH')
