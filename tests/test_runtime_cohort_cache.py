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
        self.assertEqual(cold["raw_hash_calls"],cold["physical_reads"])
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
    def test_mismatch_does_not_publish_cache(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            with self.assertRaisesRegex(ValueError,"COHORT_SEMANTIC_PARITY_FAILED"):
                c.cached_cohort(self.reader(),self.out,self.scope,expected_sha="0"*64)
        self.assertEqual(list(self.out.glob("cohort-*.json")),[])

    def test_native_receipt_and_box_replay_with_real_producer(self):
        from tests.test_hybrid_foundation import box_fixture
        from tests.test_season_archive_audit import NOW
        from hybrid_engine.adaptive_data import native_catalog
        from hybrid_engine.boxes import url_for
        row,receipt=box_fixture()
        receipt["document"]["header"]["competitions"][0]["status"]["type"]["name"]="STATUS_FINAL"
        receipt["document_sha256"]=digest(receipt["document"])
        self.feed.unlink();self.old.unlink()
        self.source.write_text(json.dumps(receipt))
        native=native_catalog(receipt,"NBA",2026)
        fpin=digest(native["payload"]["fixtures"])
        ref=dict(self.ref,sha256=digest(receipt),fixtures_sha256=fpin)
        name="feed-"+digest(dict(league="NBA",year=2026,fixtures=fpin))+".json"
        self.old=self.evidence/name;self.old.write_text(json.dumps(dict(payload=ref,sha256=digest(ref))))
        new=dict(ref,path=str(self.source));self.feed=self.inputs/name
        self.feed.write_text(json.dumps(dict(payload=new,sha256=digest(new))))
        self.manifest=dict(inputs=dict(nba_feed_count=1,original_file_pins={
            "adaptive-v2/inputs/"+name:c.raw_pin(self.old.read_bytes()),
            "live-nba/assets/"+self.source.name:c.raw_pin(self.source.read_bytes())}))
        original=c.roots(self.data).cohort("NBA",2026,NOW)
        self.assertEqual(len(original),1)
        r=original[0][0]
        box=self.inputs/"boxes/box-receipts"/(digest(dict(provider=r["provider"],url=url_for(r)))+".json")
        box.parent.mkdir(parents=True);box.write_text(json.dumps(receipt))
        self.manifest["inputs"]["original_file_pins"][box.relative_to(self.data).as_posix()]=c.raw_pin(box.read_bytes())
        original=c.roots(self.data).cohort("NBA",2026,NOW)
        self.assertTrue(original[0][0]["box"]["regulation_eligible"])
        scope=dict(self.scope,cutoff_utc=NOW)
        cold,_=c.cached_cohort(self.reader(),self.out,scope,expected_sha=digest(original))
        warm,meta=c.cached_cohort(self.reader(),self.out,scope,expected_sha=digest(original))
        self.assertEqual(digest(original),digest(cold))
        self.assertEqual(digest(cold),digest(warm))
        self.assertEqual(meta["physical_reads"],0)

    def test_real_dynamic_fit_semantic_ignores_only_preparation_clock(self):
        from tests.test_adaptive_research import cohort
        rows=cohort(80);cutoff=rows[60][0]["fixture_start_utc"]-1800
        with patch("time.time",return_value=cutoff+1):a=c.model_semantic(rows,cutoff)
        with patch("time.time",return_value=cutoff+2):b=c.model_semantic(json.loads(json.dumps(rows,sort_keys=True)),cutoff)
        self.assertEqual(a["sha256"],b["sha256"])
        self.assertGreaterEqual(a["training_games"],30)

    def test_bulk_scans_grouped_by_parent_and_no_per_file_stamp(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            c.cached_cohort(self.reader(),self.out,self.scope)
        # Warm validation must not invoke the old per-file stamp, except
        # for bounded reading of the cache artifact itself.
        original=c.stamp
        def only_cache(path):
            self.assertEqual(path.parent,self.out)
            return original(path)
        with patch.object(c,"stamp",side_effect=only_cache):
            _,warm=c.cached_cohort(self.reader(),self.out,self.scope)
        self.assertEqual(warm["metadata_scans"],3)
        self.assertEqual(warm["metadata_stat_calls"],3)
        self.assertEqual(warm["metadata_checks"],3)
        self.assertEqual(warm["physical_reads"],0)

    def test_same_size_mtime_inode_replacement_refused(self):
        import os
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            c.cached_cohort(self.reader(),self.out,self.scope)
        old=self.source.stat();tmp=self.source.with_suffix(".replacement")
        tmp.write_bytes(self.source.read_bytes());os.utime(tmp,ns=(old.st_atime_ns,old.st_mtime_ns))
        os.replace(tmp,self.source)
        with self.assertRaisesRegex(ValueError,"COHORT_METADATA_CHANGED"):
            c.cached_cohort(self.reader(),self.out,self.scope)

    def test_symlink_dependency_and_parent_refused(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):
            c.cached_cohort(self.reader(),self.out,self.scope)
        old=self.source.with_suffix(".old");self.source.rename(old);self.source.symlink_to(old)
        with self.assertRaisesRegex(ValueError,"COHORT_METADATA_CHANGED"):
            c.cached_cohort(self.reader(),self.out,self.scope)
        self.source.unlink();old.rename(self.source)
        # Check both the existing admission's bulk guard and a new reader's
        # earlier local_path guard. Neither may follow the replacement parent.
        reader=self.reader()
        parent=self.source.parent;renamed=parent.with_name("renamed")
        parent.rename(renamed);parent.symlink_to(renamed,target_is_directory=True)
        with self.assertRaisesRegex(ValueError,"COHORT_DIRECTORY_SYMLINK"):
            c.cached_cohort(reader,self.out,self.scope)
        with self.assertRaisesRegex(ValueError,"ISOLATED_LOCAL_RESEARCH_PATH_REQUIRED"):
            self.reader()

    def test_phase_budget_does_not_confuse_sum_with_phase(self):
        with patch.object(c.time,"perf_counter",return_value=210):
            self.assertFalse(c.phase_budget(110)["work_over_budget"])
            self.assertFalse(c.phase_budget(120)["work_over_budget"])
            self.assertTrue(c.phase_budget(90)["work_over_budget"])

    def test_strict_reads_actual_bytes(self):
        with patch.object(FeatureStore,"cohort",lambda store,*args:self.fake(store,*args)):c.cached_cohort(self.reader(),self.out,self.scope)
        _,warm=c.cached_cohort(self.reader(),self.out,self.scope,strict=True)
        self.assertEqual(warm["physical_reads"],3)

if __name__=="__main__":unittest.main()
