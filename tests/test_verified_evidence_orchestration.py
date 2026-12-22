"""Regression coverage for evidence admission and immutable analysis receipts."""
from copy import deepcopy
import tempfile
import unittest
from unittest.mock import patch

from core.team_identity import digest
from verified_analysis import _admit_espn_market_quotes, _admit_market_quotes, _collect_europe_market_identity_context, _collect_market_evidence, _collect_roster_evidence, render_analysis
from hybrid_engine.player_inputs import assess_player_input_eligibility
from live_analysis_ledger import LiveAnalysisLedger
from providers.season_participants import participant_urls
from tests.test_team_identity import documents as participant_documents


class EuropeMarketIdentityBindingTests(unittest.TestCase):
    def test_official_season_catalog_is_bound_to_market_context(self):
        from tests.test_season_archive_audit import NOW
        clubs = [
            dict(code="PRS", name="Paris Basketball", abbreviatedName="Paris Basketball",
                 editorialName="Paris", clubPermanentName="Paris Basketball",
                 clubPermanentAlias="Paris Basketball", city="Paris", isVirtual=False),
            dict(code="ULK", name="Fenerbahce New Sponsor Istanbul", abbreviatedName="Fenerbahce",
                 editorialName="Fenerbahce", clubPermanentName="Fenerbahce Beko Istanbul",
                 clubPermanentAlias="Fenerbahce", city="Istanbul", isVirtual=False),
        ]
        source_documents = participant_documents("EUROLEAGUE", 2026, at=NOW-1, rows=clubs)
        urls = participant_urls("EUROLEAGUE", 2026)
        calls = []
        def fetcher(provider, url):
            calls.append((provider, url))
            return deepcopy(source_documents[next(name for name, source_url in urls.items()
                                                   if source_url == url)])
        target = dict(league="EUROLEAGUE", season="2026/2027", fixture_id="fixture-eu",
            fixture_start_utc=NOW+7200, home={"provider_id":"PRS","official_name":"Paris Basketball"},
            away={"provider_id":"ULK","official_name":"Fenerbahce New Sponsor Istanbul"},
            home_team_id="PRS", away_team_id="ULK")
        with patch("time.time", return_value=NOW):
            result = _collect_europe_market_identity_context(target, fetcher, clock=lambda:NOW)
        self.assertEqual(calls, [("EUROLEAGUE_LIVE", urls["season"]),
                                 ("EUROLEAGUE_LIVE", urls["clubs"])])
        self.assertEqual(result["european_team_catalog"]["sha256"],
                         digest(result["european_team_catalog"]["documents"]))
        self.assertEqual(result["current_team_identity"]["status"],
                         "OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED")
        self.assertEqual(result["current_team_identity"]["rule"],
                         "EUROPE_OFFICIAL_ALIASES_EXACT_START_V1")
        self.assertEqual(result["current_team_identity"]["home_team_id"], "PRS")
        self.assertEqual(result["current_team_identity"]["away_team_id"], "ULK")
        self.assertFalse(result["current_team_identity"]["fuzzy_matching"])
        from hybrid_engine.europe_provider_identity import side_for
        # The official catalog has a strict five-minute freshness window.
        # Keep the resolver assertion on the same fixed clock as the fetched
        # source receipts; do not weaken production freshness validation.
        with patch("time.time", return_value=NOW):
            self.assertEqual(side_for("Fenerbahce", result), "away")
        self.assertNotIn("european_team_catalog", target)

    def test_identity_catalog_collection_stops_at_tipoff(self):
        target = dict(league="EUROCUP", season="2026/2027", fixture_start_utc=100,
            home={"provider_id":"NEP","official_name":"Neptunas"},
            away={"provider_id":"BUD","official_name":"Buducnost"})
        calls = []
        def fetcher(provider, url):
            calls.append((provider, url))
            raise AssertionError("NO_POST_TIPOFF_IDENTITY_FETCH")
        with patch("providers.season_participants.participant_urls",
                   return_value={"clubs":"https://api-live.euroleague.net/clubs"}):
            with self.assertRaisesRegex(ValueError, "TIPOFF_DURING_IDENTITY_REVIEW"):
                _collect_europe_market_identity_context(target, fetcher, clock=lambda:100)
        self.assertEqual(calls, [])


class MarketEvidenceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.target = dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            home_team_id="h1", away_team_id="a1", fixture_start_utc=2000)

    def test_quote_after_prediction_or_wrong_fixture_is_rejected(self):
        good = dict(payload=dict(fixture_id="fixture-x", fixture_start_utc=2000,
            observed_at_utc=1100, ingested_at_utc=1110), sha256="a"*64)
        late = dict(payload=dict(fixture_id="fixture-x", fixture_start_utc=2000,
            observed_at_utc=1201, ingested_at_utc=1202), sha256="b"*64)
        wrong = dict(payload=dict(fixture_id="other", fixture_start_utc=2000,
            observed_at_utc=1100, ingested_at_utc=1110), sha256="c"*64)
        with patch("hybrid_engine.production_markets.odds_quotes",
                   side_effect=[[good], [late], [wrong]]):
            admitted, rejected = _admit_market_quotes([{}, {}, {}], self.target, 1200)
        self.assertEqual(admitted, [good])
        self.assertEqual(rejected, 2)

    def test_cached_espn_market_quote_requires_exact_fixture_and_clock(self):
        from core.team_identity import digest
        target=dict(self.target,provider_fixture_ids=["fixture-provider"],league="NBA",
            season="2026/2027",home_team_id="h1",away_team_id="a1")
        url="https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261214"
        document={"events":[]}
        receipt=dict(provider="ESPN",status="DOCUMENT_RECEIVED",http_status=200,
            source_url=url,document=document,document_sha256=digest(document),
            observed_at_utc=1100,ingested_at_utc=1110)
        def quote(fixture="fixture-x", observed=1100):
            payload=dict(league="NBA",season="2026/2027",fixture_id=fixture,
                provider_fixture_id="fixture-provider",fixture_start_utc=2000,
                home_team_id="h1",away_team_id="a1",market="TOTAL",line=220.5,
                bookmaker_id="book-1",bookmaker="Synthetic",source_url=url,
                document_sha256=receipt["document_sha256"],observed_at_utc=observed,
                ingested_at_utc=1110,settlement_scope="UNKNOWN",
                closing_time_verified=False)
            return dict(payload=payload,sha256=digest(payload))
        with patch("hybrid_engine.observed_markets.observe_espn",
                   return_value={"quotes":[quote(),quote("wrong-fixture"),quote(observed=1300)]}) as observe:
            admitted,rejected=_admit_espn_market_quotes([receipt],target,1200)
        observe.assert_called_once_with(receipt,now_utc=1200)
        self.assertEqual(len(admitted),1)
        self.assertEqual(rejected,2)
        self.assertEqual(admitted[0]["payload"]["source_provider"],"ESPN")
        self.assertEqual(admitted[0]["sha256"],digest(admitted[0]["payload"]))
        self.assertEqual(admitted[0]["payload"]["settlement_scope"],"UNKNOWN")
        self.assertFalse(admitted[0]["payload"]["closing_time_verified"])

    def test_five_minute_cutoff_prevents_any_market_provider_call(self):
        with patch("hybrid_engine.provider_bridge.ProviderBridge") as bridge:
            result = _collect_market_evidence(dict(self.target, fixture_start_utc=1250))
        self.assertEqual(result["status"], "PREMATCH_CUTOFF_REACHED")
        bridge.assert_not_called()

    def test_market_evidence_uses_ephemeral_directory_not_snapshot_store(self):
        now = 1000
        target = dict(self.target, fixture_start_utc=2000, prediction_generated_at_utc=now,
            home={"provider_id":"h1"}, away={"provider_id":"a1"},
            model_version="V1", model_digest="d"*64, input_clocks=[])
        saved = dict(fixture_id="fixture-x", providers={"THE_ODDS_API":{"status":"OBSERVED",
            "observations":[]}})
        pin = digest(saved)

        class FakeBridge:
            def __init__(self, access, directory, *, extended=False):
                self.directory = directory
                self.extended = extended
            def collect(self, snapshot, *, finalize_prediction_clock=False):
                self.asserted_snapshot = snapshot
                return dict(source_pin=pin, prediction_utc=1100, status="OBSERVED")
            def read_receipt(self, value):
                return saved

        with patch("hybrid_engine.provider_access.shared_provider_access", return_value=object()), \
             patch("hybrid_engine.provider_bridge.ProviderBridge", FakeBridge), \
             patch("market_snapshot_store.MarketSnapshotStore") as store, \
             patch("verified_analysis.time.time", return_value=now):
            result = _collect_market_evidence(target)
        self.assertEqual(result["quotes"], [])
        store.assert_not_called()



    def test_espn_fallback_keeps_odds_api_401_as_provider_failure_not_market_result(self):
        now=1000
        target=dict(self.target,fixture_start_utc=5000,
            provider_fixture_ids=["fixture-provider"],
            home={"provider_id":"h1","official_name":"Home"},
            away={"provider_id":"a1","official_name":"Away"})
        from core.team_identity import digest
        quote_payload=dict(fixture_id="fixture-x",fixture_start_utc=5000,
            source_provider="ESPN",period="FULL",market="TOTAL",line=220.5,
            observed_at_utc=990,ingested_at_utc=995)
        quote=dict(payload=quote_payload,sha256=digest(quote_payload))
        class FakeBridge:
            def __init__(self,access,directory,*,extended=False): pass
            def collect(self,context,*,finalize_prediction_clock=False):
                return dict(source_pin=None,prediction_utc=now,status="AUTHENTICATION_FAILED",
                    providers={"THE_ODDS_API":{"status":"AUTHENTICATION_FAILED",
                        "error_codes":["AUTHENTICATION_FAILED"],"http_status":401}})
        with patch("hybrid_engine.provider_access.shared_provider_access",return_value=object()), \
             patch("hybrid_engine.provider_bridge.ProviderBridge",FakeBridge), \
             patch("verified_analysis._admit_espn_market_quotes",return_value=([quote],0)), \
             patch("verified_analysis.time.time",return_value=now):
            result=_collect_market_evidence(target)
        self.assertEqual(result["status"],"VERIFIED_PREMATCH_QUOTES")
        self.assertEqual(result["diagnostics"]["source_summary"]["sources"],["ESPN"])
        self.assertIsNone(result["diagnostics"]["error_code"])
        self.assertEqual(result["diagnostics"]["provider_failures"],[{
            "provider":"THE_ODDS_API","status":"AUTHENTICATION_FAILED",
            "error_code":"AUTHENTICATION_FAILED","http_status":401,"auth_fallback_status":"NOT_RECORDED"}])

