"""V3 training store: native ESPN receipts -> point-in-time cohort -> real nba_dynamic.

* RealCaptureTests use the repository's captured ESPN documents
  (docs/evidence/issue90-native-20261118.json.gz) and compare the new store
  with the V2 FeatureStore as a read-only oracle: same receipts, same rows.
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

    def test_same_receipts_give_the_same_cohort_as_the_v2_feature_store(self):
        # V2 is only read here as an oracle for the row shape; nothing of V2 is
        # imported by the store module and no V2 file or directory is changed.
        from hybrid_engine.adaptive_data import FeatureStore
        store = self.store()
        store.add_scoreboard(self.scoreboard, 2026)
        store.acquire_boxes(2026, maximum=50)
        oracle = FeatureStore(Path(self.tmp.name) / 'v2-oracle', [], by_url(self.receipts))
        oracle.observe(self.scoreboard, 'NBA', 2026)
        (oracle.boxes / 'box-receipts').mkdir(parents=True, exist_ok=True)
        for box in store.boxes.glob('*.json'):
            publish_json(oracle.boxes / 'box-receipts' / box.name, json.loads(box.read_text()))
        mine = store.cohort(2026, self.now)
        theirs = oracle.cohort('NBA', 2026, self.now)
        key = lambda versions: versions[0]['fixture_id']
        self.assertEqual(sorted(mine, key=key), sorted(theirs, key=key))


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
        value['receipt']['document']['events'][0]['competitions'][0]['competitors'][0]['score'] = '999'
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'V3_NATIVE_RECEIPT_PIN_OR_CLOCK'):
            store.cohort(2026, self.now)

    def test_store_module_does_not_import_v2(self):
        source = (ROOT / 'hybrid_engine/v3_training_store.py').read_text()
        modules = {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)}
        modules |= {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse({m for m in modules if m and 'adaptive' in m})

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
        first.unlink()
        first.write_text(second.read_text())
        with self.assertRaisesRegex(ValueError, 'V3_NATIVE_RECEIPT_PIN_OR_CLOCK'):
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
        self.assertEqual(code, 0)
        self.assertEqual(report['readiness']['status'], 'V3_TRAINING_DATA_READY')
        self.assertEqual((report['model_fitted'], report['forecasts_created']), (False, 0))
