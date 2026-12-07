import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from copy import deepcopy
from unittest.mock import patch
from p0_test_cleanup import SyntheticDirectory
from tests import test_runtime_incremental_audit as old
from hybrid_engine import runtime_cursor_audit as c
from hybrid_engine import archive_audit, runtime_audit_plan
from hybrid_engine.runtime_incremental_audit import IntegrityRefused
from core.team_identity import digest
from live_analysis_ledger import LiveAnalysisLedger

class CursorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.f=old.CacheTests("test_full_ledger_semantics_and_restart");self.f.setUp()
        self.addCleanup(self.f.tearDown);self.addCleanup(self.f.doCleanups)
        self.assets=self.f.assets;self.p=self.f.p
        self.db=self.root/"ledger.sqlite";LiveAnalysisLedger(self.db)
        p=self.p;key=digest(p);created=p["created_at_utc"]
        with closing(sqlite3.connect(self.db)) as db,db:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                (p["league"],p["fixture_id"],p["model_digest"],created,json.dumps(p),key))
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                (p["league"],p["fixture_id"],p["model_digest"],key,created))
    def tearDown(self):self.tmp.cleanup()
    def journal(self):
        return c.Journal(self.root/"cursor.sqlite",{"test":1},lambda:runtime_audit_plan.prepare(self.db,assets_directory=self.assets))
    def reader(self,j,strict=False):
        return c.AssetReader(self.assets,self.f.pins,j,repeated={(x["file"],x["sha256"]) for x in [self.p["input_asset"],self.p["prepared_asset"]]},strict=strict)
    def cold(self):
        j=self.journal()
        try:
            a=self.reader(j);item=j.item(0)
            with patch.object(c.prediction_audit,"Assets",lambda _:a),patch.object(c.forecast_error_review,"Assets",lambda _:a):
                row,refs=c.audit_row(item["row"],item["snapshot"],a)
            j.commit(0,row,refs,a.pending,a.pending_shared,1.0);a.committed()
            r=runtime_audit_plan.finish(self.db,j.state["header"],j.rows(),assets_directory=self.assets)
            return r,a.stats
        finally:j.close()
    def test_original_report_parity_and_warm_zero_reads(self):
        expected=archive_audit.audit_ledger(self.db,assets_directory=self.assets)
        r,stats=self.cold()
        self.assertEqual(c.semantic(expected),c.semantic(r))
        self.assertGreater(stats["physical_reads"],0)
        j=self.journal()
        try:
            a=self.reader(j)
            self.assertEqual(j.state["cursor"],1)
            self.assertEqual(a.stats["physical_reads"],0)
            a.assert_stable()
            self.assertEqual(a.stats["metadata_checks"],j.state["asset_count"])
            self.assertEqual(c.semantic(runtime_audit_plan.finish(self.db,j.state["header"],j.rows(),assets_directory=self.assets)),c.semantic(expected))
            a.read(self.p["prepared_asset"])
            self.assertEqual(a.stats["physical_reads"],0)
            self.assertEqual(a.stats["persistent_blob_hits"],1)
        finally:j.close()
    def test_strict_rehash_and_metadata_mutation(self):
        self.cold();j=self.journal()
        try:
            self.assertGreater(self.reader(j,True).stats["physical_reads"],0)
            path=self.assets/self.p["prepared_asset"]["file"]
            path.write_bytes(path.read_bytes()+b" ")
            with self.assertRaisesRegex(IntegrityRefused,"METADATA_CHANGED"):self.reader(j).assert_stable()
        finally:j.close()
    def test_cursor_prefix_tamper_refused(self):
        self.cold()
        with closing(sqlite3.connect(self.root/"cursor.sqlite")) as db,db:db.execute("UPDATE result SET sha=?",("0"*64,))
        with self.assertRaisesRegex(IntegrityRefused,"PREFIX_PIN"):self.journal()
    def test_missing_dependency_checkpoint_refuses(self):
        self.cold()
        with closing(sqlite3.connect(self.root/"cursor.sqlite")) as db,db:
            db.execute("DELETE FROM assets WHERE name=?",(self.p["prepared_asset"]["file"],))
        with self.assertRaisesRegex(IntegrityRefused,"ASSET_CHAIN_PIN"):self.journal()

    def test_two_rows_resume_without_source_prefix_reads(self):
        def plan():
            p=runtime_audit_plan.prepare(self.db,assets_directory=self.assets)
            p["rows"].append(deepcopy(p["rows"][0]))
            p["jobs"].append((1,deepcopy(p["jobs"][0][1])))
            return p
        path=self.root/"two.sqlite"
        with closing(c.Journal(path,{"test":2},plan)) as j:
            a=self.reader(j);item=j.item(0)
            with patch.object(c.prediction_audit,"Assets",lambda _:a),patch.object(c.forecast_error_review,"Assets",lambda _:a):
                r,refs=c.audit_row(item["row"],item["snapshot"],a)
            j.commit(0,r,refs,a.pending,a.pending_shared,1);a.committed()
        with closing(c.Journal(path,{"test":2},lambda:(_ for _ in ()).throw(AssertionError("replan")))) as j:
            self.assertEqual(j.state["cursor"],1)
            a=self.reader(j)
            self.assertEqual(a.stats["physical_reads"],0)
            a.assert_stable()
            self.assertEqual(a.stats["physical_reads"],0)
            self.assertEqual(a.stats["metadata_checks"],j.state["asset_count"])
            self.assertEqual(j.item(1)["snapshot"],self.p)

    def test_guard_reserves_ema_and_finalization(self):
        self.assertTrue(c.guard_allows(80,2,100))
        self.assertFalse(c.guard_allows(90,2,100))
        self.assertFalse(c.guard_allows(75,15,100))
    def test_plan_does_not_restart_when_cursor_exists(self):
        self.cold()
        j=c.Journal(self.root/"cursor.sqlite",{"test":1},lambda:(_ for _ in ()).throw(AssertionError("rebuild")))
        try:self.assertEqual(j.state["cursor"],1)
        finally:j.close()

if __name__=="__main__":unittest.main()
