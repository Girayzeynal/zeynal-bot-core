"""Pure offline audit sidecar tests; no source traffic or native archive changes."""
import json
from pathlib import Path
import tempfile
import unittest

from core.team_identity import digest
from hybrid_engine.auto_audit_replay import choose, code, scan_latest, secondary


class NativeReplayAuditTests(unittest.TestCase):
    def test_rotation_selection(self):
        now=18000
        rows=[dict(fixture_id=str(i),fixture_start_utc=now+(i-5)*600,
                   actual=[100,101] if i<5 else None) for i in range(10)]
        selected=choose(rows,now)
        self.assertEqual(len(selected),2)
        self.assertIsNone(selected[0]["actual"])
        self.assertIsNotNone(selected[1]["actual"])
        self.assertNotEqual(choose(rows,now+1800)[0]["fixture_id"],selected[0]["fixture_id"])

    def test_scan_continues_past_unrelated(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for i in range(1002):
                p=dict(fixture_id="unrelated" if i<1001 else "target",stamp=i+1)
                (root/("review-%04d.json"%i)).write_text(json.dumps(dict(payload=p,sha256=digest(p))))
            latest,stats=scan_latest(root,[root],"review-*.json",{"target"},
                lambda p:p["fixture_id"],lambda p:p["stamp"])
            self.assertTrue(stats["complete"])
            self.assertEqual(stats["scanned"],1002)
            self.assertEqual(latest["target"][0],1002)

    def test_partial_scan_and_corrupt_pin(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);p=dict(fixture_id="target",stamp=1)
            (root/"review-1.json").write_text(json.dumps(dict(payload=p,sha256="wrong")))
            (root/"review-2.json").write_text(json.dumps(dict(payload=p,sha256=digest(p))))
            latest,stats=scan_latest(root,[root],"review-*.json",{"target"},
                lambda p:p["fixture_id"],lambda p:p["stamp"])
            self.assertEqual(stats["rejected"],1)
            self.assertEqual(latest["target"][0],1)
            _,stats=scan_latest(root,[root],"review-*.json",{"target"},
                lambda p:p["fixture_id"],lambda p:p["stamp"],limit=1)
            self.assertFalse(stats["complete"])

    def test_unknown_text_never_exported(self):
        self.assertEqual(code("SECRET_TOKEN_EXAMPLE"),"OTHER_OR_UNRECOGNIZED")
        self.assertEqual(code("SEASON_ERROR_REPORTED"),"SEASON_ERROR_REPORTED")

    def test_provider_classification_redacts_raw(self):
        class Fake:
            def read_receipt(self,p):
                return {"document":{"errors":{"season":"free plan season SECRET"}}}
        row={"format":"ISOLATED_PROVIDER_REVIEW_V1","providers":{"API_BASKETBALL":{
            "status":"PROVIDER_REPORTED_ERROR","operation":"FIXTURE_QUERY",
            "source_pin":"x","error_codes":["PLAN_OR_SUBSCRIPTION_RESTRICTION_REPORTED","SEASON_ERROR_REPORTED"]}}}
        sha=digest(row)
        out=secondary((123,sha,Path("provider-"+sha+".json"),row),Fake())
        self.assertTrue(out["error_classification_matched"])
        self.assertNotIn("SECRET",json.dumps(out))


class RuntimeIntegrationTests(unittest.TestCase):
    def test_large_native_roster_archive(self):
        from hybrid_engine.current_roster import inspect_review
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for i in range(1002):
                p=dict(provider_fixture_ids=["401910068" if i==1001 else "1"],
                       observed_at_utc=i+1,records=[],sources=[])
                sha=digest(p)
                (root/("review-"+sha+".json")).write_text(json.dumps(dict(payload=p,sha256=sha)))
            result=inspect_review(root,"401910068")
            self.assertEqual(result["status"],"READ_ONLY_ARCHIVED_ROSTER_DIAGNOSTIC")
            self.assertEqual(result["scan"]["scanned"],1002)
            self.assertEqual(result["observed_at_utc"],1002)


class RosterRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_wakes_worker_only_for_new_minutes(self):
        from hybrid_engine.auto_nba_evidence import refresh_for_context
        from hybrid_engine.current_roster import context_for
        snapshot=dict(league="NBA",season="2026/2027",fixture_id="a"*64,
            provider_fixture_ids=["401910068"],fixture_start_utc=2000,
            prediction_generated_at_utc=1000,model_digest="b"*64,
            home=dict(provider_id="1",official_name="Home"),
            away=dict(provider_id="2",official_name="Away"))
        ctx=context_for(snapshot)
        config=dict(reviewer=None,assets=None,directory=None)
        calls=[]
        class Worker:
            def request_fixture(self,snapshot,source_changed=False):
                calls.append((snapshot["fixture_id"],source_changed))
        async def collector(*args):
            return dict(forecast_changed=False,production_changed=False,
                        minutes_new_record=True,player_input_status="PROSPECTIVE_MINUTES_ARCHIVED")
        await refresh_for_context(ctx,None,config,Worker(),loader=lambda *a:snapshot,collector=collector)
        self.assertEqual(calls,[("a"*64,True)])
        wrong=dict(ctx,original_snapshot_sha256="c"*64)
        with self.assertRaisesRegex(ValueError,"ROSTER_REVIEW_CONTEXT_CONFLICT"):
            await refresh_for_context(wrong,None,config,Worker(),loader=lambda *a:snapshot,collector=collector)
        self.assertEqual(len(calls),1)


class NativeMarketCoverageTests(unittest.TestCase):
    def test_canonical_team_totals_all_periods(self):
        from hybrid_engine.auto_audit_replay import native_quote_counts
        quotes=[dict(period=p,market=k) for p in ("FULL","1H","2H","1Q","2Q","3Q","4Q")
                for k in ("HOME","AWAY","TOTAL","HOME_HANDICAP","WINNER")]
        quotes.extend([dict(period="BAD",market="HOME"),dict(period="FULL",market="HOME_TOTAL")])
        counts=native_quote_counts([dict(payload=dict(quotes=quotes))])
        self.assertEqual(len(counts),35)
        self.assertEqual(sum(counts.values()),35)
        self.assertEqual(counts["4Q/AWAY"],1)


if __name__=="__main__":unittest.main()
