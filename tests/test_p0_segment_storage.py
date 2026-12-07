"""Synthetic, offline tests; no native archive or provider access."""
import json
import multiprocessing as mp
from pathlib import Path
import tempfile
import unittest

from hybrid_engine.p0_segment_storage import SegmentStore, StorageRefused, sha256


def competing_writer(legacy, active, history, q):
    try:
        s = SegmentStore(legacy, active, history, active_cap=32768, history_cap=65536,
                         physical_floor=0)
        with s.reserve(100):
            q.put("unexpected")
    except StorageRefused as exc:
        q.put(str(exc))


class SegmentStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.legacy = self.root/"legacy"
        self.legacy.mkdir()
        self.active = self.root/"active"
        self.history = self.root/"history"
        self.old = self.legacy/"old.json"
        self.old.write_bytes(b"old")
        self.s = self.store()

    def tearDown(self):
        self.tmp.cleanup()

    def store(self, **kw):
        args = dict(active_cap=32768, history_cap=65536, physical_floor=0)
        args.update(kw)
        return SegmentStore(self.legacy,self.active,self.history,**args)

    def test_legacy_size_separate_and_read_when_full(self):
        self.old.write_bytes(b"x"*40000)
        self.assertEqual(self.s.read_verified("old.json",sha256(b"x"*40000)),b"x"*40000)
        with self.s.reserve(100) as r:
            pin = r.publish("new.json",b"new")
        self.assertEqual(self.s.read_verified("new.json",pin),b"new")
        (self.active/"orphan").write_bytes(b"x"*32768)
        with self.assertRaises(StorageRefused):
            with self.s.reserve(100):
                self.fail("unsafe reservation")
        self.assertEqual(self.s.read_verified("new.json",pin),b"new")
        self.assertEqual(self.old.read_bytes(),b"x"*40000)

    def test_legacy_unchanged_and_deduplicated(self):
        with self.s.reserve(100) as r:
            self.assertEqual(r.publish("old.json",b"old"),sha256(b"old"))
        self.assertEqual(list(self.history.glob("*.json")),[])
        with self.s.reserve(100) as r:
            with self.assertRaises(StorageRefused):
                r.publish("old.json",b"different")
        self.assertEqual(self.old.read_bytes(),b"old")

    def test_immutable_segment_and_manifest(self):
        with self.s.reserve(100) as r:
            pin = r.publish("receipts/x.json",b"receipt")
        path = next(self.history.glob("*.json"))
        before = path.read_bytes()
        with self.s.reserve(100) as r:
            self.assertEqual(r.publish("receipts/x.json",b"receipt"),pin)
        with self.s.reserve(100) as r:
            with self.assertRaises(StorageRefused):
                r.publish("receipts/x.json",b"conflict")
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(list(self.active.iterdir()),[])
        row=json.loads(before); row["size"]+=1
        path.write_text(json.dumps(row))
        with self.assertRaises(StorageRefused):
            self.s.read_verified("receipts/x.json",pin)

    def test_reserve_fails_before_caller_io(self):
        for s in (self.store(active_cap=1024), self.store(history_cap=1024),
                  self.store(history_files=1), self.store(physical_floor=10**30)):
            with self.assertRaises(StorageRefused):
                with s.reserve(100):
                    self.fail("caller I/O must not start")

    def test_cross_process_reservation(self):
        ctx=mp.get_context("spawn"); q=ctx.Queue()
        with self.s.reserve(100):
            p=ctx.Process(target=competing_writer,args=(self.legacy,self.active,self.history,q))
            p.start()
            try:
                self.assertEqual(q.get(timeout=10),"P0_STORAGE_RESERVATION_BUSY")
            finally:
                p.join(10)
                if p.is_alive():
                    p.terminate(); p.join()
            self.assertEqual(p.exitcode,0)
        with self.s.reserve(100) as r:
            r.publish("after.json",b"ok")

    def test_oversize_and_spent_ticket(self):
        with self.s.reserve(1) as r:
            with self.assertRaises(StorageRefused):
                r.publish("large.json",b"ab")
            with self.assertRaises(StorageRefused):
                r.publish("retry.json",b"a")
        self.assertEqual(list(self.history.glob("*.json")),[])
        with self.assertRaises(StorageRefused):
            r.publish("late.json",b"a")

    def test_invalid_keys_and_root_overlap(self):
        for key in ("../old.json","/old.json","a/../old.json","a//b","."):
            with self.assertRaises(StorageRefused):
                self.s.read_verified(key,sha256(b"old"))
        with self.assertRaises(StorageRefused):
            SegmentStore(self.legacy,self.legacy/"cache",self.history,
                         active_cap=100,history_cap=100)
        self.assertFalse((self.legacy/"cache").exists())

    def test_symlink_refused(self):
        (self.legacy/"alias").symlink_to(self.old)
        with self.assertRaises(StorageRefused):
            self.s.read_verified("alias",sha256(b"old"))
        (self.active/"alias").symlink_to(self.old)
        with self.assertRaises(StorageRefused):
            with self.s.reserve(10):
                self.fail("symlink must block")

if __name__ == "__main__":
    unittest.main()
