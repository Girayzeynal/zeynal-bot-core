"""Synthetic proof of guarded writer integration, no network."""
from pathlib import Path
import time
import hashlib
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused
from hybrid_engine.p0_automatic_sources import SharedRosterCache, SharedRosterReview, P0AutomaticSources
from hybrid_engine.current_roster import PREFIX

class GuardedWriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.legacy=self.root/'legacy';self.legacy.mkdir()
        self.old=self.legacy/'proof.json';self.old.write_bytes(b'old')
        self.view=NativeP0Archive.create(self.legacy,self.root/'workspace',physical_floor=0)
    def tearDown(self):self.tmp.cleanup()
    def test_guarded_roster_source_and_failure_publication(self):
        v=self.view;now=int(time.time());cache=SharedRosterCache(v.root/'roster',clock=lambda:now)
        P0AutomaticSources(v.root,cache,archive_view=v)
        with self.assertRaises(ValueError):SharedRosterReview(cache)
        body=b'{}';url=PREFIX+'summary?event=123';calls=[]
        def get(url,*,deadline,**kw):
            calls.append(url)
            return dict(status='RECEIVED',url=url,http_status=200,body=body,
                body_sha256=hashlib.sha256(body).hexdigest(),started_at_utc=now,observed_at_utc=now)
        reviewer=SharedRosterReview(cache,getter=get,clock=lambda:now,abort_cycle=True)
        with self.assertRaises(StorageRefused):reviewer._get(url,time.monotonic()+10)
        with v.cycle():
            receipt=reviewer._get(url,time.monotonic()+10)
            self.assertEqual(receipt['body'],body)
            self.assertEqual(reviewer._get(url,time.monotonic()+10),receipt)
            cache.note_failure(dict(status='SOURCE_HTTP_ERROR',http_status=429),url=PREFIX+'summary?event=456')
            v.publish_native(v.root/'roster'/'test.pdf',b'%PDF-synthetic')
        self.assertEqual(calls,[url])
        self.assertEqual(len(list(v.segments.iterdir())),1)
        self.assertEqual(list(v.active.iterdir()),[])
        with v.cycle():pass
        self.assertEqual(self.old.read_bytes(),b'old')
    def test_untracked_write_is_not_sealed(self):
        v=self.view
        with self.assertRaisesRegex(StorageRefused,'UNTRACKED_NATIVE_WRITE'):
            with v.cycle():(v.root/'untracked.json').write_bytes(b'preserve')
        self.assertEqual((v.root/'untracked.json').read_bytes(),b'preserve')
        self.assertEqual(list(v.segments.iterdir()),[])
        with self.assertRaises(StorageRefused):
            with v.cycle():pass

if __name__=='__main__':unittest.main()
