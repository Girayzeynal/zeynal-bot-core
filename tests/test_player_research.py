"""Oyuncu modeli araştırması: extraction, features, leakage, fit, walk-forward wiring, runner and workflow."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import player_research as pr
from hybrid_engine.data import Abstain, load_manifest
import tests.test_faz3_assumed_research as faz30
from tests.test_hybrid_foundation import box_fixture
from tests.test_season_archive_audit import NOW

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import build_research_manifest as bm  # noqa: E402
import collect_player_boxes as cp  # noqa: E402
import run_player_research as rr  # noqa: E402

KEYS = ['minutes', 'points', 'fieldGoalsMade-fieldGoalsAttempted', 'threePointFieldGoalsMade-threePointFieldGoalsAttempted',
        'freeThrowsMade-freeThrowsAttempted', 'rebounds', 'assists', 'turnovers', 'steals', 'blocks',
        'offensiveRebounds', 'defensiveRebounds', 'fouls', 'plusMinus']
NAMES = ['MIN', 'PTS', 'FG', '3PT', 'FT', 'REB', 'AST', 'TO', 'STL', 'BLK', 'OREB', 'DREB', 'PF', '+/-']


def stat_line(points, minutes=20):
    fgm, ftm = points // 2, points % 2
    return [str(minutes), str(points), f'{fgm}-{fgm + 3}', '0-1', f'{ftm}-{ftm + 1}', '5', '3', '2', '1', '0', '1', '4', '2', '+1']


def athlete(pid, points, minutes=20, dnp=False):
    return dict(athlete=dict(id=pid, displayName='Name ' + pid), starter=False, didNotPlay=dnp,
                stats=[] if dnp else stat_line(points, minutes))


def summary(columns='keys'):
    row, receipt = box_fixture()
    split = {'1': [30, 25, 20, 15, 10], '2': [30, 30, 20, 10]}
    players = []
    for tid, points in split.items():
        athletes = [athlete(f'{tid}0{i}', p) for i, p in enumerate(points)] + [athlete(f'{tid}99', 0, dnp=True)]
        group = dict(athletes=athletes, **({'keys': KEYS, 'names': NAMES} if columns == 'keys' else {'names': NAMES}))
        players.append(dict(team=dict(id=tid), statistics=[group]))
    receipt['document']['boxscore']['players'] = players
    receipt['document_sha256'] = digest(receipt['document'])
    return row, receipt


class ExtractionTests(TestCase):
    def test_lines_are_read_and_checked_against_the_final_score(self):
        row, receipt = summary()
        rows = pr.player_rows(receipt['document'], row)
        star = next(p for p in rows if p['player_id'] == '100')
        self.assertEqual((star['pts'], star['fgm'], star['fga'], star['ftm'], star['fta'], star['oreb'], star['dreb']),
                         (30, 15, 18, 0, 1, 1, 4))
        self.assertEqual(sum(p['pts'] for p in rows if p['team_id'] == '1'), 100)
        dnp = next(p for p in rows if p['player_id'] == '199')
        self.assertEqual((dnp['played'], dnp['minutes']), (False, 0))

    def test_names_alone_are_enough_when_keys_are_absent(self):
        row, receipt = summary(columns='names')
        self.assertEqual(len(pr.player_rows(receipt['document'], row)), 11)

    def test_every_inconsistency_rejects_the_whole_game(self):
        cases = {
            'PLAYER_POINTS_TEAM_TOTAL_CONFLICT': lambda d: d['boxscore']['players'][0]['statistics'][0]['athletes'].pop(0),
            'PLAYER_POINTS_ARITHMETIC_CONFLICT': lambda d: d['boxscore']['players'][0]['statistics'][0]['athletes'][0]['stats'].__setitem__(1, '31'),
            'PLAYER_MADE_EXCEEDS_ATTEMPTED': lambda d: d['boxscore']['players'][0]['statistics'][0]['athletes'][0]['stats'].__setitem__(2, '15-14'),
            'PLAYER_STAT_FIELD_MISSING': lambda d: d['boxscore']['players'][0]['statistics'][0].__setitem__('keys', KEYS[:-3] + ['x', 'y', 'z']),
            'PLAYER_TEAM_NOT_IN_FIXTURE': lambda d: d['boxscore']['players'][0]['team'].__setitem__('id', '9'),
            'PLAYER_ID_INVALID_OR_DUPLICATE': lambda d: d['boxscore']['players'][1]['statistics'][0]['athletes'][0]['athlete'].__setitem__('id', '100'),
            'PLAYER_DNP_WITH_STATS': lambda d: d['boxscore']['players'][0]['statistics'][0]['athletes'][-1].__setitem__('stats', stat_line(4)),
            'PLAYER_STAT_NOT_INTEGER': lambda d: d['boxscore']['players'][0]['statistics'][0]['athletes'][0]['stats'].__setitem__(0, '34:10'),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                row, receipt = summary()
                change(receipt['document'])
                with self.assertRaisesRegex(ValueError, reason):
                    pr.player_rows(receipt['document'], row)

    def test_collection_validates_identity_with_the_pinned_box_check_and_keeps_no_documents(self):
        row, receipt = summary()
        other = dict(row, fixture_id='other', provider_fixture_ids=['401000002'], fixture_start_utc=row['fixture_start_utc'] + 1)
        calls = []

        def fetch(provider, url):
            calls.append(url)
            return dict(deepcopy(receipt), source_url=url)  # the second game gets the first game's document
        with patch('time.time', return_value=receipt['ingested_at_utc'] + 10):
            archive = pr.collect_players([[row], [other]], fetch, interval=0)
        self.assertEqual([g['fixture_id'] for g in archive['games']], ['fixture'])
        self.assertEqual(archive['failures'], [dict(fixture_id='other', reason='NBA_BOX_FINAL_IDENTITY_CONFLICT')])
        text = json.dumps(archive)
        for raw in ('"document":', '"boxscore"', '"header"', '"athlete"', 'Name 1'):
            self.assertNotIn(raw, text)
        self.assertFalse(archive['raw_documents_kept'])
        self.assertEqual(len(calls), 2)

    def test_a_denied_source_stops_collection(self):
        row, _ = summary()
        rows = [[dict(row, fixture_id=f'g{i}', fixture_start_utc=row['fixture_start_utc'] + i)] for i in range(4)]
        calls = []

        def fetch(provider, url):
            calls.append(url)
            return dict(status='SOURCE_ACCESS_DENIED', http_status=403)
        archive = pr.collect_players(rows, fetch, interval=0)
        self.assertEqual(len(calls), 1)
        self.assertEqual([f['reason'] for f in archive['failures']],
                         ['SOURCE_ACCESS_DENIED'] + ['NOT_REQUESTED_AFTER_SOURCE_DENIED_OR_RATE_LIMITED'] * 3)


def line(pid, team, minutes, points=10, **extra):
    fgm, ftm = points // 2, points % 2
    out = dict(player_id=pid, team_id=team, played=minutes > 0, minutes=minutes, pts=points, fgm=fgm, fga=fgm + 3,
               fg3m=0, fg3a=1, ftm=ftm, fta=ftm + 1, oreb=1, dreb=4, ast=3, stl=1, blk=0, tov=2, pf=2)
    out.update(extra)
    return out


class FeatureTests(TestCase):
    def test_game_score_is_hollinger(self):
        p = dict(pts=20, fgm=8, fga=15, fta=5, ftm=4, oreb=2, dreb=6, stl=1, ast=5, blk=1, pf=3, tov=2)
        self.assertAlmostEqual(pr.game_score(p), 20 + 3.2 - 10.5 - .4 + 1.4 + 1.8 + 1 + 3.5 + .7 - 1.2 - 2)

    def history(self, star_games, n=10):
        """Team X: ten games; the star (s) plays the listed games; a bench player (b) every game; the rest (r) every game."""
        rows, boxes = [], {}
        for i in range(n):
            fid = f'h{i}'
            rows.append(dict(fixture_id=fid, fixture_start_utc=1000 + i, home_team_id='X', away_team_id='Y',
                             periods=dict(home=[25] * 4, away=[24] * 4)))
            players = [line('r', 'X', 30, 12), line('b', 'X', 5, 2), line('y', 'Y', 30, 10)]
            if i in star_games:
                players.append(line('s', 'X', 36, 30))
            boxes[fid] = dict(fixture_id=fid, players=players)
        return rows, boxes

    def cut(self, rows):
        return SimpleNamespace(history=rows, target=dict(fixture_id='t', home_team_id='X', away_team_id='Y',
                                                         fixture_start_utc=5000))

    def test_rates_are_pre_cutoff_shrunk_toward_the_replacement_level(self):
        rows, boxes = self.history(range(10))
        ratings = pr.Ratings(rows, boxes, 5000)
        bench = pr.game_score(line('b', 'X', 5, 2))
        self.assertAlmostEqual(ratings.replacement, bench / 5)
        star = pr.game_score(line('s', 'X', 36, 30))
        self.assertAlmostEqual(ratings.rate('s'), (10 * star + 300 * bench / 5) / (360 + 300))
        self.assertAlmostEqual(ratings.rate('unknown'), ratings.replacement)
        with self.assertRaises(ValueError):
            pr.Ratings(rows, boxes, 1005)                              # history after the cutoff

    def test_only_the_change_against_the_window_average_counts(self):
        cases = [(range(10), set(), -1.0),          # played ten of ten, out tonight: full value lost
                 (range(5), set(), -.5),            # half the window, out: half
                 ((), set(), 0.0),                  # absent the whole window and out again: already absorbed
                 (range(9), {'s'}, .1)]             # out only in the last game, plays tonight (oracle)
        for star_games, oracle, share in cases:
            with self.subTest(star_games=list(star_games), share=share):
                rows, boxes = self.history(star_games)
                boxes['t'] = dict(fixture_id='t', players=[line(pid, 'X', 30) for pid in ('r', 'b', *oracle)])
                ratings = pr.Ratings(rows, boxes, 5000)
                value = (ratings.rate('s') - ratings.replacement) * 36
                delta, _ = pr.team_delta(self.cut(rows), boxes, ratings, 'home', pr.ORACLE)
                self.assertAlmostEqual(delta, share * value)

    def test_last_game_uses_the_most_recent_window_game_and_never_the_target(self):
        rows, boxes = self.history(range(9))                            # star missed the last game
        ratings = pr.Ratings(rows, boxes, 5000)
        before, _ = pr.team_delta(self.cut(rows), boxes, ratings, 'home', pr.PRIMARY)
        boxes['t'] = dict(fixture_id='t', players=[line('s', 'X', 40, 50)])
        after, _ = pr.team_delta(self.cut(rows), boxes, ratings, 'home', pr.PRIMARY)
        self.assertEqual(before, after)
        self.assertAlmostEqual(before, -.9 * (ratings.rate('s') - ratings.replacement) * 36)

    def test_missing_boxes_abstain(self):
        rows, boxes = self.history(range(10))
        ratings = pr.Ratings(rows, boxes, 5000)
        with self.assertRaisesRegex(Abstain, 'PLAYER_TARGET_BOX_MISSING'):
            pr.team_delta(self.cut(rows), boxes, ratings, 'home', pr.ORACLE)
        del boxes['h3']
        with self.assertRaisesRegex(Abstain, 'PLAYER_WINDOW_BOX_MISSING'):
            pr.team_delta(self.cut(rows), boxes, pr.Ratings(rows, boxes, 5000), 'home', pr.PRIMARY)


class FitTests(TestCase):
    def test_ridge_is_shrunk_toward_zero_with_pseudo_games(self):
        xs = [float(i % 7 - 3) for i in range(60)]
        residuals = [.8 * x for x in xs]
        sxx = sum(x * x for x in xs)
        self.assertAlmostEqual(pr.ridge(xs, residuals), .8 * sxx / (sxx + 100 * sxx / 60))
        self.assertEqual(pr.ridge([0.0] * 40, [5.0] * 40), 0.0)
        with self.assertRaisesRegex(Abstain, 'PLAYER_FIT_INSUFFICIENT_GAMES'):
            pr.ridge(xs[:29], residuals[:29])


class MappingAndGateTests(TestCase):
    def test_total_and_margin_coefficients_move_the_sum_and_the_difference(self):
        import numpy as np
        g = object.__new__(pr._Game)
        g.base, g.stds, g.weights = [110.0, 105.0], [12.0, 12.0], np.full((4, 2), 25.0)
        g.deltas = {pr.PRIMARY: (3.0, -1.0)}                         # x_total = 2, x_margin = 4
        means = g.forecast(pr.PRIMARY, (0.5, 0.25)).scores
        np.testing.assert_allclose([means[0] + means[1], means[0] - means[1]], [215 + 1.0, 5 + 1.0], atol=1e-6)

    def test_gates(self):
        def paired(n, days, upper, margin, total):
            return dict(n=n, day_clusters=days, metrics=dict(
                margin_mae=dict(baseline=10.0, candidate=margin, interval=[-1.0, upper]),
                total_mae=dict(baseline=15.0, candidate=total)))
        brier = lambda b: dict(winner=dict(brier=b))
        good = pr._gates(paired(60, 25, -0.1, 9.7, 15.0), brier(.24), brier(.23), 70)
        self.assertTrue(all(good.values()))
        for change, gate in [((60, 25, 0.1, 9.7, 15.0), 'margin_interval_upper_below_zero'),
                             ((60, 25, -0.1, 9.9, 15.0), 'margin_mae_improvement_at_least_2_percent'),
                             ((60, 25, -0.1, 9.7, 15.1), 'total_mae_not_worse'),
                             ((49, 25, -0.1, 9.7, 15.0), 'paired_games_at_least_50'),
                             ((60, 19, -0.1, 9.7, 15.0), 'day_clusters_at_least_20')]:
            with self.subTest(gate=gate):
                self.assertFalse(pr._gates(paired(*change), brier(.24), brier(.23), 70)[gate])
        self.assertFalse(pr._gates(paired(60, 25, -0.1, 9.7, 15.0), brier(.24), brier(.25), 70)['winner_brier_not_worse'])
        self.assertFalse(pr._gates(paired(60, 25, -0.1, 9.7, 15.0), brier(.24), brier(.23), 80)['coverage_at_least_80_percent'])


def synthetic_archive(cohort, star_plays=None):
    """Eight players per team plus two deep-bench players; each team's star misses every fourth game
    (or, with star_plays, whenever star_plays(team points) is false)."""
    games = []
    for versions in cohort:
        row = versions[0]
        players = []
        for side, team in (('home', row['home_team_id']), ('away', row['away_team_id'])):
            total = sum(row['periods'][side])
            star = ((row['fixture_start_utc'] // 86400 + int(team)) % 4 != 0 if star_plays is None
                    else star_plays(total))
            points = [25] if star else []
            points += [2, 2]
            rest = total - sum(points)
            regulars = 6
            points += [rest // regulars + (1 if i < rest % regulars else 0) for i in range(regulars)]
            ids = (['0'] if star else []) + ['8', '9'] + [str(i + 1) for i in range(regulars)]
            minutes = ([34] if star else []) + [5, 5] + [30] * regulars
            players += [line(team + '0' + pid, team, m, p) for pid, m, p in zip(ids, minutes, points)]
        games.append(dict(fixture_id=row['fixture_id'], document_sha256='0' * 64, observed_at_utc=NOW, players=players))
    return dict(format=pr.ARCHIVE_FORMAT, games=games, failures=[], requested=len(games), raw_documents_kept=False)


class WalkForwardTests(TestCase):
    @classmethod
    def setUpClass(cls):
        timer = patch('time.time', return_value=NOW)
        timer.start()
        cls._tmp = TemporaryDirectory()
        d = Path(cls._tmp.name).resolve()
        paths = faz30.collect(d, days=60)
        cls.manifest = d / 'manifest.json'
        cls.manifest.write_text(json.dumps(bm.build(paths)))
        cls.cohort, cls.provenance = load_manifest(cls.manifest)
        cls.archive = synthetic_archive(cls.cohort)
        cls.archive_path = d / 'players.json'
        cls.archive_path.write_text(json.dumps(cls.archive))
        cls.report = pr.evaluate(cls.cohort, pr.load_archive(cls.archive), cls.provenance)
        cls.empty = pr.evaluate(cls.cohort, {}, cls.provenance)
        # A lineup that truly matters: the star plays exactly when his team scores 110 or more.
        cls.signal = pr.evaluate(cls.cohort, pr.load_archive(synthetic_archive(cls.cohort, lambda points: points >= 110)),
                                 cls.provenance)
        timer.stop()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_labels_and_blockers(self):
        r = self.report
        self.assertEqual((r['label'], r['model_input'], r['production_changed']), (pr.LABEL, False, False))
        self.assertEqual(r['acceptance']['status'], 'PLAYER_RESEARCH_ONLY')
        for blocker in pr.ALWAYS_BLOCKED:
            self.assertIn(blocker, r['acceptance']['blockers'])
        self.assertFalse(r['acceptance']['live_switch_permitted'])

    def test_every_model_is_scored_on_the_same_test_games(self):
        c = self.report['cohorts']['NBA 2026/2027']
        ids = {n: {r['fixture_id'] for r in rows} for n, rows in c['model_rows'].items()}
        self.assertGreater(len(ids[pr.BASE]), 20)
        self.assertEqual(ids[pr.BASE], ids[pr.REFERENCE])
        for variant in pr.VARIANTS:
            self.assertEqual(ids[variant], ids[pr.BASE])
            self.assertEqual(c['comparisons'][variant]['common_games'], len(ids[pr.BASE]))

    def test_base_reproduces_production(self):
        c = self.report['cohorts']['NBA 2026/2027']
        ref = {r['fixture_id']: r['prediction'] for r in c['model_rows'][pr.REFERENCE]}
        for r in c['model_rows'][pr.BASE]:
            self.assertAlmostEqual(r['prediction']['home'] + r['prediction']['away'],
                                   ref[r['fixture_id']]['home'] + ref[r['fixture_id']]['away'], delta=1.0)

    def test_coefficients_are_fitted_only_on_earlier_games(self):
        c = self.report['cohorts']['NBA 2026/2027']
        self.assertTrue(c['folds'])
        for fold in c['folds']:
            for variant in pr.VARIANTS:
                self.assertIn('total', fold['coefficients'][variant])
                self.assertGreaterEqual(fold['coefficients'][variant]['games'], pr.MIN_FIT_GAMES)

    def test_lineup_changes_are_seen_and_gates_are_reported(self):
        c = self.report['cohorts']['NBA 2026/2027']
        for variant in pr.VARIANTS:
            self.assertGreater(c['players_with_changed_share'][variant]['games_with_any_change'], 0)
            gates = c['comparisons'][variant]['gates']
            self.assertEqual(set(gates) - {'all_met'}, {
                'paired_games_at_least_50', 'day_clusters_at_least_20', 'coverage_at_least_80_percent',
                'margin_interval_upper_below_zero', 'margin_mae_improvement_at_least_2_percent',
                'total_mae_not_worse', 'winner_brier_not_worse'})

    def test_a_real_lineup_effect_is_found_by_the_oracle_and_not_invented_for_the_last_game(self):
        c = self.signal['cohorts']['NBA 2026/2027']
        for fold in c['folds']:
            self.assertGreater(fold['coefficients'][pr.ORACLE]['total'], 0)
        oracle = c['comparisons'][pr.ORACLE]['metrics']
        self.assertLess(oracle[pr.ORACLE]['team_scores']['mae'], oracle[pr.BASE]['team_scores']['mae'])
        last = c['comparisons'][pr.PRIMARY]['metrics']
        self.assertGreater(oracle[pr.BASE]['team_scores']['mae'] - oracle[pr.ORACLE]['team_scores']['mae'],
                           last[pr.BASE]['team_scores']['mae'] - last[pr.PRIMARY]['team_scores']['mae'])

    def test_without_player_boxes_no_variant_is_scored_and_the_reason_is_counted(self):
        c = self.empty['cohorts']['NBA 2026/2027']
        self.assertGreater(len(c['model_rows'][pr.BASE]), 0)
        for variant in pr.VARIANTS:
            self.assertEqual(c['model_rows'][variant], [])
        self.assertTrue(any('PLAYER_REPLACEMENT_LEVEL_UNAVAILABLE' in k for k in c['abstentions']))
        self.assertEqual(self.empty['acceptance']['gates_met_under_assumption'], [])

    def test_runner_publishes_both_files_once_with_labels_and_no_identifiers(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            out = Path(tmp) / 'report'
            self.assertEqual(rr.main(['x', str(self.manifest), str(self.archive_path), str(out)]), 0)
            self.assertEqual(sorted(p.name for p in out.iterdir()), [rr.REPORT_NAME, rr.SUMMARY_NAME])
            text = (out / rr.SUMMARY_NAME).read_text()
            self.assertIn(pr.LABEL, text)
            self.assertIn('model_input=False', text)
            self.assertIn('PLY_ORACLE', text)
            for row in self.cohort:
                self.assertNotIn(row[0]['fixture_id'], text)
            self.assertEqual(rr.main(['x', str(self.manifest), str(self.archive_path), str(out)]), 1)   # never overwritten

    def test_runner_refuses_a_changed_archive(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW), \
                patch.object(rr, 'sha256', side_effect=['a' * 64] + ['b' * 64] * 100):
            self.assertEqual(rr.main(['x', str(self.manifest), str(self.archive_path), str(Path(tmp) / 'r')]), 1)
            self.assertFalse((Path(tmp) / 'r').exists())


class CollectorScriptTests(TestCase):
    def test_nothing_is_fetched_without_live(self):
        called = []
        self.assertEqual(cp.main(['x', 'm.json', 'out'], fetcher=lambda *a: called.append(a)), 2)
        self.assertEqual(called, [])


class IsolationTests(TestCase):
    def test_no_production_module_imports_the_research(self):
        for name in ('main.py', 'verified_analysis.py', 'verified_history.py', 'telegram_delivery.py',
                     'hybrid_engine/universal_premium_ui.py', 'hybrid_engine/current_roster.py',
                     'hybrid_engine/roster_participation.py', 'player_inputs.py', 'player_minutes.py'):
            path = ROOT / name
            if path.exists():
                self.assertNotIn('player_research', path.read_text(), name)

    def test_workflow_is_manual_guarded_and_uploads_only_the_report(self):
        text = (ROOT / '.github/workflows/player-research-walkforward.yml').read_text()
        self.assertIn('workflow_dispatch:', text)
        self.assertNotIn('schedule:', text)
        self.assertNotIn('push:', text.split('jobs:')[0])
        self.assertIn('test "$CONFIRM_RUN" = "RUN"', text)
        self.assertNotIn('secrets.', text)
        self.assertNotIn('flyctl', text)
        self.assertIn('path: ${{ runner.temp }}/player-report/', text)
        self.assertIn('rm -rf "$RUNNER_TEMP/faz3-data" "$RUNNER_TEMP/faz3-manifest.json" "$RUNNER_TEMP/player-data"', text)
