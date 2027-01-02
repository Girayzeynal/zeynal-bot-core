"""İddaa handicap side: proven from the bulletin's own winner price, EuroLeague/EuroCup only, else unverified."""
import copy
from statistics import NormalDist
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.handicap_orientation as ho
import hybrid_engine.market_scorecard as ms
from core.team_identity import digest
from hybrid_engine.period_decision_layer import market_consensus


def decimals(p):
    return dict(home=round(1 / (p * 1.07), 2), away=round(1 / ((1 - p) * 1.07), 2))


def prices(expected_margin, home_line=0.):
    """What a bookmaker would print: the home team covers when margin + home_line > 0."""
    return decimals(1 - NormalDist(expected_margin, 12).cdf(-home_line))


def q(market, line, price, *, league='EUROCUP', source='IDDAA', evidence='e' * 64, period='FULL', verified=None):
    p = dict(league=league, market=market, period=period, line=line, prices=price, source_provider=source,
             source_evidence_sha256=evidence, bookmaker='x', handicap_orientation_verified=market != 'HOME_HANDICAP' if verified is None else verified)
    return dict(payload=p, sha256=digest(p))


def bulletin(expected_margin, *printed, flip=False, **kw):
    """printed: signed numbers as shown; flip=True prints the away team's number instead of the home team's."""
    return ([q('TOTAL', 165.5, dict(over=1.8, under=1.8), **kw), q('WINNER', 0., prices(expected_margin), **kw)]
            + [q('HOME_HANDICAP', n, prices(expected_margin, -n if flip else n), **kw) for n in printed])


def marked(quotes):
    return [r['payload']['line'] for r in quotes if r['payload']['market'] == 'HOME_HANDICAP'
            and r['payload']['handicap_orientation_verified'] is True]


class ProofTests(TestCase):
    def test_home_favourite_and_home_underdog_are_both_proven(self):
        for expected, line in ((7, -6.5), (-7, 6.5), (2, -2.5), (-15, 14.5)):
            with self.subTest(expected=expected):
                self.assertEqual(marked(ho.verified_handicaps(bulletin(expected, line))), [line])

    def test_a_number_printed_for_the_away_team_is_never_used_or_flipped(self):
        for expected, printed in ((7, 6.5), (-7, -6.5)):
            quotes = bulletin(expected, printed, flip=True)
            self.assertEqual(ho.proven_side(quotes)[0], 'AWAY')
            self.assertEqual(ho.verified_handicaps(quotes), quotes)

    def test_close_games_missing_or_broken_prices_prove_nothing(self):
        broken = bulletin(7, -6.5); broken[1]['payload']['prices'] = dict(home=1.0, away=None)
        cases = dict(close=bulletin(.5, -.5), zero=bulletin(7, 0.), no_winner=[r for r in bulletin(7, -6.5) if r['payload']['market'] != 'WINNER'],
                     two_winners=bulletin(7, -6.5) + [q('WINNER', 0., prices(7))], broken=broken, no_handicap=bulletin(7), empty=[])
        for name, quotes in cases.items():
            with self.subTest(name):
                self.assertEqual(ho.proven_side(quotes), (None, None))
                self.assertEqual(ho.verified_handicaps(quotes), quotes)

    def test_minimum_distance(self):
        win = decimals(.6)
        self.assertIsNone(ho.offer_side(-1.5, decimals(.57), win))
        self.assertEqual(ho.offer_side(-1.5, decimals(.53), win), 'HOME')

    def test_one_contradicting_offer_leaves_the_bulletin_unverified(self):
        quotes = bulletin(7, -6.5) + bulletin(7, 9.5, flip=True)[2:]
        self.assertEqual(ho.proven_side(quotes), (None, None))

    def test_other_bulletins_and_periods_are_not_evidence(self):
        self.assertEqual(ho.proven_side(bulletin(7)[:2] + [q('HOME_HANDICAP', -6.5, prices(7, -6.5), evidence='f' * 64)]), (None, None))
        self.assertEqual(ho.proven_side(bulletin(7) + [q('HOME_HANDICAP', -3.5, prices(7, -6.5), period='1H')]), (None, None))

    def test_of_several_offers_only_the_most_even_one_sets_the_line(self):
        quotes = ho.verified_handicaps(bulletin(7, -3.5, -6.5, -12.5, -15.5))
        self.assertEqual(marked(quotes), [-6.5])
        self.assertEqual(market_consensus(quotes)['market_implied_home_margin'], 6.5)

    def test_only_the_flag_and_basis_change_the_hash_follows_and_the_input_is_untouched(self):
        quotes = bulletin(7, -6.5); before = copy.deepcopy(quotes)
        out = ho.verified_handicaps(quotes)
        self.assertEqual(quotes, before)
        self.assertEqual(out[:2], quotes[:2])
        self.assertEqual(out[2]['payload'], dict(before[2]['payload'], handicap_orientation_verified=True, handicap_orientation_basis=ho.BASIS))
        self.assertEqual(out[2]['sha256'], digest(out[2]['payload']))

    def test_nba_quotes_are_never_marked(self):
        quotes = bulletin(7, -6.5, league='NBA')
        self.assertIs(ho.verified_handicaps(quotes), quotes)

    def test_single_source_stays_single_source(self):
        found = market_consensus(ho.verified_handicaps(bulletin(7, -6.5)))
        self.assertEqual((found['market_status'], found['joint_provider_count']), ('TEK KAYNAK', 1))


