from unittest import TestCase
from unittest.mock import Mock
from hybrid_engine import runtime_live_v3_canary as c
from hybrid_engine.data import Abstain
from hybrid_engine.runtime_live_audit import AuditDeferred

class WiringTests(TestCase):
    def test_publish_and_ingest_always_refused(self):
        for fn in (c.GenerationResearch.capture,c.GenerationResearch.capture_shadow,c.ReadOnlyStore.ingest,c.ReadOnlyStore.observe):
            with self.assertRaises(Abstain):fn(None)
    def test_audit_complete_once_per_turn(self):
        r=c.GenerationResearch.__new__(c.GenerationResearch)
        r.audit=Mock();r.audit.run.return_value={"verified":True};r.audit_value=None;r.audit_deferred=False;r.calls={"audit":0}
        self.assertEqual(r.audit_for_calibration(),r.audit_for_calibration())
        self.assertEqual(r.audit.run.call_count,1);self.assertEqual(r.calls["audit"],1)
    def test_deferred_report_never_returned(self):
        r=c.GenerationResearch.__new__(c.GenerationResearch)
        r.audit=Mock();r.audit.run.side_effect=AuditDeferred("LIVE_AUDIT_DEFERRED")
        r.audit_value=None;r.audit_deferred=False;r.calls={"audit":0}
        for _ in range(2):
            with self.assertRaises(AuditDeferred):r.audit_for_calibration()
        self.assertEqual(r.audit.run.call_count,1);self.assertEqual(r.calls["audit"],0)
