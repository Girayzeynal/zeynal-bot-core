from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import hashlib
import json
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine import runtime_v3_profile as p
from live_analysis_ledger import LiveAnalysisLedger

class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        data=self.root/"data"
        (data/"live-nba/assets").mkdir(parents=True)
        (data/"adaptive-v2/inputs/native").mkdir(parents=True)
        self.db=data/"live-nba/nba-hybrid.sqlite"
        LiveAnalysisLedger(self.db)
        report=dict(status="CONSISTENT_COMPONENT_SNAPSHOT_PASS",p0=dict(baseline_sha256="b"*64),sqlite=dict(sha256=p.file_sha(self.db)))
        raw=json.dumps(report).encode()
        self.sha=hashlib.sha256(raw).hexdigest()
        (self.root/"snapshot.json").write_bytes(raw)
        (self.root/"snapshot.sha256").write_text(self.sha)
        (self.root/"first-turn.json").write_text(json.dumps(dict(status="OFFLINE_FIRST_TURN_OBSERVED",runtime=dict(
            identity=dict(application_data_root=str(data),workspace=str(self.root/"segment"),entry_profile="OFFLINE_FIRST_TURN_NO_POLLING",baseline_sha="b"*64),
            stages=dict(issue90=dict(started_at_utc=1000,work_seconds=230.124))))))
    def tearDown(self):self.tmp.cleanup()
    def test_real_readonly_components_empty_copy(self):
        events=[]
        result=p.probe(self.root,self.sha,2026,events.append)
        self.assertEqual(result["status"],"V3_COMPONENT_PROFILE_OBSERVED")
        self.assertTrue(result["ledger_bytes_unchanged"])
        self.assertEqual(result["audited_snapshots"],0)
        self.assertEqual(result["provider_queries"],0)
        self.assertEqual(len(result["phases"]),4)
        self.assertEqual(result["previous_v3_seconds"],230.124)
    def test_wrong_pin_refused(self):
        with self.assertRaisesRegex(ValueError,"PROFILE_SNAPSHOT_PIN"):p.probe(self.root,"0"*64,2026,lambda x:None)
    def test_failure_does_not_hide_other_phase(self):
        events=[]
        with patch.object(p.FeatureStore,"cohort",side_effect=ValueError("SYNTHETIC_FAIL")):
            r=p.probe(self.root,self.sha,2026,events.append)
        self.assertEqual(r["phases"][0]["reason"],"SYNTHETIC_FAIL")
        self.assertEqual(r["phases"][1]["status"],"WAITING_UPSTREAM")
        self.assertEqual(r["phases"][2]["status"],"RETURNED")
if __name__=="__main__":unittest.main()
