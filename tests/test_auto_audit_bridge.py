"""Offline checks: no provider traffic, no credentials, no GitHub writes."""
import base64
import json
import tempfile
import unittest
from pathlib import Path

from hybrid_engine.auto_audit_bridge import VAULT, Vault, encode, read_token, save_local, summarize


class FakeVault(Vault):
    def __init__(self, private=True):
        self.is_private=private
        self.value=None
        self.writes=0
    def call(self, method, suffix="", value=None):
        if suffix=="":
            return dict(full_name=VAULT, private=self.is_private,
                        visibility="private" if self.is_private else "public", default_branch="main")
        if method=="GET":
            return self.value
        self.writes+=1
        self.value=dict(sha="a"*40,content=value["content"])
        return {}


class AutoAuditTests(unittest.TestCase):
    def test_allowlist_removes_arbitrary_text(self):
        r=dict(fixture_id="b"*64, model_digest="c"*64, snapshot_sha256="d"*64,
               prediction=[100,110],actual=[90,101],fixture_start_utc=100,
               provider_fixture_ids=["401910061","SECRET"],home="SECRET",
               raw_body="SECRET",winner=[.3,.1,.6])
        value=summarize(dict(status="VERIFIED_LIVE_REPORT",forecasts=[r],groups=[]),200)
        self.assertNotIn(b"SECRET",encode(value))
        self.assertEqual(value["recent_cases"][0]["total_error"],19)
        self.assertEqual(value["matched"],1)

    def test_reject_public_before_any_write(self):
        v=FakeVault(False)
        with self.assertRaisesRegex(ValueError,"PRIVATE_VAULT_REQUIRED"):
            v.publish({"observed_at_utc":123},"userland")
        self.assertEqual(v.writes,0)

    def test_dedup_and_verified_readback(self):
        v=FakeVault()
        self.assertEqual(v.publish({"observed_at_utc":123},"userland"),"PUBLISHED_READBACK_MATCHED")
        self.assertEqual(v.publish({"observed_at_utc":124},"userland"),"UNCHANGED")
        self.assertEqual(v.writes,1)
        self.assertEqual(v.publish({"observed_at_utc":22000},"userland"),"PUBLISHED_READBACK_MATCHED")
        self.assertEqual(v.writes,2)

    def test_token_rejects_public_permissions_and_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"token"
            p.write_text("github_pat_"+"x"*40)
            p.chmod(0o644)
            with self.assertRaises(ValueError):read_token(p)
            p.chmod(0o600)
            self.assertEqual(read_token(p),"github_pat_"+"x"*40)
            q=Path(d)/"link";q.symlink_to(p)
            with self.assertRaises(ValueError):read_token(q)

    def test_local_report_is_private_and_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"state"
            save_local({"observed_at_utc":1},p)
            self.assertEqual(json.loads((p/"latest.json").read_text()),{"observed_at_utc":1})
            self.assertEqual((p/"latest.json").stat().st_mode & 0o077,0)
            save_local({"observed_at_utc":2},p)
            self.assertEqual(json.loads((p/"latest.json").read_text()),{"observed_at_utc":2})

class ChronologicalTrialTests(unittest.TestCase):
    def test_future_labels_and_duplicate_rows_excluded(self):
        from hybrid_engine.auto_audit_bridge import chronological_bias_trial
        def row(fid,generated,start,label):
            return dict(fixture_id=fid*64,model_digest="a"*64,prediction=[110,110],
                actual=[100,100],prediction_generated_at_utc=generated,
                first_archived_at_utc=generated,fixture_start_utc=start,
                label_available_utc=label,eligible_for_live_performance=True)
        first=row("b",10,20,30)
        second=row("c",30,40,50)
        third=row("d",51,60,70)
        bad=row("e",80,90,85)
        duplicate=row("f",1,2,3)
        result=chronological_bias_trial([third,first,second,bad,duplicate,duplicate])
        group=result["cohorts"][0]
        self.assertEqual(group["n"],3)
        self.assertEqual(group["with_prior"],1)
        self.assertEqual(group["max_prior"],2)
        self.assertEqual(group["duplicate_rows_excluded"],2)
        self.assertEqual(result["excluded_rows"],1)
        self.assertAlmostEqual(group["candidate_total"]["mae"],(60-40/22)/3)
        self.assertFalse(result["automatic_promotion"])


if __name__=="__main__":unittest.main()
