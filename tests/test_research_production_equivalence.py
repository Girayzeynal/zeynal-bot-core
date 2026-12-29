"""Faz 3.0 step 1: is the research V1 reference the production model? (synthetic data, no network).

Finding pinned here: identical when the rest adjustment is zero; production adds a bounded rest
score delta that the research reference never applies. Player adjustment is zero without inputs.
"""
from copy import deepcopy
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from historical_research import historical_rows
from hybrid_engine.data import feature_cut, reference
from hybrid_engine.evaluation import V1Law
from hybrid_engine.period_decision_layer import injury_rotation_adjustment, single_simulation_view
from season_archive_inventory import archive_catalog
from tests.test_season_archive_audit import NOW, nba
from verified_analysis import _rest_adjustment, project_scores

# Day offsets with back-to-backs and longer rests; scores differ so rest effects are estimable.
DAYS = [0, 1, 3, 4, 7, 8, 10, 11, 14, 16, 17, 18]
HOME_Q = [[25, 30, 30, 30], [20, 25, 24, 26], [28, 31, 29, 30], [22, 24, 25, 23], [30, 28, 31, 29], [21, 23, 22, 24],
          [27, 29, 30, 28], [24, 22, 23, 25], [26, 30, 29, 31], [29, 27, 28, 30], [23, 21, 24, 22], [28, 29, 27, 30]]
AWAY_Q = [[25, 28, 28, 28], [27, 26, 25, 28], [24, 25, 26, 23], [26, 27, 28, 25], [22, 24, 23, 25], [28, 27, 26, 29],
          [25, 23, 24, 26], [27, 28, 29, 26], [23, 22, 24, 25], [24, 26, 25, 23], [29, 28, 27, 30], [22, 23, 24, 21]]


def cohort():
    bundles = []
    for i, day in enumerate(DAYS):
        event = nba(str(401100000 + i))
        event['competitions'][0]['id'] = event['id']
        start = int(datetime(2026, 10, 1, 23, tzinfo=timezone.utc).timestamp()) + day * 86400
        event['date'] = datetime.fromtimestamp(start, timezone.utc).isoformat()
        for t in event['competitions'][0]['competitors']:
            q = HOME_Q[i] if t['homeAway'] == 'home' else AWAY_Q[i]
            t['linescores'] = [{'value': v} for v in q]
            t['score'] = str(sum(q))
        at = start + 3 * 3600
        b = archive_catalog({'events': [event]}, provider='ESPN', observed_at_utc=at, ingested_at_utc=at)
        bundles.append((b, b['sha256']))
    return bundles


class EquivalenceTests(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        c = historical_rows(cohort())
        self.cut = feature_cut(c, c[-1][0])
        self.history = [dict(canonical_id=r['fixture_id'], start_ts_utc=r['fixture_start_utc'],
                             home_team_id=r['home_team_id'], away_team_id=r['away_team_id'], periods=r['periods'],
                             provider_fixture_ids=r['provider_fixture_ids']) for r in self.cut.history]
        self.ids = self.cut.target['home_team_id'], self.cut.target['away_team_id']
        self.start = self.cut.target['fixture_start_utc']

    def test_without_rest_adjustment_the_research_reference_is_the_production_projection(self):
        current, _ = project_scores(deepcopy(self.history), *self.ids)
        reused = reference(self.cut)
        for field in ('home', 'away', 'total', 'margin', 'quarters', 'halves'):
            self.assertEqual(current[field], reused[field], field)
        # Faz 3.2: production's distribution outputs are read from its one coupled simulation.
        cov = current['multilayer']['covariance_simulation']
        self.assertEqual(current['simulation'], single_simulation_view(cov))
        self.assertEqual(current['winner'], cov['winner'])

    def test_production_adds_a_rest_delta_that_the_research_reference_never_applies(self):
        rest = {s: _rest_adjustment(self.history, tid, self.start) for s, tid in zip(('home', 'away'), self.ids)}
        self.assertTrue(any(rest[s]['score_delta'] != 0 for s in rest))     # this fixture exercises the gap
        live, _ = project_scores(deepcopy(self.history), *self.ids, fixture_start_utc=self.start)
        reused = reference(self.cut)
        for s in ('home', 'away'):
            self.assertAlmostEqual(live[s] - reused[s], rest[s]['score_delta'], places=12)
            for q in range(4):
                self.assertAlmostEqual(live['quarters'][s][q] - reused['quarters'][s][q], rest[s]['score_delta'] / 4, places=12)
        law = V1Law(self.cut, reused['total']).result
        # Here the deltas are opposite (-2 home, +2 away): the total is unchanged, the margin and the
        # win probability move. The research reference cannot see this.
        self.assertAlmostEqual(live['total'], reused['total'], places=12)
        self.assertAlmostEqual(live['margin'] - reused['margin'], rest['home']['score_delta'] - rest['away']['score_delta'], places=12)
        self.assertNotEqual(live['simulation']['home_regulation_win_probability'], law.home_regulation_win_probability)
        self.assertEqual(live['multilayer']['rest_adjustment'], rest)

    def test_rest_delta_is_bounded(self):
        for s, tid in zip(('home', 'away'), self.ids):
            d = _rest_adjustment(self.history, tid, self.start)
            self.assertLessEqual(abs(d['score_delta']), 2.0)

    def test_player_adjustment_is_zero_without_player_inputs(self):
        q = [25.0, 26.0, 27.0, 28.0]
        out = injury_rotation_adjustment(q, [])
        self.assertEqual(out['adjusted_quarters'], q)
        live, _ = project_scores(deepcopy(self.history), *self.ids, player_inputs=None)
        reused = reference(self.cut)
        self.assertEqual((live['home'], live['away']), (reused['home'], reused['away']))