class RosterEvidenceOrchestrationTests(unittest.TestCase):
    def test_two_source_status_without_minutes_or_rotation_stays_out_of_model(self):
        from hybrid_engine.current_roster import PREFIX
        pdf_url = "https://official.nba.com/injury-report/test.pdf"
        class FakeReviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS", observed_at_utc=116,
                    official_pdf_clock_verified=True, official_extraction_status="PARSED_TABLE_ROWS",
                    official_parsed_rows=1, official_fixture_rows=1,
                    sources=[
                        dict(url=PREFIX+"summary?event=fixture-provider", body_sha256="a"*64,
                             observed_at_utc=115),
                        dict(url=pdf_url, body_sha256="b"*64, observed_at_utc=116),
                    ],
                    official_report=dict(source_url=pdf_url, report_timestamp_utc=105),
                    records=[
                        dict(team_id="h1",player_id="p1",player_name="Player One",
                             status="Out",source="ESPN",status_updated_at_utc=100),
                        dict(team_id="h1",player_id="p1",player_name="Player One",
                             status="Out",source="NBA_OFFICIAL_PDF"),
                    ])
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=300,
            prediction_generated_at_utc=110,model_digest="d"*64,
            home_team_id="h1",away_team_id="a1",
            home={"provider_id":"h1"},away={"provider_id":"a1"})
        packet=_collect_roster_evidence(target,FakeReviewer())
        self.assertEqual(packet["source_count"],2)
        self.assertEqual(packet["evidence_available_at_utc"],116)
        self.assertEqual(packet["diagnostics"]["candidate_count"],1)
        self.assertEqual(packet["diagnostics"]["outcome"], "COMPLETED")
        self.assertEqual(packet["diagnostics"]["official_fixture_rows"], 1)
        self.assertEqual(len(packet["player_candidates"]),1)
        assessment=assess_player_input_eligibility(packet["player_candidates"],
            fixture_id="fixture-x",prediction_generated_at_utc=120,fixture_start_utc=300,
            home_team_id="h1",away_team_id="a1")
        self.assertFalse(assessment["eligible"])
        self.assertEqual(assessment["status"],"UNVERIFIED_NO_PLAYER_INPUTS")
        self.assertEqual(assessment["rejected"][0]["reason"],"EVIDENCE_CLOCK_MISSING")


class ProductionMarketSingletonTests(unittest.TestCase):
    def test_production_markets_receives_shared_access_instance(self):
        from hybrid_engine.production_markets import ProductionMarkets
        with tempfile.TemporaryDirectory() as folder:
            shared = object()
            with patch("hybrid_engine.provider_access.shared_provider_access", return_value=shared) as getter, \
                 patch("hybrid_engine.iddaa_bulletin.Bulletin"), \
                 patch("hybrid_engine.provider_bridge.ProviderBridge") as bridge:
                ProductionMarkets(folder)
            getter.assert_called_once_with()
            bridge.assert_called_once()
            self.assertIs(bridge.call_args.args[0], shared)
            self.assertEqual(bridge.call_args.kwargs, {"extended": True})


