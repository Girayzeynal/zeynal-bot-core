"""NBA İddaa city labels: 'Oklahoma' (observed live 25.12.2026) binds only within the existing rules.

Live evidence: the bulletin listed "Minnesota – Oklahoma" at the fixture's exact start, but the
fixture stayed unmatched (IDDAA_TEAMS_NOT_FOUND) because only 'Oklahoma City' was in NBA_CITIES.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hybrid_engine import iddaa_bulletin as ib
from hybrid_engine.iddaa_bulletin import NBA_CITIES, matching
from tests.test_market_failure_reasons import CODE, NOW, START, FakeBulletin


def nba_ctx(home='Minnesota Timberwolves', away='Oklahoma City Thunder', league='NBA'):
    return dict(league=league, fixture_id='SYNTHETIC-OKC', fixture_start_utc=START,
                home=dict(official_name=home), away=dict(official_name=away))


def event(i=7, home='Minnesota', away='Oklahoma', d=START):
    return dict(i=i, ci=CODE, sid=2, s=0, d=d, hn=home, an=away, m=[])


class OklahomaLabelTests(TestCase):
    def review(self, events, ctx=None, **kw):
        with TemporaryDirectory() as tmp:
            bulletin = FakeBulletin(Path(tmp), events)
            out = bulletin.review('NBA', ctx or nba_ctx(), **kw)
            return bulletin, out

    def test_table_adds_exactly_one_label(self):
        self.assertEqual(NBA_CITIES['Oklahoma'], 'Oklahoma City Thunder')
        self.assertEqual(NBA_CITIES['Oklahoma City'], 'Oklahoma City Thunder')
        self.assertEqual(len(NBA_CITIES), 31)
        self.assertEqual(len(set(NBA_CITIES.values())), 30)          # 30 franchises, OKC has two labels

    def test_the_observed_live_fixture_now_matches(self):
        self.assertTrue(matching(event(), nba_ctx()))
        bulletin, out = self.review([event()], return_observation=True)
        # Past the team match: an event without a supported market is reported as such, not as a name miss.
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_FIXTURE_HAS_NO_SUPPORTED_MARKET')

    def test_without_the_label_it_was_a_name_miss(self):
        table = {k: v for k, v in NBA_CITIES.items() if k != 'Oklahoma'}
        with patch.object(ib, 'NBA_CITIES', table):
            self.assertFalse(matching(event(), nba_ctx()))
            bulletin, _ = self.review([event()])
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_TEAMS_NOT_FOUND')

    def test_label_is_used_only_for_nba(self):
        for league in ('EUROLEAGUE', 'EUROCUP'):
            with self.subTest(league=league):
                self.assertFalse(matching(event(), nba_ctx(league=league)))

    def test_both_teams_must_match_on_their_own_side(self):
        self.assertFalse(matching(event(), nba_ctx(away='Denver Nuggets')))             # other opponent
        self.assertFalse(matching(event(home='Denver'), nba_ctx()))                       # other home team
        self.assertFalse(matching(event(home='Oklahoma', away='Minnesota'), nba_ctx()))   # sides reversed
        self.assertTrue(matching(event(home='Oklahoma', away='Minnesota'),
                                 nba_ctx(home='Oklahoma City Thunder', away='Minnesota Timberwolves')))

    def test_exact_start_rule_is_unchanged(self):
        self.assertFalse(matching(event(d=START + 1), nba_ctx()))
        bulletin, out = self.review([event(d=START + 900)])
        self.assertIsInstance(out, str)
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_TEAMS_FOUND_START_DIFFERS')
        self.assertEqual(bulletin.last_failure['start_delta_seconds'], [900])

    def test_two_matching_events_are_refused_as_ambiguous(self):
        bulletin, _ = self.review([event(7), event(8, away='Oklahoma City')])
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_FIXTURE_MATCH_AMBIGUOUS')

    def test_no_prefix_abbreviation_or_fuzzy_variants(self):
        for label in ('Oklahoma C', 'Oklahom', 'OKC', 'Oklahoma Thunder', 'Okla', 'Tulsa', 'Oklahoma State'):
            with self.subTest(label=label):
                self.assertFalse(matching(event(away=label), nba_ctx()))

    def test_quote_parser_uses_the_same_rule(self):
        def record(away):
            return dict(platform='İddaa', league='NBA', fixture_id='SYNTHETIC-OKC', observed_at_utc=NOW,
                        events=[dict(id=7, home='Minnesota', away=away, start=START, quotes=[],
                                     normalized_markets=[dict(native_market_id=1, period='FULL', market='WINNER',
                                         line=None, prices=dict(home=1.8, away=2.0), include_overtime=True)])])
        with TemporaryDirectory() as tmp:
            bulletin = FakeBulletin(Path(tmp))
            with patch('time.time', return_value=NOW):
                self.assertIsNone(bulletin._quote_check(record('Oklahoma'), nba_ctx()))
                self.assertIsNone(bulletin._quote_check(record('Tulsa'), nba_ctx()))     # binding left to caller
            from hybrid_engine.production_markets import iddaa_quotes
            target = nba_ctx()
            with self.assertRaises(ValueError) as caught:
                iddaa_quotes(record('Tulsa'), nba_ctx(), target, NOW)
            self.assertEqual(str(caught.exception), 'IDDAA_FIXTURE_OR_CLOCK')
