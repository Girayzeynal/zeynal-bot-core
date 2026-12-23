"""Official club catalog for production Europe market lookups.

Club data: the repository's captured official 2026 documents, unchanged except
for their observation clocks: EuroLeague (europe-provider-alias-phase956, 20
clubs, competition E) and EuroCup (eurocup-city-alias-phase951, 32 clubs,
competition U). Provider events are synthetic and
use the names The Odds API showed in production ("Panathinaikos", "Žalgiris").
No network, credentials, Telegram, production database or /data.
"""
from copy import deepcopy
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from core.team_identity import IdentityRefusal, digest
from hybrid_engine import europe_market_identity as emi
from hybrid_engine.europe_market_identity import with_official_catalog
from hybrid_engine.europe_provider_identity import side_for
from hybrid_engine.iddaa_bulletin import matching
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge, matches
from hybrid_engine.provider_identity import bind
from tests.test_provider_bridge import SECRET, SNAPSHOT
from tests.test_season_archive_audit import NOW

ROOT = Path(__file__).resolve().parents[1]
SPORT = 'basketball_euroleague'
EVENTS = f'https://api.the-odds-api.com/v4/sports/{SPORT}/events'


CAPTURED = {'EUROLEAGUE': ('europe-provider-alias-phase956-20261117.json.gz', 'official_documents'),
            'EUROCUP': ('eurocup-city-alias-phase951-20261117.json.gz', 'documents')}


def official_receipts(at=NOW, league='EUROLEAGUE'):
    name, key = CAPTURED[league]
    with gzip.open(ROOT / 'docs/evidence' / name, 'rt') as f:
        wrapper = json.load(f)
    docs = deepcopy(wrapper['payload'][key])
    for receipt in docs.values():
        if digest(receipt['document']) != receipt['document_sha256']:
            raise ValueError('CAPTURED_OFFICIAL_DOCUMENT_PIN')
        receipt.update(observed_at_utc=at - 1, ingested_at_utc=at)
    return docs


class ClubSource:
    """Serves the captured official documents by URL and counts calls."""

    def __init__(self, fail=False):
        self.docs = {r['source_url']: r for league in CAPTURED for r in official_receipts(league=league).values()}
        self.calls = []
        self.fail = fail
        self.lock = threading.Lock()

    def __call__(self, provider, url):
        with self.lock:
            self.calls.append((provider, url))
        if self.fail or provider != 'EUROLEAGUE_LIVE' or url not in self.docs:
            return dict(provider=provider, source_url=url, status='SOURCE_NETWORK_ERROR')
        return deepcopy(self.docs[url])


def target(home=('DUB', 'Dubai Basketball'), away=('PAN', 'Panathinaikos AKTOR Athens'), start=NOW + 7200,
           league='EUROLEAGUE'):
    s = deepcopy(SNAPSHOT)
    s.pop('european_team_catalog', None)
    s.update(league=league, season='2026/2027', fixture_start_utc=start, prediction_generated_at_utc=NOW,
             home=dict(provider_id=home[0], official_name=home[1]),
             away=dict(provider_id=away[0], official_name=away[1]))
    return s


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def provider_event(home='Dubai Basketball', away='Panathinaikos', start=NOW + 7200, sport=SPORT):
    return dict(id='SYNTHETIC_EVENT_ONLY', sport_key=sport, home_team=home, away_team=away, commence_time=iso(start))


def discovery_receipt(events):
    return dict(provider='THE_ODDS_API', status='DOCUMENT_RECEIVED', http_status=200, source_url=EVENTS,
                document=events, document_sha256=digest(events), observed_at_utc=NOW, ingested_at_utc=NOW)