class SourceInventorySeparationTests(unittest.TestCase):
    def test_post_forecast_roster_and_market_receipts_do_not_claim_model_input_status(self):
        from verified_analysis import _source_inventory_summaries
        model_pins=[{"provider":"ESPN"}]
        all_pins=[{"provider":"ESPN"},{"provider":"THE_ODDS_API"},{"provider":"NBA_OFFICIAL_PDF"}]
        roster={"diagnostics":{"source_inventory":{"sources":["ESPN","NBA_OFFICIAL_PDF"]}}}
        market={"diagnostics":{"provider_sources":[{"source":"THE_ODDS_API"}]},"quotes":[]}
        evidence,model=_source_inventory_summaries(model_pins,all_pins,{},roster,market)
        self.assertEqual(model["sources"],["ESPN"])
        self.assertEqual(model["status"],"SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(evidence["sources"],["ESPN","THE_ODDS_API","NBA_OFFICIAL_PDF"])
        self.assertEqual(evidence["status"],"SOURCE_INVENTORY_ONLY")


class ImmutableRecordHashTests(unittest.TestCase):
    def test_commit_and_read_expose_hash_of_unchanged_payload(self):
        now = 1800000000
        with tempfile.TemporaryDirectory() as folder, patch("live_analysis_ledger.time.time", return_value=now):
            ledger = LiveAnalysisLedger(folder + "/isolated.sqlite")
            payload = dict(record_type="LIVE_PREMATCH_PREDICTION", evaluation_class="LIVE_RECORDED",
                actual=None, league="NBA", season="2026/2027", fixture_id="fixture-hash",
                fixture_start_utc=now+3600, home={"provider_id":"h"}, away={"provider_id":"a"},
                scope="REGULATION_ONLY", record_deadline_utc=now+3600, cutoff_utc=now,
                model_version="V1", model_digest="d"*64,
                prediction={"home":100.0,"away":99.0},
                input_clocks=[dict(observed_at_utc=now-20,ingested_at_utc=now-10)])
            saved, created = ledger.commit(payload)
            self.assertTrue(created)
            expected = digest(saved)
            reread = ledger.get("NBA", "fixture-hash", "d"*64)
            self.assertEqual(digest(reread), expected)


    def test_single_official_roster_source_stays_unconfirmed_and_never_becomes_candidate(self):
        pdf_url="https://official.nba.com/injury-report/test.pdf"
        class FakeReviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS",observed_at_utc=116,
                    official_pdf_clock_verified=True,official_extraction_status="PARSED_TABLE_ROWS",
                    official_parsed_rows=1,official_fixture_rows=1,
                    sources=[dict(url=pdf_url,body_sha256="b"*64,observed_at_utc=116)],
                    official_report=dict(source_url=pdf_url,report_timestamp_utc=105),
                    records=[dict(team_id="h1",player_id="p1",player_name="Player One",
                                  status="Out",source="NBA_OFFICIAL_PDF")])
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=300,
            prediction_generated_at_utc=110,model_digest="d"*64,
            home_team_id="h1",away_team_id="a1",
            home={"provider_id":"h1"},away={"provider_id":"a1"})
        packet=_collect_roster_evidence(target,FakeReviewer())
        self.assertEqual(packet["player_candidates"],[])
        self.assertEqual(packet["diagnostics"]["candidate_block_reason"],"SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(packet["pre_signals"][0]["source_status"],"SINGLE_SOURCE_UNCONFIRMED")
        self.assertFalse(packet["model_input"])

    def test_conflicting_independent_roster_sources_block_player_candidate(self):
        from hybrid_engine.current_roster import PREFIX
        pdf_url="https://official.nba.com/injury-report/test.pdf"
        class FakeReviewer:
            def review(self, context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS",observed_at_utc=116,
                    official_pdf_clock_verified=True,official_extraction_status="PARSED_TABLE_ROWS",
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",body_sha256="a"*64,observed_at_utc=115),
                             dict(url=pdf_url,body_sha256="b"*64,observed_at_utc=116)],
                    official_report=dict(source_url=pdf_url,report_timestamp_utc=105),
                    records=[dict(team_id="h1",player_id="p1",player_name="Player One",
                                  status="Out",source="ESPN",status_updated_at_utc=100),
                             dict(team_id="h1",player_id="p1",player_name="Player One",
                                  status="Available",source="NBA_OFFICIAL_PDF")])
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=300,
            prediction_generated_at_utc=110,model_digest="d"*64,
            home_team_id="h1",away_team_id="a1",
            home={"provider_id":"h1"},away={"provider_id":"a1"})
        packet=_collect_roster_evidence(target,FakeReviewer())
        self.assertEqual(packet["player_candidates"],[])
        self.assertEqual(packet["diagnostics"]["source_consensus"]["status"],"CONFLICT")
        self.assertEqual(packet["diagnostics"]["source_consensus"]["counts"]["CONFLICT"],1)

    def test_iddaa_is_used_as_market_fallback_when_provider_bridge_is_unavailable(self):
        now=1000
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            home_team_id="h1",away_team_id="a1",fixture_start_utc=5000,
            home={"provider_id":"h1","official_name":"Boston Celtics"},
            away={"provider_id":"a1","official_name":"Brooklyn Nets"})
        quote=dict(payload=dict(fixture_id="fixture-x",fixture_start_utc=5000,
            source_provider="IDDAA",period="FULL",market="TOTAL",line=220.5,
            bookmaker="İddaa",observed_at_utc=990,ingested_at_utc=995),
            sha256="e"*64)
        class FakeBulletin:
            def review(self,*args,**kwargs):
                return {"platform":"İddaa","fixture_id":"fixture-x"}
        class FailedBridge:
            def __init__(self,*args,**kwargs):pass
            def collect(self,*args,**kwargs):
                return {"status":"PROVIDER_KEY_UNAVAILABLE","source_pin":None}
        with (
            patch("verified_analysis.time.time",return_value=now),
            patch("hybrid_engine.provider_access.shared_provider_access",return_value=object()),
            patch("hybrid_engine.provider_bridge.ProviderBridge",FailedBridge),
            patch("hybrid_engine.production_markets.iddaa_quotes",return_value=[quote]),
        ):
            result=_collect_market_evidence(target,FakeBulletin())
        self.assertEqual(result["quotes"],[quote])
        self.assertEqual(result["status"],"VERIFIED_PREMATCH_QUOTES")
        self.assertEqual(result["diagnostics"]["source_summary"]["sources"],["IDDAA"])
        self.assertEqual(result["diagnostics"]["iddaa_status"],"IDDAA_QUOTES_VERIFIED")

    def test_telegram_analysis_exposes_model_vs_evidence_source_counts(self):
        payload=dict(league="NBA",home={"official_name":"Boston Celtics"},
            away={"official_name":"Brooklyn Nets"},fixture_start_utc=2000,
            created_at_utc=1000,prediction_generated_at_utc=990,
            prediction=dict(home=110.0,away=108.0,total=218.0,margin=2.0,home_handicap=-2.0,
                halves={"home":[55.0,55.0],"away":[54.0,54.0]},
                quarters={"home":[27.0,28.0,27.0,28.0],"away":[27.0,27.0,27.0,27.0]}),
            history={"home":{"n_games":10},"away":{"n_games":10}},
            provider="ESPN",model_version="V1",model_digest="a"*64,source_digest="b"*64,
            evidence_diagnostics=dict(
                model_sources=dict(status="SINGLE_SOURCE_UNCONFIRMED",source_count=1,
                    source_limit=16,sources=["ESPN"]),
                sources=dict(status="MULTI_SOURCE",source_count=4,source_limit=16,
                    sources=["ESPN","NBA_OFFICIAL_PDF","IDDAA","THE_ODDS_API"]),
                roster=dict(outcome="COMPLETED",
                    source_inventory=dict(source_count=2,sources=["ESPN","NBA_OFFICIAL_PDF"]),
                    official_stage="INDEX_DISCOVERY",official_code="NO_RECENT_PUBLISHED_REPORT",
                    official_parsed_rows=0,official_fixture_rows=0,official_pdf_clock_verified=False,
                    latest_report_verified=False,
                    source_consensus=dict(status="CONFLICT",source_count=2,
                        counts={"CONSENSUS":0,"CONFLICT":1,"SINGLE_SOURCE_UNCONFIRMED":0})),
                rotation=dict(outcome="NOT_RUN_NO_CANDIDATES",source_consensus_status="CONFLICT",
                    independent_source_count=2,candidates_before=0,candidates_after=0,required_games=6),
                market=dict(outcome="VERIFIED",accepted=2,rejected=0,status="VERIFIED_PREMATCH_QUOTES",
                    iddaa_status="IDDAA_QUOTES_VERIFIED",
                    source_summary=dict(status="MULTI_SOURCE_QUOTES",source_count=2,sources=["IDDAA","THE_ODDS_API"]))))
        rendered=render_analysis(payload)
        self.assertIn("MODEL / KAYNAK: SINGLE_SOURCE_UNCONFIRMED",rendered)
        self.assertIn("ÇOK KAYNAKLI KANIT HAVUZU: MULTI_SOURCE",rendered)
        self.assertIn("CONFLICT",rendered)
        self.assertIn("MULTI_SOURCE_QUOTES",rendered)
        self.assertIn("NBA RESMÎ PDF: aşama INDEX_DISCOVERY",rendered)
        self.assertIn("NO_RECENT_PUBLISHED_REPORT",rendered)
        self.assertIn("saat doğrulandı HAYIR",rendered)

    def test_report_separates_raw_historical_periods_from_rest_adjusted_projection(self):
        from verified_analysis import render_analysis
        rows=[dict(period=f'{q}Q',home_expected=27.0,away_expected=26.0,expected_margin=1.0,
                   signal_to_noise=0.173,margin_variance=80.62 if q==1 else 54.12)
              for q in range(1,5)]
        payload=dict(league='NBA',home={'official_name':'Boston Celtics'},away={'official_name':'Brooklyn Nets'},
            fixture_start_utc=2000,created_at_utc=1000,prediction_generated_at_utc=990,
            prediction=dict(home=110.0,away=108.0,total=218.0,margin=2.0,home_handicap=-2.0,
                halves={'home':[55.0,55.0],'away':[54.0,54.0]},
                quarters={'home':[27.0,28.0,27.0,28.0],'away':[27.0,27.0,27.0,27.0]},
                multilayer=dict(historical_profile=dict(clearest_period='2Q',riskiest_period='3Q',
                    first_half_confidence='LOW',matchup=rows,clearest_period_candidates=['1Q','2Q'],
                    clearest_period_tie_break='ROUNDED_SNR_THEN_LOWEST_VARIANCE_THEN_EARLIEST_PERIOD'),
                    injury_rotation={s:dict(raw_quarters=[27.0]*4,adjusted_quarters=[27.0]*4,
                        status='UNVERIFIED_NO_PLAYER_INPUTS',reasons=['kanıt yok']) for s in ('home','away')},
                    covariance_simulation=dict(simulations=10000,covariance_assumption='historical',
                        home_quarters=[27.0]*4,away_quarters=[27.0]*4,home_1h=54.0,away_1h=54.0,
                        home_2h=54.0,away_2h=54.0,cumulative_margin=[0.0]*4,scenario_counts={}),
                    market_decision=dict(market_status='NO_DATA',decision='ABSTAIN'),
                    rest_adjustment=dict(home=dict(rest_days=0,b2b=True,score_delta=-0.4,
                        status='SHRUNK_HISTORICAL_ASSOCIATION_NOT_CAUSAL',timezone='America/New_York'),
                        away=dict(rest_days=2,b2b=False,score_delta=0.2,
                        status='SHRUNK_HISTORICAL_ASSOCIATION_NOT_CAUSAL',timezone='America/New_York')))),
            history={'home':{'n_games':10},'away':{'n_games':10}},provider='ESPN',model_version='V1',
            model_digest='a'*64,source_digest='b'*64)
        rendered=render_analysis(payload)
        self.assertIn('HAM TARİHSEL EŞLEŞME: son 10 maçın eşleşme matrisi',rendered)
        self.assertIn('PERİYOT PROJEKSİYONU dinlenme düzeltmesi Ev',rendered)
        self.assertIn('skor Δ -0.40',rendered)
        self.assertIn('ROUNDED_SNR_THEN_LOWEST_VARIANCE_THEN_EARLIEST_PERIOD',rendered)

    def test_iddaa_fixture_conflict_is_visible_and_does_not_suppress_other_market_adapter(self):
        now=1000
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            home_team_id="h1",away_team_id="a1",fixture_start_utc=5000,
            home={"provider_id":"h1","official_name":"Boston Celtics"},
            away={"provider_id":"a1","official_name":"Brooklyn Nets"})
        class FakeBulletin:
            def review(self,*args,**kwargs):return {"platform":"İddaa"}
        class FailedBridge:
            def __init__(self,*args,**kwargs):pass
            def collect(self,*args,**kwargs):return {"status":"PROVIDER_KEY_UNAVAILABLE","source_pin":None}
        with (
            patch("verified_analysis.time.time",return_value=now),
            patch("hybrid_engine.provider_access.shared_provider_access",return_value=object()),
            patch("hybrid_engine.provider_bridge.ProviderBridge",FailedBridge),
            patch("hybrid_engine.production_markets.iddaa_quotes",
                  side_effect=ValueError("IDDAA_FIXTURE_BINDING")),
        ):
            result=_collect_market_evidence(target,FakeBulletin())
        self.assertEqual(result["quotes"],[])
        self.assertEqual(result["diagnostics"]["iddaa_status"],"CONFLICT")
        self.assertEqual(result["status"],"PROVIDER_KEY_UNAVAILABLE")

    def test_unverified_official_pdf_does_not_vote_in_cross_source_consensus(self):
        from hybrid_engine.current_roster import PREFIX
        pdf_url="https://official.nba.com/injury-report/test.pdf"
        class FakeReviewer:
            def review(self,context):
                return dict(status="CURRENT_SOURCE_OBSERVATIONS",observed_at_utc=116,
                    official_pdf_clock_verified=False,official_extraction_status="CLOCK_UNVERIFIED",
                    sources=[dict(url=PREFIX+"summary?event=fixture-provider",body_sha256="a"*64,observed_at_utc=115),
                             dict(url=pdf_url,body_sha256="b"*64,observed_at_utc=116)],
                    official_report=dict(source_url=pdf_url,report_timestamp_utc=105),
                    records=[dict(team_id="h1",player_id="p1",player_name="Player One",
                                  status="Out",source="ESPN",status_updated_at_utc=100),
                             dict(team_id="h1",player_id="p1",player_name="Player One",
                                  status="Available",source="NBA_OFFICIAL_PDF")])
        target=dict(league="NBA",season="2026/2027",fixture_id="fixture-x",
            provider_fixture_ids=["fixture-provider"],fixture_start_utc=300,
            prediction_generated_at_utc=110,model_digest="d"*64,
            home_team_id="h1",away_team_id="a1",
            home={"provider_id":"h1"},away={"provider_id":"a1"})
        packet=_collect_roster_evidence(target,FakeReviewer())
        self.assertEqual(packet["player_candidates"],[])
        self.assertEqual(packet["diagnostics"]["source_consensus"]["status"],"SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(packet["diagnostics"]["source_consensus"]["counts"]["CONFLICT"],0)


class ImmutableEvidenceSnapshotTests(unittest.TestCase):
    def test_market_and_roster_evidence_are_frozen_with_first_forecast(self):
        import sqlite3
        from unittest.mock import patch
        from tests.test_release_integration import live_payload
        from tests.test_season_archive_audit import NOW
        payload=live_payload()
        payload.update(
            market_snapshot=[{"payload":{"fixture_id":"CANONICAL","observed_at_utc":NOW-1,
                "settlement_scope":"UNKNOWN","closing_time_verified":False},"sha256":"market-pin"}],
            roster_evidence={"status":"CURRENT_SOURCE_OBSERVATIONS","records":[{"player_id":"p1","status":"OUT"}],
                "diagnostics":{"outcome":"COMPLETED","candidate_block_reason":"NO_VERIFIED_OFFICIAL_OUT_DOUBTFUL_PLAYER_IDS"}},
            evidence_diagnostics={"model_sources":{"status":"SINGLE_SOURCE_UNCONFIRMED","sources":["ESPN"]},
                "sources":{"status":"MULTI_SOURCE","sources":["ESPN","NBA_OFFICIAL_PDF"]}})
        with tempfile.TemporaryDirectory() as root:
            path=f"{root}/ledger.sqlite";ledger=LiveAnalysisLedger(path)
            with patch("time.time",return_value=NOW):
                saved,created=ledger.commit(payload)
                self.assertTrue(created)
                payload["market_snapshot"].clear();payload["roster_evidence"]["records"].clear()
                replay=ledger.get("NBA","CANONICAL",saved["model_digest"])
            self.assertEqual(replay["market_snapshot"][0]["payload"]["settlement_scope"],"UNKNOWN")
            self.assertEqual(replay["roster_evidence"]["records"][0]["player_id"],"p1")
            self.assertEqual(replay["evidence_diagnostics"]["model_sources"]["status"],"SINGLE_SOURCE_UNCONFIRMED")
            with sqlite3.connect(path) as db:
                with self.assertRaisesRegex(sqlite3.IntegrityError,"IMMUTABLE_LIVE_SNAPSHOT"):
                    db.execute("UPDATE live_analysis_snapshots SET payload='{}'")


if __name__ == "__main__":
    unittest.main()


class CachedEspnMarketEndToEndTests(unittest.TestCase):
    def test_market_collection_passes_only_cached_receipt_through_admission(self):
        from core.team_identity import digest
        now = 1000
        target = dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_ids=["provider-x"], home_team_id="h1", away_team_id="a1",
            fixture_start_utc=5000, home={"provider_id":"h1"}, away={"provider_id":"a1"},
            model_version="V1", model_digest="d"*64, input_clocks=[])
        document = {"events":[]}
        url = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261214"
        receipt = dict(provider="ESPN", status="DOCUMENT_RECEIVED", http_status=200,
            source_url=url, document=document, document_sha256=digest(document),
            observed_at_utc=990, ingested_at_utc=995)
        payload = dict(league="NBA", season="2026/2027", fixture_id="fixture-x",
            provider_fixture_id="provider-x", fixture_start_utc=5000, home_team_id="h1",
            away_team_id="a1", bookmaker_id="book-1", bookmaker="Observed book",
            market="TOTAL", line=220.5, observed_at_utc=990, ingested_at_utc=995,
            source_url=url, settlement_scope="UNKNOWN", closing_time_verified=False)
        quote = dict(payload=payload, sha256=digest(payload))

        class FakeBridge:
            def __init__(self, access, directory, *, extended=False):
                pass
            def collect(self, context, *, finalize_prediction_clock=False):
                return dict(source_pin=None, prediction_utc=now, status="AUTHENTICATION_FAILED",
                    providers={"THE_ODDS_API":{"status":"AUTHENTICATION_FAILED",
                        "error_codes":["AUTHENTICATION_FAILED"],"http_status":401}})

        with (
            patch("hybrid_engine.provider_access.shared_provider_access", return_value=object()),
            patch("hybrid_engine.provider_bridge.ProviderBridge", FakeBridge),
            patch("hybrid_engine.observed_markets.observe_espn",
                  return_value={"quotes":[dict(payload=payload, sha256=digest(payload))]}),
            patch("verified_analysis.time.time", return_value=now),
        ):
            result = _collect_market_evidence(target, espn_receipts=[receipt])

        self.assertEqual(result["status"], "VERIFIED_PREMATCH_QUOTES")
        self.assertEqual(len(result["quotes"]), 1)
        self.assertEqual(result["quotes"][0]["payload"]["source_provider"], "ESPN")
        self.assertEqual(result["quotes"][0]["payload"]["settlement_scope"], "UNKNOWN")
        self.assertFalse(result["quotes"][0]["payload"]["closing_time_verified"])
        self.assertEqual(result["diagnostics"]["provider_failures"][0]["http_status"], 401)
        self.assertEqual(result["diagnostics"]["espn_market_quote_count"], 1)


