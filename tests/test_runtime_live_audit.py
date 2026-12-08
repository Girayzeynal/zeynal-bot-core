import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from hybrid_engine import runtime_live_audit as m

class LiveAuditTests(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.scratch=self.root/"scratch";self.scratch.mkdir()
        self.assets=self.root/"source/assets";self.assets.mkdir(parents=True)
        self.ledger=self.root/"source/ledger.sqlite";self.ledger.write_bytes(b"ledger")
        with patch.object(m,"implementation",return_value="a"*64):
            self.adapter=m.LiveAudit(self.scratch,self.ledger,self.assets)
    def test_cache_roundtrip_and_removal_only_derived(self):
        self.adapter.save({"a":dict(key="a"),"b":dict(key="b")})
        self.assertEqual(set(self.adapter.read_cache()),{"a","b"})
        self.adapter.save({"b":dict(key="b")})
        self.assertEqual(set(self.adapter.read_cache()),{"b"})
        self.assertEqual(self.ledger.read_bytes(),b"ledger")
    def test_audit_ledger_change_refused_before_cache(self):
        with patch.object(m,"ledger_identity",side_effect=[("old",1),("new",2)]), \
             patch.object(m.plan,"prepare",return_value=dict(before="old",integrity="ok",jobs=[],rows=[])):
            with self.assertRaisesRegex(ValueError,"LIVE_AUDIT_LEDGER_CHANGED"):
                self.adapter.run()
        self.assertFalse(self.adapter.cache.exists())
    def test_partial_never_reaches_finish(self):
        snapshot={"input_asset":{"file":"input.json","sha256":"a"*64},"prepared_asset":{"file":"input.json","sha256":"a"*64},"source_assets":[]}
        (self.assets/"input.json").write_text("{}")
        with patch.object(m,"ledger_identity",return_value=("old",1)), \
             patch.object(m.plan,"prepare",return_value=dict(before="old",integrity="ok",jobs=[(0,snapshot)],rows=[{}])), \
             patch.object(m.time,"monotonic",side_effect=[0,40,41]), \
             patch.object(m.plan,"finish",side_effect=AssertionError("partial finish")):
            with self.assertRaisesRegex(m.AuditDeferred,"LIVE_AUDIT_DEFERRED"):
                self.adapter.run()
        self.assertEqual(self.adapter.last["status"],"LIVE_AUDIT_DEFERRED")