class CatalogTests(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)

    def attach(self, ctx, source=None):
        return with_official_catalog(ctx, fetcher=source or ClubSource(), clock=lambda: NOW)

    def test_production_provider_names_bind_to_official_clubs(self):
        cases = [(('DUB', 'Dubai Basketball'), ('PAN', 'Panathinaikos AKTOR Athens'), 'Dubai Basketball', 'Panathinaikos'),
                 (('ZAL', 'Zalgiris Kaunas'), ('PAM', 'Valencia Basket'), 'Žalgiris', 'Valencia Basket')]
        for home, away, provider_home, provider_away in cases:
            with self.subTest(fixture=provider_home + ' - ' + provider_away):
                ctx = self.attach(target(home, away))
                self.assertEqual(ctx['current_team_identity']['status'], 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
                self.assertEqual(side_for(provider_home, ctx), 'home')
                self.assertEqual(side_for(provider_away, ctx), 'away')

    def test_without_the_catalog_the_production_names_do_not_match(self):
        # The defect seen in production (NO_TEAM_PAIR_IN_RETURNED_EVENTS).
        self.assertFalse(matches(provider_event(), target()))
        self.assertTrue(matches(provider_event(), self.attach(target())))

    def test_odds_event_binding_succeeds_only_with_the_catalog(self):
        receipt = discovery_receipt([provider_event()])
        with self.assertRaisesRegex(ValueError, 'OFFICIAL_TEAM_ALIAS_OR_EXACT_START_REQUIRED'):
            bind(deepcopy(receipt), target(), asof_utc=NOW)
        event, binding = bind(deepcopy(receipt), self.attach(target()), asof_utc=NOW)
        self.assertEqual(event['id'], 'SYNTHETIC_EVENT_ONLY')
        self.assertEqual(binding['payload']['delta_seconds'], 0)

    def test_iddaa_matching_uses_the_same_catalog(self):
        event = dict(d=NOW + 7200, hn='Dubai Basketball', an='Panathinaikos')
        self.assertFalse(matching(event, target()))
        self.assertTrue(matching(event, self.attach(target())))

    def test_no_fuzzy_matching(self):
        ctx = self.attach(target())
        # Official variants (name, abbreviatedName, editorialName, permanent names, tvCode and
        # city-derived forms from season_participants) are registry rules; anything else is refused.
        for name in ('Panathinaikos B', 'Panath', 'Panathinaikos Athens BC', 'Dubai Basketball Club'):
            with self.subTest(name=name):
                try:
                    side = side_for(name, ctx)
                except (ValueError, IdentityRefusal):
                    side = None
                self.assertIsNone(side)

    def test_source_failure_keeps_exact_names_only(self):
        source = ClubSource(fail=True)
        ctx = self.attach(target(), source)
        self.assertNotIn('european_team_catalog', ctx)
        self.assertEqual(ctx['current_team_identity']['status'], 'CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')
        self.assertFalse(matches(provider_event(), ctx))

    def test_target_club_id_conflict_attaches_nothing(self):
        ctx = self.attach(target(home=('ZAL', 'Dubai Basketball')))
        self.assertNotIn('european_team_catalog', ctx)
        self.assertEqual(ctx['current_team_identity']['status'], 'CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')

    def test_no_lookup_at_or_after_tipoff(self):
        source = ClubSource()
        ctx = self.attach(target(start=NOW), source)
        self.assertEqual(source.calls, [])
        self.assertNotIn('european_team_catalog', ctx)

    def test_caller_context_is_never_modified(self):
        original = target()
        before = digest(original)
        self.attach(original)
        self.assertEqual(digest(original), before)
        self.assertNotIn('european_team_catalog', original)

    def test_nba_and_already_attached_contexts_are_untouched(self):
        source = ClubSource()
        nba = deepcopy(SNAPSHOT)
        self.assertIs(with_official_catalog(nba, fetcher=source, clock=lambda: NOW), nba)
        attached = self.attach(target())
        self.assertIs(with_official_catalog(attached, fetcher=source, clock=lambda: NOW), attached)
        self.assertEqual(source.calls, [])

    def test_catalog_is_cached_and_fetched_once_under_concurrency(self):
        source = ClubSource()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.attach(target(), source))) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(source.calls), 2)                       # season + clubs, once
        self.assertTrue(all(r['current_team_identity']['status'] == 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED'
                            for r in results))


