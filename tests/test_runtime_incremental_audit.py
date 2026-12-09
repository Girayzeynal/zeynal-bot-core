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
from tests import test_phase90 as frozen_tests

class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.f=frozen_tests.FrozenPhiladelphiaAudit("runTest");self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.original=deepcopy(self.f.p);self.p=deepcopy(self.original);self.assets=self.f.assets
        # The historic example now fails the original feature reconstruction
        # guard. Build a separate manufactured input for positive-path testing;
        # do not modify the historical fixture, its source assets or its label.
        from hybrid_engine.data import feature_cut
        raw=json.loads((self.assets/self.p["input_asset"]["file"]).read_text())
        rebuilt=feature_cut(([row] for row in raw["history"]),raw["target"],mode=raw["evaluation_class"])
        raw["features"]=rebuilt.features;raw["inputs_digest"]=rebuilt.inputs_digest
        self.p["input_asset"]=self.f.asset(raw)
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
    def test_historical_failure_is_not_cached_as_success(self):
        from unittest.mock import patch
        # Manufacture a validly pinned but historically inconsistent input
        # asset. The fixture's unmodified source has become valid after its
        # reconstruction rules evolved, so make the negative case explicit.
        raw=json.loads((self.assets/self.original['input_asset']['file']).read_text())
        raw['inputs_digest']='0'*64
        self.original['input_asset']=self.f.asset(raw)
        ref=self.original['input_asset'];asset=self.assets/ref['file']
        self.pins['live-nba/assets/'+asset.name]=dict(size=asset.stat().st_size,
            sha256=hashlib.sha256(asset.read_bytes()).hexdigest())
        s=self.session()
        with self.assertRaises(ValueError) as reference:
            prediction_audit.audit_snapshot(self.original,self.assets)
        with patch.object(prediction_audit,"Assets",s.reader):
            with self.assertRaises(ValueError) as optimized:s.audit(self.original,self.assets)
        self.assertEqual(str(reference.exception),str(optimized.exception))
        self.assertEqual(s.cache.count(),1);self.assertEqual(s.cache.failure_count(),1)
        warm=self.session()
        with self.assertRaisesRegex(ValueError,str(reference.exception)):warm.audit(self.original,self.assets)
        self.assertEqual(warm.new_attempts,0);self.assertEqual(warm.reused_refusals,1)

    def test_profile_refusal_retains_source_audit_but_never_verified_pair(self):
        from unittest.mock import patch
        s=self.session()
        with patch.object(prediction_audit,"Assets",s.reader):
            audit=s.audit(self.p,self.assets)
        s.original_profile=lambda *args,**kw:(_ for _ in ()).throw(ValueError("ERROR_REVIEW_FROZEN_SCORE_RECONSTRUCTION"))
        with self.assertRaisesRegex(ValueError,"ERROR_REVIEW_FROZEN_SCORE_RECONSTRUCTION"):
            s.profile(self.p,self.assets,source_audit=audit)
        self.assertEqual(s.cache.failure_count(),1)
        warm=self.session();same=warm.audit(self.p,self.assets)
        self.assertEqual(same,audit)
        with self.assertRaisesRegex(ValueError,"ERROR_REVIEW_FROZEN_SCORE_RECONSTRUCTION"):
            warm.profile(self.p,self.assets,source_audit=same)
        self.assertEqual(warm.reused_refusals,1)

    def test_nondeterministic_failure_not_cached(self):
        s=self.session()
        s.original_audit=lambda *args,**kwargs:(_ for _ in ()).throw(OSError("temporary"))
        with self.assertRaises(OSError):s.audit(self.p,self.assets)
        self.assertEqual(s.cache.count(),0);self.assertEqual(s.noncacheable_failures,1)

    def test_full_ledger_semantics_and_restart(self):
        from live_analysis_ledger import LiveAnalysisLedger
        from hybrid_engine.archive_audit import audit_ledger,file_sha
        dbpath=self.root/"ledger.sqlite"
        LiveAnalysisLedger(dbpath)
        p=self.p;key=digest(p);created=p["created_at_utc"]
        with closing(sqlite3.connect(dbpath)) as db,db:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                (p["league"],p["fixture_id"],p["model_digest"],created,json.dumps(p),key))
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                (p["league"],p["fixture_id"],p["model_digest"],key,created))
        before=file_sha(dbpath)
        original=audit_ledger(dbpath,assets_directory=self.assets)
        self.assertEqual(original["snapshots_examined"],1)
        self.assertEqual(original["rows"][0].get("source_audit",{}).get("status"),"VERIFIED_WITH_LIMITATIONS")
        first=self.session();cold=first.run(dbpath)
        second=self.session();warm=second.run(dbpath)
        def normalized(r):
            r=deepcopy(r);r.pop("observed_at_utc")
            for row in r["rows"]:
                if "source_audit" in row:row["source_audit"].pop("audit_at_utc")
            return r
        self.assertEqual(normalized(original),normalized(cold))
        self.assertEqual(normalized(cold),normalized(warm))
        self.assertEqual(second.reused,1)
        self.assertEqual(second.new_attempts,0)
        self.assertEqual(file_sha(dbpath),before)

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