class AgreementTests(TestCase):
    def check(self, known, **kw):
        return ho.side_agreement(bulletin(7, *kw.pop('printed', (-6.5,)), league='NBA', **kw)
                                 + [q('HOME_HANDICAP', known, {}, league='NBA', source='ESPN', verified=True)])

    def test_the_proof_is_checked_against_a_known_home_line(self):
        self.assertIs(self.check(-7.5), True)
        self.assertIs(self.check(7.5), False)
        self.assertIs(self.check(-7.5, printed=(6.5,), flip=True), True)          # away number, side found correctly
        self.assertIsNone(self.check(0.))
        self.assertIsNone(ho.side_agreement(bulletin(7, -6.5, league='NBA')))
        self.assertIsNone(ho.side_agreement(bulletin(.5, -.5) + [q('HOME_HANDICAP', -1.5, {}, source='ESPN', verified=True)]))


class PathTests(TestCase):
    def test_the_quote_parser_marks_a_european_bulletin(self):
        from hybrid_engine import production_markets as pm
        offer = lambda i, market, line, price: dict(native_market_id=i, market=market, period='FULL', line=line, prices=price, include_overtime=True)
        target = dict(league='EUROCUP', season='2026/2027', fixture_id='f', home_team_id='1', away_team_id='2', fixture_start_utc=10_000)
        record = dict(platform='İddaa', league='EUROCUP', fixture_id='f', observed_at_utc=100, events=[dict(start=10_000, home='A', away='B',
                      normalized_markets=[offer(1, 'WINNER', None, prices(7)), offer(2, 'HANDICAP', -6.5, prices(7, -6.5))])])
        with patch('hybrid_engine.iddaa_bulletin.matching', return_value=True):
            rows = pm.iddaa_quotes(record, None, target, 101)
        self.assertEqual(marked(rows), [-6.5])
        self.assertTrue(all(r['sha256'] == digest(r['payload']) for r in rows))

    def note(self, quotes):
        owner = SimpleNamespace(_notes={})
        ms.ScorecardReader._note(owner, ('EUROCUP', 'f', 'a' * 64), dict(market_snapshot=quotes))
        return owner._notes[('EUROCUP', 'f', 'a' * 64)]

    def test_old_seals_gain_the_line_in_the_scorecard_without_being_changed(self):
        quotes = bulletin(7, -6.5); before = copy.deepcopy(quotes)
        self.assertEqual(self.note(quotes), dict(total=165.5, margin=6.5, side_unproven=False, side_agreement=None))
        self.assertEqual(quotes, before)
        self.assertEqual(self.note(bulletin(.5, -.5)), dict(total=165.5, margin=None, side_unproven=True, side_agreement=None))
        self.assertEqual(self.note(None), dict(total=None, margin=None, side_unproven=False, side_agreement=None))
