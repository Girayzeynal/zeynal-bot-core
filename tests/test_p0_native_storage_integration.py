"""Synthetic native compatibility generation; no live source calls."""
from pathlib import Path
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine.data_agent_live import LiveDataAgent, DISK_CAP, PER_CYCLE
from hybrid_engine.p0_automatic_sources import P0AutomaticSources, SharedRosterCache
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused, sha256


URL="https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261206&limit=1000"
MISS=URL.replace("20261206","20261207")


def dump(path,value):
    path.write_text(json.dumps(value,sort_keys=True,allow_nan=False)+"\n")


def receipt(url,now):
    d={"events":[]}
    return dict(provider="ESPN",source_url=url,status="DOCUMENT_RECEIVED",http_status=200,
                observed_at_utc=now-1,ingested_at_utc=now-1,document=d,document_sha256=digest(d))


def seed(root,r):
    d=r["document"];p=digest(d)
    dump(root/"receipts"/("document-"+p+".json"),d)
    env=dict(format="AGENT_SOURCE_ENVELOPE_V1",original_sha256=digest(r),document_sha256=p,
             receipt={k:v for k,v in r.items() if k!="document"})
    dump(root/"receipts"/("source-"+digest(env)+".json"),env)


class NativeP0Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.legacy=self.root/"legacy";self.legacy.mkdir()
        (self.legacy/"receipts").mkdir();(self.legacy/"roster").mkdir()
        self.now=int(time.time());seed(self.legacy,receipt(URL,self.now))
    def tearDown(self):self.tmp.cleanup()

    def create(self,**kw):
        return NativeP0Archive.create(self.legacy,self.root/"workspace",physical_floor=0,**kw)

    def test_exact_256_mib_legacy_cache_hit_and_new_append(self):
        # Real logical size; padding is not a source record and must survive.
        sizes=sum(p.stat().st_size for p in self.legacy.rglob("*") if p.is_file())
        pad=self.legacy/"receipts"/"historical-padding.bin"
        with pad.open("wb") as f:f.truncate(DISK_CAP-6144-sizes)
        before={p.relative_to(self.legacy).as_posix():p.stat().st_size for p in self.legacy.rglob("*") if p.is_file()}
        old=LiveDataAgent(self.legacy,fetcher=lambda *a:self.fail("old guard must refuse"))
        old.nba_p0_strict=True;old._disk()
        self.assertEqual(old._native("ESPN",URL)["status"],"NBA_P0_STORAGE_RESERVE_NO_REQUEST")
        view=self.create()
        calls=[]
        def fake(p,u):calls.append(u);return receipt(u,self.now)
        with view.cycle():
            a=LiveDataAgent(view.root,archive_view=view,fetcher=fake,clock=lambda:self.now)
            a.nba_p0_strict=True;a._disk()
            self.assertEqual(a.bytes,0)
            self.assertEqual(a.fetch("ESPN",URL),receipt(URL,self.now))
            self.assertEqual(a.calls,0)
            self.assertEqual(a.fetch("ESPN",MISS)["status"],"DOCUMENT_RECEIVED")
            self.assertEqual(a.calls,1);self.assertEqual(calls,[MISS])
        reopened=NativeP0Archive(view.workspace,view.baseline_sha256)
        with reopened.cycle():
            a=LiveDataAgent(reopened.root,archive_view=reopened,fetcher=lambda *a:self.fail("cache miss"))
            a.nba_p0_strict=True
            self.assertEqual(a.fetch("ESPN",MISS)["source_url"],MISS)
            self.assertEqual(a.calls,0)
        self.assertEqual(before,{p.relative_to(self.legacy).as_posix():p.stat().st_size for p in self.legacy.rglob("*") if p.is_file()})
        self.assertEqual(len(list(view.segments.glob("segment-*.json"))),1)

    def test_full_active_cache_first_and_fail_before_native(self):
        view=self.create(active_cap=2*1024*1024)
        calls=[]
        with view.cycle():
            a=LiveDataAgent(view.root,archive_view=view,fetcher=lambda *x:calls.append(x))
            a.nba_p0_strict=True;a._disk()
            self.assertEqual(a.fetch("ESPN",URL)["status"],"DOCUMENT_RECEIVED")
            self.assertEqual(a.fetch("ESPN",MISS)["status"],"NBA_P0_STORAGE_RESERVE_NO_REQUEST")
            self.assertEqual(a._roster_get("https://official.nba.com/nba-injury-report-2026-27-season/",deadline=0)["status"],"NBA_P0_STORAGE_RESERVE_NO_REQUEST")
            self.assertEqual(a.calls,0);self.assertEqual(calls,[])

    def test_cycle_lock_and_unsealed_refusal(self):
        view=self.create()
        reopened=NativeP0Archive(view.workspace,view.baseline_sha256)
        with view.cycle():
            with self.assertRaisesRegex(StorageRefused,"RESERVATION_BUSY"):
                with reopened.cycle():self.fail("overlapping cycle")
        (view.root/"receipts"/"unsealed.json").write_bytes(b"evidence")
        with self.assertRaisesRegex(StorageRefused,"UNSEALED"):
            with reopened.cycle():self.fail("unsealed accepted")
        self.assertEqual((view.root/"receipts"/"unsealed.json").read_bytes(),b"evidence")

    def test_auto_uses_view_and_budget_and_keeps_old_reader_layout(self):
        view=self.create()
        original=dict(league="NBA",fixture_id="test-game",season="2026/2027",
            fixture_start_utc=self.now+3600,provider_fixture_ids=["123"],
            home=dict(provider_id="1",official_name="Home"),away=dict(provider_id="2",official_name="Away"))
        seen=[]
        class Agent(LiveDataAgent):
            def nba_p0_targets(s,day,pairs):
                seen.append(s.fetch("ESPN",URL));return 2026,[dict(canonical_id="test-game",
                    start_ts_utc=original["fixture_start_utc"],provider_fixture_ids=["123"],
                    home_team_id="1",away_team_id="2")]
            def nba_p0_rosters(s,*args,**kw):return []
            def nba_p0_history(s,*args,**kw):return {}
        def factory(root,**kw):
            return Agent(root,fetcher=lambda *a:self.fail("network"),**kw)
        shared=SharedRosterCache(view.root/"roster",clock=lambda:self.now)
        src=P0AutomaticSources(view.root,shared,clock=lambda:self.now,agent_factory=factory,archive_view=view)
        with patch("hybrid_engine.p0_automatic_sources.fresh_review",return_value=None):
            r=src.prepare(original)
        self.assertEqual(r["actual_cycle_requests"],0)
        self.assertEqual(r["request_limit"],PER_CYCLE)
        self.assertEqual(len(seen),1)
        self.assertEqual(r["status"],"P0_AUTO_ROSTER_EVIDENCE_INCOMPLETE")
        with self.assertRaisesRegex(ValueError,"NATIVE_VIEW_REQUIRED"):
            LiveDataAgent(view.root)

    def test_budget_and_owner_guard(self):
        view=self.create()
        called=[]
        with view.cycle():
            a=LiveDataAgent(view.root,archive_view=view,fetcher=lambda *x:called.append(x))
            with self.assertRaisesRegex(ValueError,"NBA_ONLY"):
                a._native("ESPN",MISS)
            a.nba_p0_strict=True;a.calls=PER_CYCLE
            self.assertEqual(a._native("ESPN",MISS)["status"],"AGENT_CYCLE_BUDGET")
            self.assertEqual(a._roster_get("https://official.nba.com/",deadline=0)["status"],"AGENT_CYCLE_BUDGET")
            self.assertEqual(a.fetch("ESPN",URL)["status"],"DOCUMENT_RECEIVED")
            self.assertEqual(a.calls,PER_CYCLE)
            self.assertEqual(called,[])
        with self.assertRaisesRegex(StorageRefused,"CYCLE_RESERVATION_REQUIRED"):
            a.fetch("ESPN",URL)
        with self.assertRaisesRegex(ValueError,"RESEARCH_COLLECTOR_ONLY"):
            a.result_transport("ESPN",URL)
        self.assertEqual(called,[])

    def test_legacy_pin_and_original_bytes(self):
        view=self.create()
        old=next((self.legacy/"receipts").glob("document-*.json"))
        copy=view.root/"receipts"/old.name
        content=old.read_bytes()
        copy.chmod(0o600);copy.write_bytes(b"tamper")
        with self.assertRaisesRegex(StorageRefused,"NATIVE_PIN"):
            with view.cycle():self.fail("tampered legacy")
        self.assertEqual(old.read_bytes(),content)

if __name__=="__main__":unittest.main()