class PredictionIdentityIntegrityTests(unittest.TestCase):
    def _payload_with_identity(self):
        from tests.test_release_integration import live_payload
        payload = live_payload()
        payload["prediction_identity"] = dict(
            prediction_engine="VERIFIED_ANALYSIS_PROJECT_SCORES",
            model_id=None,
            model_version=payload["model_version"],
            model_digest=payload["model_digest"],
            identity_status="IDENTITY_UNVERIFIED",
            identity_reason="STABLE_MODEL_ID_NOT_DEFINED",
        )
        payload["v341_publication_status"] = "NOT_READY"
        return payload

    def test_ledger_rejects_identity_conflict_for_existing_idempotency_key(self):
        from tests.test_season_archive_audit import NOW
        payload = self._payload_with_identity()
        with tempfile.TemporaryDirectory() as folder, patch("live_analysis_ledger.time.time", return_value=NOW):
            from identity_guarded_ledger import IdentityGuardedLiveAnalysisLedger
            ledger = IdentityGuardedLiveAnalysisLedger(folder + "/identity.sqlite")
            saved, created = ledger.commit(payload)
            self.assertTrue(created)
            conflicting = dict(payload)
            conflicting["prediction_identity"] = dict(
                payload["prediction_identity"],
                prediction_engine="UNVERIFIED_DIFFERENT_ENGINE",
            )
            with self.assertRaisesRegex(ValueError, "LIVE_SNAPSHOT_IDENTITY_CONFLICT"):
                ledger.commit(conflicting)
            self.assertEqual(ledger.get(saved["league"], saved["fixture_id"], saved["model_digest"]),
                             saved)

    def test_telegram_timeline_rejects_changed_full_snapshot(self):
        from types import SimpleNamespace
        from tests.test_season_archive_audit import NOW
        from telegram_delivery import timeline
        payload = self._payload_with_identity()
        with tempfile.TemporaryDirectory() as folder, patch("live_analysis_ledger.time.time", return_value=NOW):
            ledger = LiveAnalysisLedger(folder + "/timeline.sqlite")
            saved, _ = ledger.commit(payload)
            valid = timeline({"snapshot": saved}, SimpleNamespace(ledger=ledger), NOW + 1)
            self.assertEqual(valid["snapshot_sha256"], digest(saved))
            changed = dict(saved)
            changed["prediction"] = dict(saved["prediction"], home=saved["prediction"]["home"] + 1)
            with self.assertRaisesRegex(ValueError, "TIMELINE_FULL_SNAPSHOT_MISMATCH"):
                timeline({"snapshot": changed}, SimpleNamespace(ledger=ledger), NOW + 1)

    def test_v341_publication_gate_fails_closed_without_independent_verifier(self):
        from verified_analysis import _prediction_identity, _v341_publication_status
        self.assertEqual(_v341_publication_status({"model_status": "NOT_READY"}), "NOT_READY")
        self.assertEqual(
            _v341_publication_status({"model_status": "READY_FOR_V341_MODEL_VALIDATION"}),
            "READY_FOR_V341_MODEL_VALIDATION",
        )
        self.assertEqual(_v341_publication_status({"model_status": "UNKNOWN"}), "ABSTAIN")
        self.assertEqual(
            _v341_publication_status({
                "model_status": "READY",
                "model_validation_status": "VERIFIED",
                "model_validation_receipt_sha256": "a" * 64,
            }),
            "ABSTAIN",
        )
        identity = _prediction_identity()
        self.assertEqual(identity["prediction_engine"], "VERIFIED_ANALYSIS_PROJECT_SCORES")
        self.assertTrue(identity["model_id"].startswith("VERIFIED_ANALYSIS_PROJECT_SCORES:FAZ13_SCORE_MATCHUP_PERIODS_V1_MULTILAYER:"))
        self.assertEqual(identity["model_id"].rsplit(":", 1)[-1], identity["model_digest"][:16])
        self.assertEqual(identity["identity_status"], "IDENTITY_VERIFIED")
        self.assertEqual(identity["identity_reason"], "DETERMINISTIC_PIPELINE_CODE_FINGERPRINT")

    def test_v341_ready_is_rejected_until_independent_verifier_exists(self):
        from research_record_store import validate_record, LIVE_PREMATCH_PREDICTION
        from tests.test_release_integration import live_payload
        from tests.test_season_archive_audit import NOW
        payload = live_payload()
        payload["v341_publication_status"] = "READY"
        payload["v341_evidence"] = {
            "model_status": "READY",
            "model_validation_status": "VERIFIED",
            "model_validation_receipt_sha256": "a" * 64,
        }
        with self.assertRaisesRegex(ValueError, "V341_READY_VERIFIER_UNAVAILABLE"):
            validate_record(LIVE_PREMATCH_PREDICTION, payload, NOW)
