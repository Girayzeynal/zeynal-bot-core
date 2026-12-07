"""Snapshot mechanics: synthetic only; no live provider or bot."""
from pathlib import Path
from contextlib import closing
import hashlib
import json
import sqlite3
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine.p0_segment_storage import NativeP0Archive
from hybrid_engine.runtime_snapshot_acceptance import clone_segment,online_backup,copy_inputs
from core.team_identity import digest

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def test_clone_preserves_baseline_chain_and_refuses_busy(self):
        legacy=self.root/"legacy";legacy.mkdir();(legacy/"proof.json").write_bytes(b"original")
        v=NativeP0Archive.create(legacy,self.root/"active",physical_floor=0)
        with v.cycle():v.publish_native(v.root/"more.json",b"new")
        import fcntl
        lock=v.workspace/".storage-cycle.lock"
        with lock.open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError,"WRITER_ACTIVE"):
                clone_segment(v.workspace,self.root/"blocked",v.baseline_sha256)
        self.assertFalse((self.root/"blocked").exists())
        report=clone_segment(v.workspace,self.root/"clone",v.baseline_sha256)
        self.assertEqual(report["generation"],1)
        self.assertEqual(report["baseline_sha256"],v.baseline_sha256)
        clone=NativeP0Archive(self.root/"clone",v.baseline_sha256)
        with clone.cycle():self.assertEqual((clone.root/"more.json").read_bytes(),b"new")
        self.assertEqual((legacy/"proof.json").read_bytes(),b"original")
    def test_online_backup_reads_committed_wal_not_uncommitted(self):
        source=self.root/"source.sqlite";target=self.root/"copy.sqlite"
        with closing(sqlite3.connect(source)) as db:
            db.execute("PRAGMA journal_mode=WAL");db.execute("CREATE TABLE rows(x)")
            db.execute("INSERT INTO rows VALUES(1)");db.commit()
            db.execute("INSERT INTO rows VALUES(2)")
            report=online_backup(source,target)
            self.assertEqual(report["integrity"],"QUICK_CHECK_OK")
            with closing(sqlite3.connect(target)) as copy:
                self.assertEqual(copy.execute("SELECT x FROM rows").fetchall(),[(1,)])
            self.assertEqual(db.execute("SELECT x FROM rows").fetchall(),[(1,),(2,)])
            db.rollback()
    def test_feed_path_remap_preserves_original_wrapper(self):
        source=self.root/"source";data=self.root/"copy";ev=self.root/"evidence"
        assets=source/"live-nba/assets";assets.mkdir(parents=True)
        inputs=source/"adaptive-v2/inputs";inputs.mkdir(parents=True)
        data.mkdir();ev.mkdir()
        body={"document":"example"};asset=assets/"source.json";asset.write_text(json.dumps(body))
        ref=dict(league="NBA",year=2026,fixtures_sha256="a"*64,sha256=digest(body),path=str(asset))
        name="feed-"+digest(dict(league="NBA",year=2026,fixtures="a"*64))+".json"
        wrapper=dict(payload=ref,sha256=digest(ref));(inputs/name).write_text(json.dumps(wrapper))
        result=copy_inputs(source,data,ev)
        self.assertEqual(result["nba_feed_count"],1)
        self.assertEqual(json.loads((inputs/name).read_text()),wrapper)
        self.assertEqual((ev/"feeds"/name).read_bytes(),(inputs/name).read_bytes())
        copied=json.loads((data/"adaptive-v2/inputs"/name).read_text())
        self.assertEqual(copied["payload"]["path"],str(data/"live-nba/assets/source.json"))
        self.assertEqual(digest(copied["payload"]),copied["sha256"])

if __name__=="__main__":unittest.main()