class CoverageTests(TestCase):
    """Both leagues: every official club still matches by its official name (no regression of
    matches that worked before), each league uses only its own catalog, and the EuroCup
    catalog binds its own clubs."""

    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)
        self.source = ClubSource()

    def clubs(self, league):
        return [(r['code'], r['name']) for r in official_receipts(league=league)['clubs']['document']['data']]

    def attach(self, ctx):
        return with_official_catalog(ctx, fetcher=self.source, clock=lambda: NOW)

    def test_every_official_name_still_matches_with_the_catalog(self):
        for league in CAPTURED:
            clubs = self.clubs(league)
            for i, home in enumerate(clubs):
                away = clubs[(i + 1) % len(clubs)]
                with self.subTest(league=league, home=home[1]):
                    ctx = self.attach(target(home, away, league=league))
                    self.assertEqual(ctx['current_team_identity']['status'], 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
                    self.assertEqual(side_for(home[1], ctx), 'home')
                    self.assertEqual(side_for(away[1], ctx), 'away')
                    sport = 'basketball_eurocup' if league == 'EUROCUP' else SPORT
                    self.assertTrue(matches(provider_event(home[1], away[1], sport=sport), ctx))
                    other = SPORT if league == 'EUROCUP' else 'basketball_eurocup'
                    self.assertFalse(matches(provider_event(home[1], away[1], sport=other), ctx))
        self.assertEqual(len(self.source.calls), 4)                  # one season+clubs fetch per league

    def test_eurocup_catalog_binds_eurocup_provider_names(self):
        ctx = self.attach(target(('PAO', 'PAOK Thessaloniki'), ('BUR', 'Tofas Bursa'), league='EUROCUP'))
        self.assertEqual(ctx['current_team_identity']['status'], 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
        self.assertEqual(side_for('PAOK', ctx), 'home')
        self.assertEqual(side_for('Tofas', ctx), 'away')
        self.assertTrue(any('/competitions/U/seasons/U2026' in url for _, url in self.source.calls))
        self.assertFalse(any('/competitions/E/' in url for _, url in self.source.calls))

    def test_leagues_never_share_a_catalog(self):
        # EuroCup code PAO is PAOK; in EuroLeague, PAO is Panathinaikos' tvCode (club PAN).
        cup = self.attach(target(('PAO', 'PAOK Thessaloniki'), ('BUR', 'Tofas Bursa'), league='EUROCUP'))
        league = self.attach(target())
        self.assertNotEqual(cup['european_team_catalog']['sha256'], league['european_team_catalog']['sha256'])
        for name in ('Panathinaikos', 'Dubai Basketball'):
            with self.subTest(name=name):
                try:
                    side = side_for(name, cup)
                except (ValueError, IdentityRefusal):
                    side = None
                self.assertIsNone(side)
        # A EuroLeague club presented as a EuroCup fixture attaches no catalog.
        wrong = self.attach(target(league='EUROCUP'))
        self.assertNotIn('european_team_catalog', wrong)
        self.assertEqual(wrong['current_team_identity']['status'], 'CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')


class EuropeOdds:
    """The Odds API stand-in serving a EuroLeague event named as in production."""

    def __init__(self, event):
        self.event = event
        self.calls = []

    def __call__(self, provider, url, key, *, timeout):
        self.calls.append((provider, url))
        path = urlsplit(url).path
        if path.endswith('/sports/'):
            document = [dict(key=SPORT, active=True)]
        elif path.endswith('/events'):
            document = [deepcopy(self.event)]
        else:
            document = deepcopy(self.event)
            document['bookmakers'] = [dict(key='synthetic', title='SYNTHETIC ONLY', last_update=iso(NOW - 1), markets=[
                dict(key='totals', outcomes=[dict(name='Over', point=170.5, price=1.9),
                                             dict(name='Under', point=170.5, price=1.9)]),
                dict(key='spreads', outcomes=[dict(name=self.event['home_team'], point=-1.5, price=1.9),
                                              dict(name=self.event['away_team'], point=1.5, price=1.9)])])]
        return dict(provider=provider, status='DOCUMENT_RECEIVED', http_status=200, source_url=url,
                    document=document, document_sha256=digest(document), observed_at_utc=NOW, ingested_at_utc=NOW)


class BridgeTests(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        emi.clear_cache()
        self.addCleanup(emi.clear_cache)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def collect(self, source):
        odds = EuropeOdds(provider_event())
        access = ProviderAccess({'THE_ODDS_API': SECRET}, getter=odds, clock=lambda: NOW)
        bridge = ProviderBridge(access, Path(self.tmp.name) / 'evidence', clock=lambda: NOW)
        snap = target()
        before = digest(snap)
        emi.enable_live_catalog(source)
        try:
            report = bridge.collect(snap)
        finally:
            emi.disable_live_catalog()
        self.assertEqual(digest(snap), before)                       # caller's context unchanged
        return report, odds

    def test_production_bridge_binds_the_europe_event_and_reads_the_market(self):
        source = ClubSource()
        report, odds = self.collect(source)
        odds_report = report['providers']['THE_ODDS_API']
        self.assertEqual(report['current_team_identity']['status'], 'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
        self.assertNotEqual(odds_report['status'], 'EXACT_FIXTURE_MATCH_REQUIRED', odds_report)
        self.assertEqual(odds_report['status'], 'OBSERVED_RULES_AND_CALIBRATION_PENDING')
        self.assertTrue(any(urlsplit(url).path.endswith('/SYNTHETIC_EVENT_ONLY/odds') for _, url in odds.calls))
        self.assertEqual(len(source.calls), 2)
        self.assertNotIn(SECRET, json.dumps(report))

    def test_without_a_catalog_the_bridge_refuses_exactly_as_before(self):
        report, odds = self.collect(ClubSource(fail=True))
        self.assertEqual(report['current_team_identity']['status'], 'CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')
        self.assertEqual(report['providers']['THE_ODDS_API']['status'], 'EXACT_FIXTURE_MATCH_REQUIRED')
        self.assertFalse(any(urlsplit(url).path.endswith('/odds') for _, url in odds.calls))


class IddaaHookTests(TestCase):
    def test_review_attaches_the_catalog_for_europe_only(self):
        from hybrid_engine.iddaa_bulletin import Bulletin, SourceError
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            bulletin = Bulletin(Path(tmp), clock=lambda: NOW)
            seen = []

            def spy(ctx, **kw):
                seen.append(ctx['league'])
                return ctx

            with patch('hybrid_engine.europe_market_identity.with_official_catalog', side_effect=spy), \
                    patch.object(Bulletin, 'document', side_effect=SourceError('SYNTHETIC_STOP')):
                for league, ctx in (('EUROLEAGUE', target()), ('NBA', dict(SNAPSHOT))):
                    try:
                        bulletin.review(league, ctx)
                    except SourceError:
                        pass
                    bulletin.retry_at = 0
            self.assertEqual(seen, ['EUROLEAGUE'])


class OptInTests(TestCase):
    def setUp(self):
        emi.disable_live_catalog()
        self.addCleanup(emi.disable_live_catalog)

    def test_disabled_by_default_returns_the_context_untouched(self):
        ctx = target()
        with patch('time.time', return_value=NOW):
            self.assertIs(with_official_catalog(ctx, clock=lambda: NOW), ctx)
        self.assertNotIn('current_team_identity', ctx)

    def test_bridge_without_enable_behaves_exactly_as_before(self):
        with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
            odds = EuropeOdds(provider_event())
            bridge = ProviderBridge(ProviderAccess({'THE_ODDS_API': SECRET}, getter=odds, clock=lambda: NOW),
                                    Path(tmp) / 'e', clock=lambda: NOW)
            report = bridge.collect(target())
        self.assertNotIn('current_team_identity', report)
        self.assertEqual(report['providers']['THE_ODDS_API']['status'], 'EXACT_FIXTURE_MATCH_REQUIRED')

    def test_production_startup_enables_the_live_catalog(self):
        source = (ROOT / 'main.py').read_text(encoding='utf-8')
        start = source.index('def build_app')
        body = source[start:source.index('\ndef ', start + 1)]
        self.assertIn('enable_live_catalog(_catalog_fetch)', body)
        self.assertLess(body.index("app.bot_data['verified_analysis_service']=production_service()"),
                        body.index('enable_live_catalog(_catalog_fetch)'))


class IddaaQuoteTests(TestCase):
    """İddaa quotes must survive the second, exact check in production_markets.iddaa_quotes.

    Uses the real clock: with_official_catalog and the official registry read it directly.
    """

    def setUp(self):
        import time
        self.now = int(time.time())
        self.start = self.now + 7200
        self.source = ClubSource()
        self.source.docs = {k: dict(v, observed_at_utc=self.now - 1, ingested_at_utc=self.now)
                            for k, v in self.source.docs.items()}
        emi.enable_live_catalog(self.source)
        self.addCleanup(emi.disable_live_catalog)
        self.ctx = target(start=self.start)
        self.ctx.update(home_team_id='DUB', away_team_id='PAN', prediction_generated_at_utc=self.now)

    def record(self, home='Dubai Basketball', away='Panathinaikos'):
        return dict(platform='İddaa', league='EUROLEAGUE', fixture_id=self.ctx['fixture_id'], observed_at_utc=self.now,
                    events=[dict(start=self.start, home=home, away=away, normalized_markets=[
                        dict(market='TOTAL', period='FULL', line=170.5, prices=dict(over=1.85, under=1.85),
                             include_overtime=True, native_market_id=1)])])

    def test_provider_names_survive_the_second_check(self):
        from hybrid_engine.production_markets import iddaa_quotes
        rows = iddaa_quotes(self.record(), self.ctx, self.ctx, self.now)
        self.assertEqual([(r['payload']['market'], r['payload']['line']) for r in rows], [('TOTAL', 170.5)])
        self.assertNotIn('european_team_catalog', rows[0]['payload'])     # payload is built from target only
        self.assertNotIn('european_team_catalog', self.ctx)                # caller context unchanged

    def test_without_catalog_or_with_unofficial_names_quotes_are_refused(self):
        from hybrid_engine.production_markets import iddaa_quotes
        with self.assertRaisesRegex(ValueError, 'IDDAA_FIXTURE_OR_CLOCK'):
            iddaa_quotes(self.record(home='Dubai Basketball Club'), self.ctx, self.ctx, self.now)
        emi.disable_live_catalog()
        with self.assertRaisesRegex(ValueError, 'IDDAA_FIXTURE_OR_CLOCK'):          # behaviour before the catalog
            iddaa_quotes(self.record(), self.ctx, self.ctx, self.now)

    def test_analyze_market_path_admits_iddaa_quotes_with_one_catalog_fetch(self):
        import verified_analysis as va
        record = self.record()

        class Bulletin:
            last_failure = None

            def review(inner, league, ctx, return_observation=False):
                # The real Bulletin.review matches with its own catalog copy; the caller's ctx stays bare.
                from hybrid_engine.iddaa_bulletin import matching
                checked = with_official_catalog(ctx)
                assert matching(dict(d=self.start, hn='Dubai Basketball', an='Panathinaikos'), checked)
                return dict(record, observed_at_utc=int(__import__('time').time()))

        market_target = {k: self.ctx[k] for k in ('league', 'season', 'fixture_id', 'fixture_start_utc', 'home', 'away',
                                                  'home_team_id', 'away_team_id')}
        market_target.update(provider_fixture_ids={}, model_version='TEST', model_digest=va.MODEL_DIGEST,
                             input_clocks=[dict(provider='EUROLEAGUE_LIVE', observed_at_utc=self.now - 60,
                                                ingested_at_utc=self.now - 60)])
        with TemporaryDirectory() as tmp, \
                patch('hybrid_engine.provider_access.shared_provider_access',
                      return_value=ProviderAccess({}, getter=lambda *a, **k: None)):
            evidence = va._collect_market_evidence(market_target, Bulletin(), ())
        self.assertEqual(evidence['diagnostics']['iddaa_status'], 'IDDAA_QUOTES_VERIFIED', evidence['diagnostics'])
        self.assertEqual([(q['payload']['source_provider'], q['payload']['line']) for q in evidence['quotes']],
                         [('IDDAA', 170.5)])
        self.assertEqual(len(self.source.calls), 2)                        # season + clubs, shared by both checks
