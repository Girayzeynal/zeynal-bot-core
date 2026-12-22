"""Public EuroLeague editorial+club adapters, zero real network in CI.

PTB integration uses the actual six-button callback handler and a synthetic
Telegram HTTP Bot API double. This is NOT delivery to a real Telegram account.
"""
import hashlib
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from hybrid_engine.europe_injury_public_sources import (
    PublicEuroInjuryNewsHub, probe,render,sources_for,request,VERSION)
from tests.test_europe_roster_evidence_wiring import CTX,EuropeanRosterAdapterTests,TIME
from hybrid_engine.europe_data import collect_iddaa_market_quotes

HTML=b"<html><head><title>EuroLeague Injury &amp; Roster</title></head><body>Report</body></html>"
ROBOTS=b"User-agent: *\nAllow: /\n"


def fake_http(url,*,mime,limit):
    if url.endswith("/robots.txt"):
        return dict(status="RECEIVED",body=ROBOTS)
    return dict(status="RECEIVED",body=HTML)


class SourceHubUnitTests(unittest.TestCase):
    def test_three_editorial_adapters_and_exact_club_indexes(self):
        rows=sources_for(CTX)
        self.assertEqual([r["name"] for r in rows[:3]],
                         ["BASKETBALL_SPHERE","EUROHOOPS","BASKETLOGY"])
        self.assertGreaterEqual(len(rows),3)
        self.assertLessEqual(len(rows),5)
        self.assertEqual(len([r for r in rows if r["kind"]=="OFFICIAL_CLUB_INDEX"]),len(rows)-3)
        self.assertEqual(sources_for(dict(CTX,league="EUROCUP")),[])

    def test_structured_editorial_table_is_only_an_unverified_candidate(self):
        page=b"""<html><title>Injury report</title>
        <table><tr><th>Player</th><th>Team</th><th>Status</th></tr>
        <tr><td>Rolands Smits</td><td>Baskonia</td><td>Out</td></tr>
        <tr><td>Rolands Smits</td><td>Baskonia</td><td>Cleared</td></tr>
        <tr><td>Iffe Lundberg</td><td>Maccabi</td><td>Doubtful</td></tr></table>
        <a href="/en/injuries/euroleague/absences/">EuroLeague injury update</a>
        <a href="https://evil.example/injuries/">Injury report</a></html>"""
        def getter(url,**kwargs):
            if url.endswith("/robots.txt"):
                return dict(status="RECEIVED",body=ROBOTS)
            return dict(status="RECEIVED",body=page)
        src=sources_for(CTX)[0]
        row=probe(src,requester=getter,now=TIME+60)
        self.assertEqual(row["candidate_count"],1)
        c=row["unverified_player_candidates"][0]
        self.assertEqual(c["source_reported_status"],"DOUBTFUL_SITE_REPORTED")
        self.assertEqual(c["player_text"],"Iffe Lundberg")
        self.assertIsNone(c["official_player_id"])
        self.assertFalse(c["match_availability_verified"])
        self.assertFalse(c["model_input"])
        self.assertEqual(len(row["unverified_injury_article_links"]),1)
        self.assertIn("basketballsphere.com",row["unverified_injury_article_links"][0]["url"])
        self.assertIn("GENEL LİG ADAYI",render(dict(sources=[row])))
        self.assertNotIn("Rolands Smits",render(dict(sources=[row])))

    def test_robots_and_html_receipt_is_sha_bound_but_never_a_player_status(self):
        spec=sources_for(CTX)[0]
        calls=[]
        def getter(url,**kwargs):
            calls.append(url)
            return fake_http(url,**kwargs)
        row=probe(spec,requester=getter,now=TIME+60)
        self.assertEqual(row["status"],"SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY")
        self.assertEqual(row["document_sha256"],hashlib.sha256(HTML).hexdigest())
        self.assertEqual(row["title"],"EuroLeague Injury & Roster")
        self.assertFalse(row["player_status_verified"])
        self.assertFalse(row["model_input"])
        self.assertFalse(row["source_publication_clock_verified"])
        self.assertEqual(len(calls),2)

    def test_403_or_429_or_robots_disallow_cannot_be_bypassed(self):
        spec=sources_for(CTX)[0]
        for outcome in ({"status":"SOURCE_HTTP_NOT_200","http_status":403},
                        {"status":"SOURCE_RATE_LIMITED","http_status":429}):
            calls=[]
            def getter(url,**kwargs):
                calls.append(url)
                return outcome
            r=probe(spec,requester=getter,now=TIME)
            self.assertEqual(r["status"],"SOURCE_ROBOTS_UNAVAILABLE")
            self.assertEqual(len(calls),1)
        calls=[]
        def denied(url,**kwargs):
            calls.append(url)
            if url.endswith("robots.txt"):
                return dict(status="RECEIVED",body=b"User-agent: *\nDisallow: /\n")
            raise AssertionError("ROBOTS_DISALLOW_MUST_NOT_FETCH_HTML")
        self.assertEqual(probe(spec,requester=denied,now=TIME)["status"],"SOURCE_ROBOTS_DISALLOW")
        self.assertEqual(len(calls),1)

    def test_config_disabled_and_post_tipoff_make_zero_network_requests(self):
        calls=[]
        def getter(url,**kwargs):
            calls.append(url)
            return fake_http(url,**kwargs)
        disabled=PublicEuroInjuryNewsHub(clock=lambda:TIME+10,requester=getter,enabled=False)
        self.assertEqual(disabled.review(CTX)["status"],"PUBLIC_NEWS_HUB_DISABLED")
        active=PublicEuroInjuryNewsHub(clock=lambda:CTX["fixture_start_utc"],requester=getter,enabled=True)
        self.assertEqual(active.review(CTX)["status"],"POST_TIPOFF_NO_NEW_NEWS")
        self.assertEqual(calls,[])

    def test_single_editorial_source_failure_keeps_other_registered_sources_active(self):
        specs=sources_for(CTX)
        failed_url=specs[0]["url"]
        parsed=urlsplit(failed_url);failed_robots=f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        calls=[]
        def partial(url,**kwargs):
            calls.append(url)
            if url==failed_robots:
                return dict(status="SOURCE_RATE_LIMITED",http_status=429)
            return fake_http(url,**kwargs)
        hub=PublicEuroInjuryNewsHub(clock=lambda:TIME+60,requester=partial,enabled=True)
        result=hub.review(CTX)
        self.assertEqual(result["status"],"PUBLIC_NEWS_SOURCES_REVIEWED_CANDIDATES_ONLY")
        self.assertEqual(len(result["sources"]),len(specs))
        self.assertEqual(result["sources"][0]["status"],"SOURCE_ROBOTS_UNAVAILABLE")
        self.assertTrue(any(row["status"]=="SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY"
                            for row in result["sources"][1:]))
        self.assertFalse(result["player_status_verified"])
        self.assertFalse(result["model_input"])

    def test_live_optin_hub_uses_robots_and_cache_without_player_promotion(self):
        calls=[]
        def getter(url,**kwargs):
            calls.append(url)
            return fake_http(url,**kwargs)
        hub=PublicEuroInjuryNewsHub(clock=lambda:TIME+60,requester=getter,enabled=True)
        before=hub.public_status()
        self.assertEqual(before["last_statuses"],[])
        self.assertEqual(before["maximum_sources"],5)
        self.assertEqual(before["official_club_index_slots"],2)
        self.assertFalse(before["model_input"])
        r=hub.review(CTX)
        self.assertEqual(r["status"],"PUBLIC_NEWS_SOURCES_REVIEWED_CANDIDATES_ONLY")
        self.assertEqual(r["verified_player_records"],[])
        self.assertFalse(r["player_status_verified"])
        self.assertFalse(r["model_input"])
        self.assertTrue(all(x["status"]=="SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY" for x in r["sources"]))
        self.assertIn("X/kulüp sosyal medya",render(r))
        count=len(calls)
        self.assertEqual(hub.review(CTX),r)
        self.assertEqual(len(calls),count)
        self.assertEqual(len(hub.public_status()["last_statuses"]),len(r["sources"]))

    def test_existing_roster_admission_remains_separate(self):
        helper=EuropeanRosterAdapterTests("runTest")
        helper.setUp()
        try:
            hub=PublicEuroInjuryNewsHub(clock=lambda:TIME+60,requester=fake_http,enabled=True)
            reviewer=helper.reviewer({})
            reviewer.public_news_hub=hub
            with patch("hybrid_engine.europe_data.time.monotonic",return_value=100.0):
                body,details=reviewer.roster(CTX)
            self.assertIn("BASKETBALL_SPHERE",body)
            self.assertIn("EUROHOOPS",body)
            self.assertIn("BASKETLOGY",body)
            self.assertEqual(details["verified_player_records"],[])
            self.assertFalse(details["public_news_model_input"])
            # Three editorial indexes plus the one selected, independently
            # observed EuroLeague club pilot page. Capacity is not coverage.
            self.assertEqual(details["public_news_source_inventory"]["source_count"],4)
            self.assertEqual(details["public_news_source_inventory"]["status"],"SOURCE_INVENTORY_ONLY")
            self.assertFalse(details["forecast_changed"])
        finally:
            helper.doCleanups()

    def test_europe_iddaa_market_source_is_fixture_bound_and_clock_checked(self):
        quote=dict(payload=dict(fixture_id=CTX["fixture_id"],
            fixture_start_utc=CTX["fixture_start_utc"],source_provider="IDDAA",
            period="FULL",market="TOTAL",line=160.5,observed_at_utc=TIME+10,
            ingested_at_utc=TIME+20),sha256="f"*64)
        class Bulletin:
            def __init__(self):self.context=None
            def review(self,league,ctx,**kwargs):
                self.context=(league,ctx,kwargs)
                return {"platform":"İddaa","fixture_id":CTX["fixture_id"]}
        bulletin=Bulletin();captured={}
        def parse_iddaa(record,ctx,target,now):
            captured["target"]=target
            return [quote]
        with patch("hybrid_engine.production_markets.iddaa_quotes",side_effect=parse_iddaa):
            rows,status=collect_iddaa_market_quotes(bulletin,CTX,TIME+30)
        self.assertEqual(status,"IDDAA_QUOTES_VERIFIED")
        self.assertEqual(rows,[quote])
        self.assertEqual(bulletin.context[0],"EUROLEAGUE")
        self.assertEqual(captured["target"]["home_team_id"],"ZAL")
        self.assertEqual(captured["target"]["away_team_id"],"PAN")
        self.assertTrue(bulletin.context[2]["return_observation"])

    def test_europe_iddaa_fixture_conflict_is_reported_and_rejected(self):
        class Bulletin:
            def review(self,*args,**kwargs):return {"platform":"İddaa"}
        with patch("hybrid_engine.production_markets.iddaa_quotes",
                   side_effect=ValueError("IDDAA_FIXTURE_BINDING")):
            rows,status=collect_iddaa_market_quotes(Bulletin(),CTX,TIME+30)
        self.assertEqual(rows,[])
        self.assertEqual(status,"CONFLICT")


    def test_europe_iddaa_transport_failure_codes_are_preserved(self):
        for status,code in ((401,"IDDAA_HTTP_401_AUTHENTICATION_FAILED"),
                            (403,"IDDAA_HTTP_403_ACCESS_DENIED"),
                            (429,"IDDAA_HTTP_429_RATE_LIMITED")):
            class Bulletin:
                last_failure={"code":code,"http_status":status}
                def review(self,*args,**kwargs):return "İddaa · Kaynak alınamadı."
            rows,result=collect_iddaa_market_quotes(Bulletin(),CTX,TIME+30)
            self.assertEqual(rows,[])
            self.assertEqual(result,code)

    def test_europe_iddaa_text_outcomes_remain_distinct(self):
        cases=(
            ("İddaa · Aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi.",
             "IDDAA_NO_EXACT_FIXTURE"),
            ("İddaa · Kaynak beklemede. Daha sonra tekrar deneyin.",
             "IDDAA_COOLDOWN_OR_BUSY"),
        )
        for message,expected in cases:
            class Bulletin:
                last_failure=None
                def review(self,*args,**kwargs):return message
            rows,result=collect_iddaa_market_quotes(Bulletin(),CTX,TIME+30)
            self.assertEqual(rows,[])
            self.assertEqual(result,expected)

    def test_europe_iddaa_status_is_always_rendered_safely(self):
        from hybrid_engine.europe_data import render_iddaa_market_status
        for status,expected in (
            ("IDDAA_HTTP_401_AUTHENTICATION_FAILED","HTTP 401"),
            ("IDDAA_HTTP_403_ACCESS_DENIED","HTTP 403"),
            ("IDDAA_HTTP_429_RATE_LIMITED","HTTP 429"),
            ("IDDAA_NO_EXACT_FIXTURE","tekil maç bulunamadı"),
            ("IDDAA_COOLDOWN_OR_BUSY","bekleme/yoğunluk"),
            ("CONFLICT","kimliği çelişti"),
        ):
            rendered=render_iddaa_market_status(status)
            self.assertIn(status,rendered)
            self.assertIn(expected,rendered)
        self.assertNotIn("<script>",render_iddaa_market_status("<script>"))
        self.assertIn("IDDAA_SCHEMA_DRIFT",render_iddaa_market_status("IDDAA_SCHEMA_DRIFT"))



if __name__=="__main__":
    unittest.main()
