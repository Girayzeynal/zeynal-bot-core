import json
from pathlib import Path
from unittest.mock import patch
import unittest
from p0_test_cleanup import SyntheticDirectory
from core.team_identity import digest
from hybrid_engine import runtime_cohort_cache as c
from hybrid_engine.adaptive_data import FeatureStore

class CohortCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.snap=self.root/"snapshot";self.data=self.snap/"data"
        self.inputs=self.data/"adaptive-v2/inputs";self.inputs.mkdir(parents=True)
        (self.inputs/"native").mkdir();(self.data/"live-nba/assets").mkdir(parents=True)
        self.evidence=self.snap/"evidence/feeds";self.evidence.mkdir(parents=True)
        self.out=self.root/"cohort-test";self.out.mkdir()
        self.source=self.data/"live-nba/assets/source-test.json"
        self.source.write_text(json.dumps({"ingested_at_utc":100}))
        fpin="a"*64
        self.ref=dict(path="/home/userland/old/live-nba/assets/source-test.json",sha256=digest({"ingested_at_utc":100}),league="NBA",year=2026,fixtures_sha256=fpin)
        name="feed-"+digest(dict(league="NBA",year=2026,fixtures=fpin))+".json"
        self.old=self.evidence/name;self.old.write_text(json.dumps(dict(payload=self.ref,sha256=digest(self.ref))))
        new=dict(self.ref,path=str(self.source));self.feed=self.inputs/name
        self.feed.write_text(json.dumps(dict(payload=new,sha256=digest(new))))
        self.manifest=dict(inputs=dict(nba_feed_count=1,original_file_pins={
            "adaptive-v2/inputs/"+name:c.raw_pin(self.old.read_bytes()),
            "live-nba/assets/"+self.source.name:c.raw_pin(self.source.read_bytes())}))
        self.scope=c.identity("b"*64,200,2026,{"release_sha":"c"*40})
    def tearDown(self):self.tmp.cleanup()
    def reader(self):return c.FrozenInputs(self.snap,self.data,self.manifest)
    def fake(self,store,league,year,cutoff):
        refs=store.references(league,year)
        return [[store.read_source(r)] for r in refs if store.read_source(r)["ingested_at_utc"]<=cutoff]
    def test_cold_warm_original_result_and_zero_reads(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            a=self.reader();rows,cold=c.cached_cohort(a,self.out,self.scope)
        with patch.object(FeatureStore,"cohort",side_effect=AssertionError("warm recompute")):
            b=self.reader();again,warm=c.cached_cohort(b,self.out,self.scope)
        self.assertEqual(rows,again);self.assertEqual(cold["cohort_sha256"],warm["cohort_sha256"])
        self.assertFalse(cold["cache_hit"]);self.assertTrue(warm["cache_hit"])
        self.assertGreater(cold["physical_reads"],0);self.assertEqual(warm["physical_reads"],0)
        self.assertEqual(warm["dependency_count"],3)
    def test_cutoff_isolation(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            first,_=c.cached_cohort(self.reader(),self.out,self.scope)
            second,meta=c.cached_cohort(self.reader(),self.out,dict(self.scope,cutoff_utc=99))
        self.assertTrue(first);self.assertEqual(second,[]);self.assertFalse(meta["cache_hit"])
    def test_tampered_source_and_feed_refused(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            c.cached_cohort(self.reader(),self.out,self.scope)
            self.source.write_text("{}")
            with self.assertRaisesRegex(ValueError,"COHORT_METADATA_CHANGED"):c.cached_cohort(self.reader(),self.out,self.scope)
            with self.assertRaisesRegex(ValueError,"COHORT_RAW_PIN"):c.cached_cohort(self.reader(),self.out,dict(self.scope,cutoff_utc=201))
    def test_tampered_remap_refused(self):
        self.feed.write_text(self.old.read_text())
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            with self.assertRaisesRegex(ValueError,"COHORT_FEED_REMAP_PIN"):c.cached_cohort(self.reader(),self.out,self.scope)
    def test_missing_box_appears(self):
        box=self.inputs/"boxes/box-receipts/test.json"
        def fake(store,league,year,cutoff):
            rows=self.fake(store,league,year,cutoff)
            if box.exists():raise AssertionError("new box")
            return rows
        with patch.object(FeatureStore,"cohort",fake):c.cached_cohort(self.reader(),self.out,self.scope)
        box.parent.mkdir(parents=True);box.write_text("{}")
        with self.assertRaisesRegex(ValueError,"COHORT_MISSING_INPUT_APPEARED"):c.cached_cohort(self.reader(),self.out,self.scope)
    def test_strict_reads_actual_bytes(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):c.cached_cohort(self.reader(),self.out,self.scope)
        _,warm=c.cached_cohort(self.reader(),self.out,self.scope,strict=True)
        self.assertEqual(warm["physical_reads"],3)

if __name__=="__main__":unittest.main()
