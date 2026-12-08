from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from p0_test_cleanup import SyntheticDirectory
from core.team_identity import digest
from hybrid_engine import runtime_cohort_cache as c,runtime_cohort_index as i
from hybrid_engine.adaptive_data import native_catalog
from hybrid_engine.boxes import url_for
from tests.test_hybrid_foundation import box_fixture
from tests.test_season_archive_audit import NOW

class IndexTests(TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.snap=self.root/"snapshot";self.data=self.snap/"data"
        self.inputs=self.data/"adaptive-v2/inputs";self.inputs.mkdir(parents=True)
        (self.inputs/"native").mkdir();(self.data/"live-nba/assets").mkdir(parents=True)
        self.evidence=self.snap/"evidence/feeds";self.evidence.mkdir(parents=True)
        self.out=self.root/"cohort-index-test";self.out.mkdir()
        self.manifest=dict(inputs=dict(nba_feed_count=0,original_file_pins={}))
        _,self.receipt=box_fixture()
        self.receipt["document"]["header"]["competitions"][0]["status"]["type"]["name"]="STATUS_FINAL"
        self.receipt["document_sha256"]=digest(self.receipt["document"])
        self.add_feed(self.receipt,"first")
        self.scope=i.scope_for("b"*64,2026,{"release_sha":"c"*40})
        self.ingested=self.receipt["ingested_at_utc"]

    def add_feed(self,receipt,name):
        source=self.data/"live-nba/assets"/("source-"+name+".json");source.write_text(json.dumps(receipt))
        native=native_catalog(receipt,"NBA",2026);fpin=digest(native["payload"]["fixtures"])
        ref=dict(path="/home/userland/old/live-nba/assets/"+source.name,sha256=digest(receipt),
                 league="NBA",year=2026,fixtures_sha256=fpin)
        feed="feed-"+digest(dict(league="NBA",year=2026,fixtures=fpin))+".json"
        old=self.evidence/feed;old.write_text(json.dumps(dict(payload=ref,sha256=digest(ref))))
        remap=dict(ref,path=str(source))
        (self.inputs/feed).write_text(json.dumps(dict(payload=remap,sha256=digest(remap))))
        self.manifest["inputs"]["original_file_pins"].update({
            "adaptive-v2/inputs/"+feed:c.raw_pin(old.read_bytes()),
            "live-nba/assets/"+source.name:c.raw_pin(source.read_bytes())})
        self.manifest["inputs"]["nba_feed_count"]+=1
        return source

    def reader(self):return c.FrozenInputs(self.snap,self.data,self.manifest)
    def original(self,cut):return c.roots(self.data).cohort("NBA",2026,cut)
    def replay(self,cut,strict=False):
        expected=self.original(cut)
        rows,meta=i.cached(self.reader(),self.out,self.scope,cut,expected_sha=digest(expected),strict=strict)
        self.assertEqual(rows,expected);return rows,meta

    def test_forward_and_backward_cutoff_reuses_only_eligible_feed(self):
        early,m=self.replay(self.ingested-1)
        self.assertEqual(early,[]);self.assertEqual(m["deferred_feeds"],1)
        self.assertEqual(m["normalized_feeds"],0);self.assertEqual(m["physical_reads"],3)
        rows,m=self.replay(NOW);self.assertEqual(len(rows),1)
        self.assertEqual(m["normalized_feeds"],1);self.assertEqual(m["physical_reads"],1)
        early,m=self.replay(self.ingested-1)
        self.assertEqual(early,[]);self.assertEqual(m["physical_reads"],0)
        rows,m=self.replay(NOW)
        self.assertEqual(m["reused_feeds"],1);self.assertEqual(m["physical_reads"],0)
        self.assertFalse(m["index_updated"])

    def test_box_availability_rechecked_after_later_normalization(self):
        row=self.original(NOW)[0][0]
        path=self.inputs/"boxes/box-receipts"/(digest(dict(provider=row["provider"],url=url_for(row)))+".json")
        path.parent.mkdir(parents=True)
        receipt=dict(self.receipt,observed_at_utc=self.ingested+10,ingested_at_utc=self.ingested+11)
        path.write_text(json.dumps(receipt))
        self.manifest["inputs"]["original_file_pins"][path.relative_to(self.data).as_posix()]=c.raw_pin(path.read_bytes())
        rows,m=self.replay(self.ingested+5)
        self.assertNotIn("box",rows[0][0]);self.assertEqual(m["deferred_boxes"],1)
        rows,m=self.replay(NOW)
        self.assertTrue(rows[0][0]["box"]["regulation_eligible"]);self.assertEqual(m["normalized_boxes"],1)
        self.assertEqual(m["physical_reads"],1)
        rows,m=self.replay(self.ingested+5)
        self.assertNotIn("box",rows[0][0]);self.assertEqual(m["physical_reads"],0)
        rows,m=self.replay(NOW)
        self.assertEqual(m["reused_boxes"],1);self.assertEqual(m["physical_reads"],0)

    def test_identity_conflict_is_not_hidden_by_index(self):
        later=deepcopy(self.receipt);g=later["document"]["header"]["competitions"][0]
        g["date"]="2026-10-02T18:00:00Z"
        later.update(observed_at_utc=self.ingested+2*86400,ingested_at_utc=self.ingested+2*86400+1,
                     document_sha256=digest(later["document"]))
        self.add_feed(later,"conflict")
        self.replay(self.ingested)
        with self.assertRaisesRegex(ValueError,"ADAPTIVE_NATIVE_HISTORY_IDENTITY_CHANGED"):self.original(NOW)
        with self.assertRaisesRegex(ValueError,"ADAPTIVE_NATIVE_HISTORY_IDENTITY_CHANGED"):
            i.cached(self.reader(),self.out,self.scope,NOW,expected_sha="0"*64)

    def test_metadata_changed_refused_even_at_earlier_cutoff(self):
        self.replay(NOW)
        p=self.data/"live-nba/assets/source-first.json";p.write_text("{}")
        with self.assertRaisesRegex(ValueError,"COHORT_METADATA_CHANGED"):
            i.cached(self.reader(),self.out,self.scope,self.ingested-1,expected_sha=digest([]))

    def test_strict_mode_reads_dependencies(self):
        self.replay(NOW);_,m=self.replay(NOW,strict=True)
        self.assertEqual(m["physical_reads"],3)

    def test_parity_failure_does_not_publish(self):
        with self.assertRaisesRegex(ValueError,"INDEX_COHORT_PARITY_FAILED"):
            i.cached(self.reader(),self.out,self.scope,NOW,expected_sha="0"*64)
        self.assertEqual(list(self.out.glob("index-*.sqlite")),[])

    def test_cached_index_refuses_changed_missing_box(self):
        rows,_=self.replay(NOW);row=rows[0][0]
        path=self.inputs/"boxes/box-receipts"/(digest(dict(provider=row["provider"],url=url_for(row)))+".json")
        path.parent.mkdir(parents=True);path.write_text("{}")
        with self.assertRaisesRegex(ValueError,"COHORT_MISSING_INPUT_APPEARED"):
            i.cached(self.reader(),self.out,self.scope,NOW,expected_sha=digest(rows))

    def test_cached_index_digest_tamper_refused(self):
        rows,_=self.replay(NOW)
        import sqlite3
        path=next(self.out.glob("index-*.sqlite"))
        with sqlite3.connect(path) as db:
            db.execute("UPDATE records SET raw=? WHERE kind='feed'",(b'{}',))
        with self.assertRaisesRegex(ValueError,"INDEX_CHECKPOINT_PIN"):
            i.cached(self.reader(),self.out,self.scope,NOW,expected_sha=digest(rows))


    def test_cutoff_memo_avoids_full_replay_but_validates_inputs(self):
        early,_=self.replay(self.ingested-1)
        later,_=self.replay(NOW)
        with patch.object(i.Index,"replay",side_effect=AssertionError("memo recompute")):
            rows,m=i.cached(self.reader(),self.out,self.scope,self.ingested-1,expected_sha=digest(early),memo=True)
        self.assertEqual(rows,early);self.assertTrue(m["cutoff_memo_hit"])
        self.assertEqual(m["physical_reads"],0);self.assertEqual(m["index_transactions"],0)
        self.assertGreater(m["metadata_stat_calls"],0)
        # Editing bytes in place does not change directory mtime. Must refuse.
        p=self.data/"live-nba/assets/source-first.json"
        before=p.parent.stat().st_mtime_ns
        p.write_bytes(p.read_bytes()+b" ")
        self.assertEqual(p.parent.stat().st_mtime_ns,before)
        with self.assertRaisesRegex(ValueError,"COHORT_METADATA_CHANGED"):
            i.cached(self.reader(),self.out,self.scope,self.ingested-1,expected_sha=digest(early),memo=True)

    def test_one_bulk_transaction_and_memo_tamper(self):
        import sqlite3
        rows,m=self.replay(NOW)
        self.assertEqual(m["index_transactions"],1)
        self.assertEqual(m["raw_hash_calls"],m["physical_reads"])
        path=next(self.out.glob("index-*.sqlite"))
        with sqlite3.connect(path) as db:
            db.execute("UPDATE records SET raw=? WHERE kind='memo'",(b'{}',))
        with self.assertRaisesRegex(ValueError,"INDEX_CHECKPOINT_PIN"):
            i.cached(self.reader(),self.out,self.scope,NOW,expected_sha=digest(rows),memo=True)


class PhasedAcceptanceTests(TestCase):
    def test_independent_journal_leases_and_real_total(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import Mock
        tmp=SyntheticDirectory();self.addCleanup(tmp.cleanup)
        out=Path(tmp.name)
        phases=(("EARLIER",100),("LATEST",200),("BACKWARD",100))
        def phase(name,at):
            return dict(status="COHORT_INDEX_PHASE_OBSERVED",phase=name,cutoff_utc=at,work_over_budget=False)
        def finish(records,start):
            return dict(phases=records,phase_budget_pass=not any(x["work_over_budget"] for x in records))
        instance=SimpleNamespace(out=out,phases=phases,phase=phase,finish=finish)
        seen=[]
        with patch.object(i,"Acceptance",return_value=instance):
            result=asyncio.run(i.run_phased(None,None,None,None,2026,seen.append))
        self.assertEqual([r["phase"] for r in result["phases"]],["EARLIER","LATEST","BACKWARD"])
        self.assertTrue(result["phase_budget_pass"])
        self.assertEqual(len(seen),3)
        for r in seen:
            self.assertEqual(r["stage"]["state"],"COMMITTED")
            self.assertFalse(r["stage"]["work_over_budget"])
        self.assertIsNone(seen[0]["stage"]["previous_completed_at_utc"])
        self.assertEqual(seen[1]["stage"]["previous_completed_at_utc"],seen[0]["stage"]["completed_at_utc"])
