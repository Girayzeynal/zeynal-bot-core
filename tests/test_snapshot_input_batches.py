"""Bounded snapshot input copy tests, no network or live archive."""
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
import sqlite3
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine import snapshot_input_batches as b
from hybrid_engine.runtime_snapshot_acceptance import copy_inputs,prepare
from hybrid_engine.p0_segment_storage import NativeP0Archive

class BatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.source=self.root/"source";self.data=self.root/"data";self.ev=self.root/"evidence"
        self.data.mkdir();self.ev.mkdir()
        for name in b.ROOTS:(self.source/name).mkdir(parents=True)
        for i in range(7):(self.source/b.ROOTS[0]/f"f{i}.json").write_bytes(b"x"*10)
        for i in range(3):(self.source/b.ROOTS[1]/f"g{i}.json").write_bytes(b"y"*10)
    def tearDown(self):self.tmp.cleanup()

    def policy(self):
        return patch.multiple(b,OLD_FILES=3,OLD_BYTES=30,BATCH_FILES=3,BATCH_BYTES=25,MAX_SINGLE=20,RESERVE=0)
    def test_over_both_old_limits_completes_all_batches(self):
        events=[]
        with self.policy():
            report=copy_inputs(self.source,self.data,self.ev,progress=events.append)
        self.assertTrue(report["original_file_limit_exceeded"])
        self.assertTrue(report["original_byte_limit_exceeded"])
        self.assertEqual(report["files"],10);self.assertEqual(report["bytes"],100)
        self.assertEqual(report["copied_bytes"],100);self.assertEqual(report["batches"],5)
        self.assertEqual(len(report["original_file_pins"]),10)
        self.assertTrue(all(x["batch_files"]<=3 and x["batch_bytes"]<=25 for x in events[1:]))
    def test_defer_resume_frozen_membership_and_no_recopy(self):
        with self.policy():
            with self.assertRaises(b.SnapshotDeferred) as caught:
                copy_inputs(self.source,self.data,self.ev,max_batches=2)
            self.assertEqual(caught.exception.report["cursor"],4)
            # Later append is not part of the frozen snapshot.
            (self.source/b.ROOTS[0]/"later.json").write_bytes(b"new")
            with patch.object(b,"copy_atomic",wraps=b.copy_atomic) as copied:
                result=copy_inputs(self.source,self.data,self.ev)
            self.assertEqual(copied.call_count,6)
            self.assertEqual(result["files"],10)
            self.assertFalse((self.data/b.ROOTS[0]/"later.json").exists())
    def test_interrupted_batch_adopts_exact_atomic_target(self):
        original=b.copy_atomic
        count=0
        def interrupted(*a,**kw):
            nonlocal count
            value=original(*a,**kw);count+=1
            if count==2:raise RuntimeError("synthetic interrupt after rename")
            return value
        with self.policy():
            with patch.object(b,"copy_atomic",side_effect=interrupted):
                with self.assertRaises(RuntimeError):copy_inputs(self.source,self.data,self.ev)
            report=copy_inputs(self.source,self.data,self.ev)
        self.assertEqual(report["files"],10);self.assertEqual(report["copied_bytes"],100)
    def test_checkpoint_tamper_refuses_without_copying_more(self):
        with self.policy():
            with self.assertRaises(b.SnapshotDeferred):copy_inputs(self.source,self.data,self.ev,max_batches=1)
            target=next((self.data/b.ROOTS[1]).glob("*.json"))
            target.write_bytes(b"z"*10)
            with self.assertRaisesRegex(ValueError,"COMMITTED_FILE_PIN"):
                copy_inputs(self.source,self.data,self.ev)
    def test_window_budget_defers_deterministic_suffix(self):
        with self.policy(),patch.multiple(b,WINDOW_BYTES=35,WINDOW_FILES=3):
            events=[]
            for cursor in (3,6,9):
                with self.assertRaises(b.SnapshotDeferred) as caught:
                    copy_inputs(self.source,self.data,self.ev,progress=events.append)
                r=caught.exception.report
                self.assertEqual(r["reason"],"WINDOW_COPY_BUDGET")
                self.assertEqual(r["cursor"],cursor)
                self.assertEqual(r["window_copied_bytes"],30)
                self.assertEqual(r["deferred_files"],10-cursor)
                self.assertEqual(r["deferred_bytes"],100-10*cursor)
            final=copy_inputs(self.source,self.data,self.ev,progress=events.append)
            self.assertEqual(final["copied_bytes"],100)
            self.assertEqual(final["first_window_bytes"],30)
            self.assertTrue(all(x["window_copied_bytes"]<=35 for x in events if x["status"]=="SNAPSHOT_COPY_PROGRESS"))
    def test_diagnose_names_oversize_and_bad_json_without_aborting(self):
        with self.policy():
            (self.source/b.ROOTS[0]/"large.json").write_bytes(b"x"*21)
            r=b.diagnose(self.source,check_content=True)
            self.assertEqual(r["oversized_files_count"],1)
            self.assertEqual(r["largest_files"][0]["file"],"live-nba/assets/large.json")
            self.assertEqual(r["invalid_json_count"],10)
            self.assertEqual(r["content_checked_files"],10)
            self.assertEqual(r["content_check"],"JSON_SYNTAX_ONLY")
            with self.assertRaisesRegex(ValueError,"large.json"):
                copy_inputs(self.source,self.data,self.ev)
    def test_source_mutation_refused(self):
        with self.policy():
            with self.assertRaises(b.SnapshotDeferred):copy_inputs(self.source,self.data,self.ev,max_batches=1)
            (self.source/b.ROOTS[0]/"f6.json").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError,"FROZEN_INPUT_CHANGED"):
                copy_inputs(self.source,self.data,self.ev)
    def test_physical_reserve_defers_without_copying(self):
        from types import SimpleNamespace
        with self.policy(),patch.object(b.os,"statvfs",return_value=SimpleNamespace(f_bavail=0,f_frsize=4096,f_favail=0)):
            with self.assertRaises(b.SnapshotDeferred) as caught:copy_inputs(self.source,self.data,self.ev)
        self.assertEqual(caught.exception.report["reason"],"PHYSICAL_RESERVE")
        self.assertEqual(caught.exception.report["cursor"],0)
    def test_prepare_resume_keeps_original_database_and_segment_cut(self):
        from live_analysis_ledger import LiveAnalysisLedger
        LiveAnalysisLedger(self.source/"live-nba/nba-hybrid.sqlite")
        legacy=self.root/"legacy";legacy.mkdir();(legacy/"proof.json").write_bytes(b"old")
        view=NativeP0Archive.create(legacy,self.root/"active",physical_floor=0)
        with view.cycle():pass
        dest=self.root/"snapshot"
        with self.policy():
            with self.assertRaises(b.SnapshotDeferred):
                prepare(self.source,view.workspace,view.baseline_sha256,dest,max_batches=1)
            self.assertFalse((dest/"snapshot.json").exists())
            with patch("hybrid_engine.runtime_snapshot_acceptance.online_backup",side_effect=AssertionError("recopy")),patch(
                "hybrid_engine.runtime_snapshot_acceptance.clone_segment",side_effect=AssertionError("recopy")):
                r=prepare(self.source,view.workspace,view.baseline_sha256,dest,resume=True)
        self.assertEqual(r["status"],"CONSISTENT_COMPONENT_SNAPSHOT_PASS")
        self.assertEqual(r["inputs"]["files"],10)
        self.assertEqual((legacy/"proof.json").read_bytes(),b"old")

if __name__=="__main__":unittest.main()
