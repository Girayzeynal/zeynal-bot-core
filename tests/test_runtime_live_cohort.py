from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from p0_test_cleanup import SyntheticDirectory
from core.team_identity import digest
from hybrid_engine import runtime_live_cohort as m
from hybrid_engine.adaptive_data import FeatureStore,native_catalog
from hybrid_engine.boxes import url_for
from tests.test_hybrid_foundation import box_fixture
from tests.test_season_archive_audit import NOW

class LiveGenerationTests(TestCase):
    def setUp(self):
        temp=SyntheticDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.assets=self.root/"assets";self.assets.mkdir()
        self.store=FeatureStore(self.root/"inputs",[self.assets],lambda *a: self.fail("provider"))
        _,self.receipt=box_fixture()
        self.receipt["document"]["header"]["competitions"][0]["status"]["type"]["name"]="STATUS_FINAL"
        self.receipt["document_sha256"]=digest(self.receipt["document"])
        self.source=self.add(self.receipt,"first")
        self.adapter=m.LiveCohort(self.store)
        self.ingested=self.receipt["ingested_at_utc"]
    def add(self,receipt,name):
        p=self.assets/(name+".json");p.write_text(json.dumps(receipt))
        self.store.ingest(p,digest(receipt),"NBA",2026)
        return p
    def replay(self,cutoff):
        rows=self.adapter.cohort("NBA",2026,cutoff,compare=True)
        self.assertEqual(rows,self.store.cohort("NBA",2026,cutoff))
        return rows,self.adapter.last.copy()
    def test_warm_and_backward_real_selection(self):
        rows,first=self.replay(NOW)
        self.assertEqual(len(rows),1);self.assertGreater(first["physical_reads"],0)
        rows,warm=self.replay(NOW)
        self.assertEqual(warm["physical_reads"],0)
        earlier,meta=self.replay(self.ingested-1)
        self.assertEqual(earlier,[]);self.assertEqual(meta["physical_reads"],0)
    def test_late_box_appears_and_backward_hides_it(self):
        rows,_=self.replay(NOW)
        row=rows[0][0]
        box=self.store.boxes/"box-receipts"/(digest(dict(provider=row["provider"],url=url_for(row)))+".json")
        box.parent.mkdir(parents=True)
        receipt=dict(self.receipt,observed_at_utc=self.ingested+10,ingested_at_utc=self.ingested+11)
        box.write_text(json.dumps(receipt))
        rows,meta=self.replay(NOW)
        self.assertTrue(rows[0][0]["box"]["regulation_eligible"])
        self.assertEqual(meta["physical_reads"],1)
        rows,meta=self.replay(self.ingested+5)
        self.assertNotIn("box",rows[0][0])
    def test_new_conflicting_feed_is_not_hidden(self):
        self.replay(NOW)
        later=deepcopy(self.receipt);g=later["document"]["header"]["competitions"][0]
        g["date"]="2026-10-02T18:00:00Z"
        later.update(observed_at_utc=self.ingested+2*86400,ingested_at_utc=self.ingested+2*86400+1,
                     document_sha256=digest(later["document"]))
        self.add(later,"conflict")
        with self.assertRaisesRegex(ValueError,"ADAPTIVE_NATIVE_HISTORY_IDENTITY_CHANGED"):
            self.adapter.cohort("NBA",2026,NOW)
        self.assertIsNone(self.adapter.last)
    def test_in_place_edit_cannot_hit_old_memo(self):
        self.replay(NOW)
        self.source.write_text("{}")
        with self.assertRaisesRegex(ValueError,"ADAPTIVE_SOURCE_REFERENCE_PIN"):
            self.adapter.cohort("NBA",2026,NOW)
        self.assertEqual(self.adapter.memo.size,0)
    def test_change_between_selection_and_verify_refuses(self):
        original=m.Generation.verify
        def mutate(gen):
            self.source.write_text("{}")
            return original(gen)
        with patch.object(m.Generation,"verify",mutate):
            with self.assertRaisesRegex(ValueError,"LIVE_GENERATION_CHANGED"):
                self.adapter.cohort("NBA",2026,NOW)
    def test_no_mutation_of_existing_store(self):
        view=m.V3StoreView(self.store)
        self.assertIs(view.original,self.store)
        self.assertEqual(view.cohort("NBA",2026,NOW),self.store.cohort("NBA",2026,NOW))
        self.assertIs(type(self.store),FeatureStore)
