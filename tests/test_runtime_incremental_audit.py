"""Exercise frozen audit functions, memo isolation, restart and invalidation."""
from contextlib import closing
from pathlib import Path
from copy import deepcopy
import hashlib
import json
import sqlite3
import unittest
from p0_test_cleanup import SyntheticDirectory
from core.team_identity import digest
from hybrid_engine import runtime_incremental_audit as a
from hybrid_engine import prediction_audit, forecast_error_review
from tests.test_phase90 import FrozenPhiladelphiaAudit

class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.f=FrozenPhiladelphiaAudit("runTest");self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.p=self.f.p;self.assets=self.f.assets
        self.pins={"live-nba/assets/"+p.name:dict(size=p.stat().st_size,sha256=hashlib.sha256(p.read_bytes()).hexdigest()) for p in self.assets.glob("*.json")}
    def tearDown(self):self.tmp.cleanup()
    def session(self,scope=None,**kw):
        return a.Session(a.PinnedAssets(self.assets,self.pins),a.RowCache(self.root/"cache.sqlite",scope or {"snapshot":"x","cutoff":1}),emit=lambda _:None,**kw)
    def test_asset_cache_returns_independent_values_and_checks_raw_pin(self):
        assets=a.PinnedAssets(self.assets,self.pins)
        ref=self.p["input_asset"]
        first=assets.read(ref);first["history"].clear()
        self.assertTrue(assets.read(ref)["history"])
        self.assertEqual(assets.stats["physical_reads"],1)
        self.assertEqual(assets.stats["canonical_decodes"],1)
        self.assertEqual(assets.stats["parsed_cache_hits"],1)
        (self.assets/ref["file"]).write_text("{}")
        with self.assertRaises(a.IntegrityRefused):assets.read(ref)
    def test_real_frozen_pair_parity_and_warm_reuse(self):
        from unittest.mock import patch
        expected=prediction_audit.audit_snapshot(self.p,self.assets)
        expected_profile=forecast_error_review.input_profile(self.p,self.assets,source_audit=expected)
        s=self.session()
        with patch.object(prediction_audit,"Assets",s.reader),patch.object(forecast_error_review,"Assets",s.reader):
            cold=s.audit(self.p,self.assets)
            profile=s.profile(self.p,self.assets,source_audit=cold)
        x=dict(cold);y=dict(expected);x.pop("audit_at_utc");y.pop("audit_at_utc")
        self.assertEqual(x,y);self.assertEqual(profile,expected_profile)
        self.assertEqual(s.cache.count(),1)
        self.assertGreater(s.assets.stats["parsed_cache_hits"],0)
        second=self.session()
        warm=second.audit(self.p,self.assets)
        self.assertEqual(warm,cold)
        self.assertEqual(second.profile(self.p,self.assets,source_audit=warm),profile)
        self.assertEqual(second.new_attempts,0);self.assertEqual(second.reused,1)
        self.assertEqual(second.assets.stats["canonical_decodes"],0)
    def test_changed_asset_refuses_warm_checkpoint(self):
        from unittest.mock import patch
        s=self.session()
        with patch.object(prediction_audit,"Assets",s.reader),patch.object(forecast_error_review,"Assets",s.reader):
            audit=s.audit(self.p,self.assets);s.profile(self.p,self.assets,source_audit=audit)
        (self.assets/self.p["prepared_asset"]["file"]).write_text("{}")
        with self.assertRaises(a.IntegrityRefused):self.session().audit(self.p,self.assets)
    def test_scope_and_checkpoint_tamper_refused(self):
        from unittest.mock import patch
        s=self.session()
        with patch.object(prediction_audit,"Assets",s.reader),patch.object(forecast_error_review,"Assets",s.reader):
            audit=s.audit(self.p,self.assets);s.profile(self.p,self.assets,source_audit=audit)
        with self.assertRaises(a.IntegrityRefused):self.session({"snapshot":"x","cutoff":2})
        with closing(s.cache.connect()) as db,db:db.execute("UPDATE rows SET sha=?",("0"*64,))
        with self.assertRaises(a.IntegrityRefused):self.session().audit(self.p,self.assets)
    def test_slice_does_not_emit_partial_success(self):
        s=self.session(max_new_rows=1)
        s.new_attempts=1
        with self.assertRaises(a.Deferred):s.audit(self.p,self.assets)
        self.assertEqual(s.cache.count(),0)
    def test_wrong_canonical_hash_still_rejected(self):
        assets=a.PinnedAssets(self.assets,self.pins)
        ref=dict(self.p["input_asset"],sha256="0"*64)
        with self.assertRaisesRegex(ValueError,"AUDIT_ASSET_PIN"):assets.read(ref)
if __name__=="__main__":unittest.main()
