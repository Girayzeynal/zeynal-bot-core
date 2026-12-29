"""Explicit İddaa labels resolve only through the verified official EuroCup catalog."""
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import IdentityRefusal
from hybrid_engine import europe_market_identity as emi
from hybrid_engine import iddaa_bulletin as ib
from hybrid_engine.europe_market_identity import with_official_catalog
from hybrid_engine.iddaa_bulletin import IDDAA_OFFICIAL_NAMES, matching
from tests.test_europe_market_identity import ClubSource, target
from tests.test_season_archive_audit import NOW

START = NOW + 7200
TOFAS = ('BUR', 'Tofas Bursa')
NAPOLI = ('NAP', 'Napoli Basketball')
SIAULIAI = ('SIA', 'Siauliai Basketball')
TTK = ('TTK', 'Turk Telekom Ankara')


class ExplicitIddaaNameTests(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)

    def ctx(self, home, away, source=None, league='EUROCUP'):
        ctx = with_official_catalog(target(home, away, start=START, league=league),
                                    fetcher=source or ClubSource(), clock=lambda: NOW)
        return ctx

    def event(self, home, away, d=START):
        return dict(d=d, hn=home, an=away)

    def test_table_holds_exactly_the_two_observed_labels(self):
        self.assertEqual(IDDAA_OFFICIAL_NAMES, {
            ('EUROCUP', 'Napoli Basket'): 'Napoli Basketball',
            ('EUROCUP', 'BC Siauliai'): 'Siauliai Basketball',
            ('EUROCUP', 'Rigas Zelli'): 'Riga Zelli',
            ('EUROCUP', 'Hapoel Jerusalem'): 'Hapoel Midtown Jerusalem',
            ('EUROCUP', 'Olimp Ljubljana'): 'Cedevita Olimpija Ljubljana',
            ('EUROCUP', 'Reyer Venezia'): 'Umana Reyer Venice',
            ('EUROCUP', 'Aquila Basket Trento'): 'Dolomiti Energia Trento',
            ('EUROCUP', 'Derthona Basket'): 'Baglietto Derthona Tortona',
            ('EUROCUP', 'Balkan Bot'): 'Balkan Botevgrad',
            ('EUROCUP', 'San Pablo Burgos'): 'Recoletas Salud San Pablo Burgos',
            ('EUROCUP', 'KK Bosna Royal Sarajevo'): 'BOSNA BH Telecom Sarajevo',
            ('EUROCUP', 'Neptunas K'): 'Neptunas Klaipeda',
            ('EUROCUP', 'BC Roma Spqr'): 'Roma Basketball',
            ('EUROLEAGUE', 'BC Dubai'): 'Dubai Basketball',
            ('EUROLEAGUE', 'Kızıl Yıldız'): 'Crvena Zvezda Meridianbet Belgrade',
            ('EUROLEAGUE', 'Asvel Villeurbanne'): 'LDLC ASVEL Villeurbanne',
            ('EUROLEAGUE', 'Bayern Münih'): 'FC Bayern Munich'})

    def test_observed_bulletin_fixtures_now_match_with_the_verified_catalog(self):
        ctx = self.ctx(TOFAS, NAPOLI)
        self.assertEqual(ctx['current_team_identity']['status'], 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
        self.assertTrue(matching(self.event('Tofaş', 'Napoli Basket'), ctx))
        self.assertTrue(matching(self.event('BC Siauliai', 'Türk Telekom'), self.ctx(SIAULIAI, TTK)))

    def test_labels_observed_on_29_december_match_their_official_clubs(self):
        pairs = [(('BUD', 'Buducnost VOLI Podgorica'), ('TRN', 'Dolomiti Energia Trento'), 'Buducnost', 'Aquila Basket Trento'),
                 (('RTK', 'Rostock Seawolves'), ('TRT', 'Baglietto Derthona Tortona'), 'Rostock Seawolves', 'Derthona Basket'),
                 (('MAN', 'Kids&Us Manresa'), ('BLK', 'Balkan Botevgrad'), 'Manresa', 'Balkan Bot'),
                 (('RIG', 'Riga Zelli'), ('BGS', 'Recoletas Salud San Pablo Burgos'), 'Rigas Zelli', 'San Pablo Burgos'),
                 (('BOS', 'BOSNA BH Telecom Sarajevo'), NAPOLI, 'KK Bosna Royal Sarajevo', 'Napoli Basket'),
                 (NAPOLI, ('KLA', 'Neptunas Klaipeda'), 'Napoli Basket', 'Neptunas K'),
                 (('BOS', 'BOSNA BH Telecom Sarajevo'), ('BCR', 'Roma Basketball'), 'KK Bosna Royal Sarajevo', 'BC Roma Spqr')]
        for home, away, hn, an in pairs:
            with self.subTest(home=hn, away=an):
                ctx = self.ctx(home, away)
                self.assertTrue(matching(self.event(hn, an), ctx))
                self.assertFalse(matching(self.event(an, hn), ctx))                   # sides are not swapped
                with patch.object(ib, '_IDDAA_OFFICIAL_KEYS', {}):
                    self.assertFalse(matching(self.event(hn, an), ctx))               # only the table resolves it

    def test_euroleague_labels_observed_on_29_december_match_their_official_clubs(self):
        pairs = [(('ASV', 'LDLC ASVEL Villeurbanne'), ('OLY', 'Olympiacos Piraeus'), 'Asvel Villeurbanne', 'Olympiacos'),
                 (('MUN', 'FC Bayern Munich'), ('BES', 'Besiktas Istanbul'), 'Bayern Münih', 'Beşiktaş')]
        for home, away, hn, an in pairs:
            with self.subTest(home=hn):
                ctx = self.ctx(home, away, league='EUROLEAGUE')
                self.assertTrue(matching(self.event(hn, an), ctx))
                self.assertFalse(matching(self.event(an, hn), ctx))
                with patch.object(ib, '_IDDAA_OFFICIAL_KEYS', {}):
                    self.assertFalse(matching(self.event(hn, an), ctx))
                eurocup = self.ctx(home, away)                                    # league-scoped
                self.assertFalse(matching(self.event(hn, an), eurocup))

    def test_the_roma_label_never_stands_in_for_the_other_roma_club(self):
        ctx = self.ctx(('BOS', 'BOSNA BH Telecom Sarajevo'), ('MRO', 'Maxima Roma'))
        self.assertFalse(matching(self.event('KK Bosna Royal Sarajevo', 'BC Roma Spqr'), ctx))

    def test_before_the_table_these_labels_did_not_resolve(self):
        ctx = self.ctx(TOFAS, NAPOLI)
        with patch.object(ib, '_IDDAA_OFFICIAL_KEYS', {}):
            self.assertFalse(matching(self.event('Tofaş', 'Napoli Basket'), ctx))
            self.assertFalse(matching(self.event('BC Siauliai', 'Türk Telekom'), self.ctx(SIAULIAI, TTK)))

    def test_exact_start_rule_is_unchanged(self):
        ctx = self.ctx(SIAULIAI, TTK)
        for delta in (-1800, -60, 60, 1800):
            with self.subTest(delta=delta):
                self.assertFalse(matching(self.event('BC Siauliai', 'Türk Telekom', START + delta), ctx))

    def test_without_a_verified_catalog_the_table_is_not_used(self):
        ctx = self.ctx(TOFAS, NAPOLI, source=ClubSource(fail=True))
        self.assertEqual(ctx['current_team_identity']['status'], 'CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')
        self.assertFalse(matching(self.event('Tofaş', 'Napoli Basket'), ctx))
        self.assertFalse(matching(self.event('Tofaş', 'Napoli Basket'), target(TOFAS, NAPOLI, start=START, league='EUROCUP')))

    def test_mapped_club_must_be_on_the_correct_side_of_this_fixture(self):
        self.assertFalse(matching(self.event('Napoli Basket', 'Tofaş'), self.ctx(TOFAS, NAPOLI)))   # reversed
        self.assertFalse(matching(self.event('BC Siauliai', 'Türk Telekom'), self.ctx(TOFAS, TTK)))  # other club

    def test_table_is_league_scoped(self):
        ctx = dict(self.ctx(TOFAS, NAPOLI), league='EUROLEAGUE')
        self.assertIsNone(ib._IDDAA_OFFICIAL_KEYS.get(('EUROLEAGUE', 'napolibasket')))
        self.assertFalse(matching(self.event('Tofaş', 'Napoli Basket'), ctx))
        self.assertIsNone(ib._IDDAA_OFFICIAL_KEYS.get(('EUROCUP', 'bcdubai')))

    def test_ambiguous_or_refused_catalog_resolution_rejects_the_match(self):
        ctx = self.ctx(TOFAS, NAPOLI)
        from hybrid_engine import europe_provider_identity as epi
        original = epi.side_for

        def refuse_mapped(name, snapshot):
            if name == 'Napoli Basketball':
                raise IdentityRefusal('AMBIGUOUS_TEAM_ALIAS')
            return original(name, snapshot)
        with patch.object(epi, 'side_for', side_effect=refuse_mapped):
            self.assertFalse(matching(self.event('Tofaş', 'Napoli Basket'), ctx))

    def test_no_generic_prefix_suffix_or_fuzzy_variants(self):
        ctx = self.ctx(TOFAS, NAPOLI)
        sctx = self.ctx(SIAULIAI, TTK)
        for away in ('Basket Napoli', 'Napoli Bask', 'BC Napoli', 'Napoli Basket Club', 'SSC Napoli Basket'):
            with self.subTest(away=away):
                self.assertFalse(matching(self.event('Tofaş', away), ctx))
        for home in ('KK Siauliai', 'Siauliai BC', 'BC Siauliai Club', 'BK Siauliai'):
            with self.subTest(home=home):
                self.assertFalse(matching(self.event(home, 'Türk Telekom'), sctx))

    def test_quote_parser_accepts_the_matched_record_with_the_same_rule(self):
        from hybrid_engine.production_markets import iddaa_quotes
        base = target(TOFAS, NAPOLI, start=START, league='EUROCUP')
        market = dict(native_market_id=1, period='FULL', market='WINNER', line=None,
                      prices=dict(home=1.9, away=1.9), include_overtime=True)
        record = dict(platform='İddaa', league='EUROCUP', fixture_id=base['fixture_id'], observed_at_utc=NOW,
                      events=[dict(id=7, home='Tofaş', away='Napoli Basket', start=START, quotes=[],
                                   normalized_markets=[market])])
        quotes = iddaa_quotes(record, self.ctx(TOFAS, NAPOLI), base, NOW)
        self.assertEqual(len(quotes), 1)
        # The accepted quote is bound to the official target by fixture identity; the
        # team dicts themselves are no longer copied into every quote (see
        # tests/test_market_quote_context.py).
        payload = quotes[0]['payload']
        self.assertEqual((payload['league'], payload['fixture_id'], payload['fixture_start_utc'], payload['source_provider']),
                         ('EUROCUP', base['fixture_id'], START, 'IDDAA'))
        self.assertNotIn('home', payload)
        self.assertNotIn('away', payload)

    def test_quote_parser_rejects_a_label_outside_the_explicit_table(self):
        from hybrid_engine.production_markets import iddaa_quotes
        base = target(TOFAS, NAPOLI, start=START, league='EUROCUP')
        market = dict(native_market_id=1, period='FULL', market='WINNER', line=None,
                      prices=dict(home=1.9, away=1.9), include_overtime=True)
        for home, away in (('Tofaş', 'Napoli Basket Club'), ('Tofas Spor', 'Napoli Basket'), ('Napoli Basket', 'Tofaş')):
            record = dict(platform='İddaa', league='EUROCUP', fixture_id=base['fixture_id'], observed_at_utc=NOW,
                          events=[dict(id=7, home=home, away=away, start=START, quotes=[], normalized_markets=[market])])
            with self.subTest(home=home, away=away), self.assertRaisesRegex(ValueError, '^IDDAA_FIXTURE_OR_CLOCK$'):
                iddaa_quotes(record, self.ctx(TOFAS, NAPOLI), base, NOW)


class ExhaustiveSideTests(TestCase):
    """Every ordered pair of the 32 official EuroCup clubs: a mapped label may only
    ever bind its own club, on the side the official fixture gives it."""

    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)

    def test_mapped_labels_never_bind_a_wrong_club_or_side(self):
        from tests.test_europe_market_identity import official_receipts
        clubs = official_receipts(league='EUROCUP')['clubs']['document']['data']
        self.assertEqual(len(clubs), 32)
        expected = {'Napoli Basket': 'NAP', 'BC Siauliai': 'SIA'}
        source = ClubSource()
        checked = accepted = 0
        for h in clubs:
            for a in clubs:
                if h['code'] == a['code']:
                    continue
                ctx = with_official_catalog(target((h['code'], h['name']), (a['code'], a['name']), start=START,
                                                   league='EUROCUP'), fetcher=source, clock=lambda: NOW)
                self.assertEqual(ctx['current_team_identity']['status'], 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
                for label, code in expected.items():
                    # Mapped label at home, the real away name opposite (and the reverse).
                    home_ok = matching(dict(d=START, hn=label, an=a['name']), ctx)
                    away_ok = matching(dict(d=START, hn=h['name'], an=label), ctx)
                    self.assertEqual(home_ok, h['code'] == code, (label, h['code'], a['code']))
                    self.assertEqual(away_ok, a['code'] == code, (label, h['code'], a['code']))
                    # Same label on both sides can never match one fixture.
                    self.assertFalse(matching(dict(d=START, hn=label, an=label), ctx))
                    accepted += home_ok + away_ok
                    checked += 3
        self.assertEqual(checked, 32 * 31 * 2 * 3)
        self.assertEqual(accepted, 2 * 31 * 2)   # each label: 31 fixtures at home + 31 away


class AllLabelsSideTests(TestCase):
    """Every table label, in its own league: binds its own club against every opponent on
    either side, and never stands in for any other club of that league on either side."""

    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)

    def test_every_label_binds_only_its_own_club(self):
        from tests.test_europe_market_identity import official_receipts
        source = ClubSource()
        expected = {('EUROCUP', 'Napoli Basket'): 'NAP', ('EUROCUP', 'BC Siauliai'): 'SIA',
                    ('EUROCUP', 'Rigas Zelli'): 'RIG', ('EUROCUP', 'Hapoel Jerusalem'): 'JER',
                    ('EUROCUP', 'Olimp Ljubljana'): 'LJU', ('EUROCUP', 'Reyer Venezia'): 'VNC',
                    ('EUROCUP', 'Aquila Basket Trento'): 'TRN', ('EUROCUP', 'Derthona Basket'): 'TRT',
                    ('EUROCUP', 'Balkan Bot'): 'BLK', ('EUROCUP', 'San Pablo Burgos'): 'BGS',
                    ('EUROCUP', 'KK Bosna Royal Sarajevo'): 'BOS', ('EUROCUP', 'Neptunas K'): 'KLA',
                    ('EUROCUP', 'BC Roma Spqr'): 'BCR',
                    ('EUROLEAGUE', 'BC Dubai'): 'DUB', ('EUROLEAGUE', 'Kızıl Yıldız'): 'RED',
                    ('EUROLEAGUE', 'Asvel Villeurbanne'): 'ASV', ('EUROLEAGUE', 'Bayern Münih'): 'MUN'}
        self.assertEqual(set(expected), set(IDDAA_OFFICIAL_NAMES))
        accepted = 0
        for (league, label), own in expected.items():
            clubs = {c['code']: c['name'] for c in
                     official_receipts(league=league)['clubs']['document']['data']}
            self.assertIn(own, clubs)

            def ctx(h, a):
                return with_official_catalog(target((h, clubs[h]), (a, clubs[a]), start=START, league=league),
                                             fetcher=source, clock=lambda: NOW)
            others = sorted(c for c in clubs if c != own)
            for opp in others:                         # own club vs every opponent, both sides
                home = ctx(own, opp)
                away = ctx(opp, own)
                self.assertTrue(matching(dict(d=START, hn=label, an=clubs[opp]), home), (label, opp))
                self.assertTrue(matching(dict(d=START, hn=clubs[opp], an=label), away), (label, opp))
                self.assertFalse(matching(dict(d=START, hn=clubs[opp], an=label), home), (label, opp))
                self.assertFalse(matching(dict(d=START, hn=label, an=clubs[opp]), away), (label, opp))
                accepted += 2
            for wrong in others:                       # label never stands in for another club
                foil = others[0] if wrong != others[0] else others[1]
                pair = ctx(wrong, foil)
                self.assertFalse(matching(dict(d=START, hn=label, an=clubs[foil]), pair), (label, wrong))
                self.assertFalse(matching(dict(d=START, hn=clubs[foil], an=label), ctx(foil, wrong)), (label, wrong))
        self.assertEqual(accepted, 2 * (13 * 31 + 4 * 19))
