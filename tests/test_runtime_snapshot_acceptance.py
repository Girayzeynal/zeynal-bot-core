"""Snapshot mechanics: synthetic only; no live provider or bot."""
from pathlib import Path
from contextlib import closing
import hashlib
import json
import sqlite3
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine.p0_segment_storage import NativeP0Archive
from hybrid_engine.runtime_snapshot_acceptance import clone_segment,online_backup,copy_inputs,prepare
from hybrid_engine.snapshot_input_batches import SnapshotDeferred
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
            with self.assertRaises(SnapshotDeferred) as caught:
                clone_segment(v.workspace,self.root/"blocked",v.baseline_sha256,lock_wait_seconds=0)
            self.assertEqual(caught.exception.report["reason"],"LIVE_SEGMENT_LOCK_BUSY")
        self.assertFalse((self.root/"blocked").exists())
        report=clone_segment(v.workspace,self.root/"clone",v.baseline_sha256)
        self.assertEqual(report["generation"],1)
        self.assertEqual(report["baseline_sha256"],v.baseline_sha256)
        clone=NativeP0Archive(self.root/"clone",v.baseline_sha256)
        with clone.cycle():self.assertEqual((clone.root/"more.json").read_bytes(),b"new")
        self.assertEqual((legacy/"proof.json").read_bytes(),b"original")
    def test_prepare_busy_then_resume_same_destination(self):
        import fcntl
        from live_analysis_ledger import LiveAnalysisLedger
        legacy=self.root/"legacy";legacy.mkdir();(legacy/"proof.json").write_bytes(b"original")
        v=NativeP0Archive.create(legacy,self.root/"active",physical_floor=0)
        with v.cycle():pass
        source=self.root/"source";(source/"live-nba/assets").mkdir(parents=True)
        (source/"adaptive-v2/inputs").mkdir(parents=True)
        LiveAnalysisLedger(source/"live-nba/nba-hybrid.sqlite")
        dest=self.root/"result"
        lock=v.workspace/".storage-cycle.lock"
        with lock.open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaises(SnapshotDeferred) as caught:
                prepare(source,v.workspace,v.baseline_sha256,dest,lock_wait_seconds=0)
            self.assertEqual(caught.exception.report["status"],"SNAPSHOT_SOURCE_LOCK_DEFERRED")
            self.assertFalse((dest/"segment").exists())
            self.assertFalse((dest/"snapshot.json").exists())
            self.assertTrue((dest/"intent.json").is_file())
        r=prepare(source,v.workspace,v.baseline_sha256,dest,resume=True,lock_wait_seconds=0)
        self.assertEqual(r["status"],"CONSISTENT_COMPONENT_SNAPSHOT_PASS")
        self.assertNotEqual((dest/"segment/.storage-cycle.lock").stat().st_ino,lock.stat().st_ino)
        self.assertEqual((legacy/"proof.json").read_bytes(),b"original")
    def test_lock_wait_retries_only_contention(self):
        import fcntl
        from unittest.mock import patch
        legacy=self.root/"legacy";legacy.mkdir();(legacy/"proof.json").write_bytes(b"original")
        v=NativeP0Archive.create(legacy,self.root/"active",physical_floor=0)
        with v.cycle():pass
        with (v.workspace/".storage-cycle.lock").open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            events=[]
            with patch("hybrid_engine.runtime_snapshot_acceptance.time.sleep",side_effect=lambda _:fcntl.flock(f,fcntl.LOCK_UN)):
                r=clone_segment(v.workspace,self.root/"clone",v.baseline_sha256,lock_wait_seconds=120,progress=events.append)
            self.assertEqual(r["lock_attempts"],2)
            self.assertEqual(events[0]["status"],"SNAPSHOT_WAITING_SOURCE_LOCK")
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
    def test_actual_empty_first_turn_runs_without_polling_or_sources(self):
        import os
        import subprocess
        import sys
        from live_analysis_ledger import LiveAnalysisLedger
        from hybrid_engine.runtime_snapshot_acceptance import prepare
        legacy=self.root/"legacy";legacy.mkdir();(legacy/"proof.json").write_bytes(b"original")
        v=NativeP0Archive.create(legacy,self.root/"active",physical_floor=0)
        with v.cycle():pass
        source=self.root/"source";(source/"live-nba/assets").mkdir(parents=True)
        (source/"adaptive-v2/inputs").mkdir(parents=True)
        ledger=LiveAnalysisLedger(source/"live-nba/nba-hybrid.sqlite")
        dest=self.root/"result"
        prepared=prepare(source,v.workspace,v.baseline_sha256,dest)
        self.assertEqual(prepared["confirmed_originals"],0)
        checkout=Path(__file__).resolve().parents[1]
        sha=os.environ.get("ZEYNAL_RELEASE_SHA","").strip()
        if not __import__("re").fullmatch(r"[0-9a-f]{40}",sha):
            sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=checkout,text=True).strip()
        env=dict(os.environ,PYTHONPATH=str(checkout),ZEYNAL_RELEASE_SHA=sha,PYTHONDONTWRITEBYTECODE="1")
        cmd=[sys.executable,"-B","-c","import asyncio,sys; from hybrid_engine.runtime_snapshot_acceptance import first_turn; asyncio.run(first_turn(sys.argv[1]))",str(dest)]
        subprocess.run(cmd,env=env,cwd=checkout,timeout=60,check=True,capture_output=True,text=True)
        result=json.loads((dest/"first-turn.json").read_text())
        self.assertEqual(result["status"],"OFFLINE_FIRST_TURN_OBSERVED")
        self.assertFalse(result["actual_telegram_delivery_verified"])
        self.assertEqual(result["provider_queries"],0)
        self.assertEqual(result["blocked_source_attempts"],0)
        self.assertEqual(result["runtime"]["identity"]["p0_segment_mode"],"P0_SEGMENT_OPT_IN_ACTIVE")
        self.assertTrue(result["runtime"]["identity"]["workspace_verified"])
        for name in ("current_assessment","overtime_history_verifier","p0_prepare","adaptive_v2","issue90"):
            self.assertIn(result["runtime"]["stages"][name]["state"],("COMMITTED","DEFERRED_BACKOFF"))
        self.assertEqual((legacy/"proof.json").read_bytes(),b"original")

    def test_over_budget_full_acceptance_after_resume(self):
        import os
        import subprocess
        import sys
        from unittest.mock import patch
        from live_analysis_ledger import LiveAnalysisLedger
        from hybrid_engine.runtime_snapshot_acceptance import prepare
        from hybrid_engine import snapshot_input_batches as b
        legacy=self.root/"legacy";legacy.mkdir();(legacy/"proof.json").write_bytes(b"original")
        v=NativeP0Archive.create(legacy,self.root/"active",physical_floor=0)
        with v.cycle():pass
        source=self.root/"source";assets=source/"live-nba/assets";assets.mkdir(parents=True)
        (source/"adaptive-v2/inputs").mkdir(parents=True)
        LiveAnalysisLedger(source/"live-nba/nba-hybrid.sqlite")
        for index in range(10):(assets/f"extra-{index}.json").write_text('{"proof":"synthetic"}')
        dest=self.root/"result"
        with patch.multiple(b,OLD_FILES=3,OLD_BYTES=30,BATCH_FILES=3,BATCH_BYTES=64,MAX_SINGLE=32,RESERVE=0):
            with self.assertRaises(b.SnapshotDeferred):
                prepare(source,v.workspace,v.baseline_sha256,dest,max_batches=1)
            self.assertFalse((dest/"snapshot.json").exists())
            prepared=prepare(source,v.workspace,v.baseline_sha256,dest,resume=True)
        self.assertTrue(prepared["inputs"]["original_byte_limit_exceeded"])
        self.assertTrue(prepared["inputs"]["original_file_limit_exceeded"])
        self.assertEqual(prepared["inputs"]["files"],10)
        self.assertEqual(prepared["inputs"]["copied_bytes"],prepared["inputs"]["bytes"])
        checkout=Path(__file__).resolve().parents[1]
        sha=os.environ.get("ZEYNAL_RELEASE_SHA","").strip()
        if not __import__("re").fullmatch(r"[0-9a-f]{40}",sha):
            sha=subprocess.check_output(["git","rev-parse","HEAD"],cwd=checkout,text=True).strip()
        env=dict(os.environ,PYTHONPATH=str(checkout),ZEYNAL_RELEASE_SHA=sha,PYTHONDONTWRITEBYTECODE="1")
        cmd=[sys.executable,"-B","-c","import asyncio,sys; from hybrid_engine.runtime_snapshot_acceptance import first_turn; asyncio.run(first_turn(sys.argv[1]))",str(dest)]
        subprocess.run(cmd,env=env,cwd=checkout,timeout=60,check=True,capture_output=True,text=True)
        report=json.loads((dest/"first-turn.json").read_text())
        self.assertEqual(report["status"],"OFFLINE_FIRST_TURN_OBSERVED")
        self.assertEqual(report["provider_queries"],0)
        self.assertFalse(report["actual_telegram_delivery_verified"])
        self.assertEqual((legacy/"proof.json").read_bytes(),b"original")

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
