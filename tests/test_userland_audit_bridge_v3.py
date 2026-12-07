import datetime as dt
import unittest
from unittest.mock import patch
from scripts import userland_audit_bridge_v3 as b

def sample(status="INCREMENTAL_AUDIT_COMPLETE",cursor=155,before=155):
    return dict(status=status,release_sha=b.SHA,snapshot_sha256=b.PIN,semantic_sha256=b.SEMANTIC,
        ledger_bytes_unchanged=True,ledger_matches_original_snapshot=True,provider_queries=0,production_changed=False,
        cursor=cursor,committed_before=before,committed_rows=cursor,new_attempts=cursor-before,seconds=2,
        final_report_reused=True,slice_over_budget=False,asset_stats=dict(physical_reads=0,metadata_checks=4400))

class BridgeTests(unittest.TestCase):
    def test_fixed_command_owner_freshness(self):
        now=dt.datetime.now(dt.timezone.utc);stamp=now.isoformat()
        state=dict(since="2000")
        row=dict(user=dict(id=b.OWNER_ID),created_at=stamp,updated_at=stamp,body="ZEYNAL-AUDIT-V3 cursor_acceptance")
        self.assertEqual(b.eligible(row,state,now),"cursor_acceptance")
        for bad in ("ZEYNAL-AUDIT-V3 exec id","ZEYNAL-AUDIT-V3 cursor_acceptance /tmp","ZEYNAL-AUDIT-V3 activate"):
            self.assertIsNone(b.eligible(dict(row,body=bad),state,now))
        self.assertIsNone(b.eligible(dict(row,user={"id":1}),state,now))
        self.assertIsNone(b.eligible(dict(row,updated_at="edited"),state,now))
        self.assertIsNone(b.eligible(row,state,now+dt.timedelta(seconds=901)))
    def test_safe_result_schema(self):
        r=sample();r["raw_log"]="private";r["token"]="private"
        out=b.summary(r);self.assertNotIn("raw_log",out);self.assertNotIn("token",out)
        for k,v in (("provider_queries",1),("production_changed",True),("semantic_sha256","bad"),("release_sha","bad"),("ledger_bytes_unchanged",False)):
            with self.assertRaises(ValueError):b.summary(dict(r,**{k:v}))
    def test_resume_and_profile(self):
        first=b.summary(sample("INCREMENTAL_AUDIT_DEFERRED",80,0))
        final=b.summary(sample("INCREMENTAL_AUDIT_COMPLETE",155,80))
        warm=b.summary(sample())
        p=dict(cold=[first])
        profile=dict(audit=warm,phases={"archive_audit_ledger":2})
        with patch.object(b,"child",side_effect=[final,warm,profile]) as child:
            r=b.acceptance(p,lambda _:None)
        self.assertEqual(child.call_count,3);self.assertEqual(r["status"],"ACCEPTANCE_OBSERVED")
        self.assertEqual(r["cold_slices"],2);self.assertTrue(r["warm_target_pass"])
        with patch.object(b,"child",side_effect=AssertionError("replay")):
            self.assertEqual(b.acceptance(p,lambda _:None),r)
    def test_unreported_committed_prefix_marks_cold_measurement_incomplete(self):
        final=b.summary(sample("INCREMENTAL_AUDIT_COMPLETE",155,80))
        warm=b.summary(sample());profile=dict(audit=warm,phases={"archive_audit_ledger":2})
        with patch.object(b,"child",side_effect=[final,warm,profile]):
            result=b.acceptance({},lambda _:None)
        self.assertFalse(result["cold_measurement_complete"])
    def test_no_progress_refused(self):
        p={}
        with patch.object(b,"child",return_value=b.summary(sample("INCREMENTAL_AUDIT_DEFERRED",1,1))):
            with self.assertRaisesRegex(ValueError,"NO_CURSOR_PROGRESS"):b.acceptance(p,lambda _:None)
    def test_environment_drops_credentials(self):
        import os
        with patch.dict(os.environ,{"GITHUB_TOKEN":"secret","TELEGRAM_BOT_TOKEN":"secret","ZEYNAL_ODDS_API_KEY":"secret"}):
            self.assertNotIn("GITHUB_TOKEN",b.env());self.assertNotIn("TELEGRAM_BOT_TOKEN",b.env());self.assertNotIn("ZEYNAL_ODDS_API_KEY",b.env())

if __name__=="__main__":unittest.main()
