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


if __name__=="__main__":unittest.main()
