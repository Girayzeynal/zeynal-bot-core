from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import hashlib,json
from hybrid_engine import runtime_live_audit as a
from hybrid_engine import runtime_live_cohort as c
from hybrid_engine.runtime_live_evidence import prior_witness,PRIOR,PRIOR_RELEASE

class FastAcceptanceTests(TestCase):
    def test_shared_raw_read_and_canonical_binding(self):
        with TemporaryDirectory() as d:
            root=Path(d).resolve()
            raw=b'{"value":1}';(root/"a.json").write_bytes(raw)
            gen=c.Generation(SimpleNamespace(root=root))
            reader=a.VerifiedReader(gen,root)
            pin=reader.raw_pin("a.json")
            self.assertEqual(pin["sha256"],hashlib.sha256(raw).hexdigest())
            self.assertEqual(reader.raw_pin("a.json"),pin)
            self.assertEqual(reader.read(dict(file="a.json",sha256=c.digest({"value":1}))),{"value":1})
            self.assertEqual(gen.reads,1)
            self.assertEqual(reader.hash_calls,1)
            with self.assertRaisesRegex(ValueError,"AUDIT_ASSET_PIN"):
                reader.read(dict(file="a.json",sha256="0"*64))
    def test_raw_revalidation_detects_change(self):
        with TemporaryDirectory() as d:
            root=Path(d).resolve();p=root/"a.json";p.write_bytes(b"{}")
            gen=c.Generation(SimpleNamespace(root=root));reader=a.VerifiedReader(gen,root)
            reader.raw_pin(p.name);p.write_bytes(b"[]")
            with self.assertRaisesRegex(ValueError,"LIVE_GENERATION_CHANGED"):gen.verify()
    def test_exact_prior_witness_only(self):
        with TemporaryDirectory() as d:
            p=Path(d).resolve()/"prior.json"
            r=dict(release_sha=PRIOR_RELEASE,historical_replay=False,production_changed=False,provider_queries=0,
                status="CURRENT_STAGING_V3_CANARY_DEFERRED",cohort=dict(PRIOR,reference_parity=True))
            p.write_text(json.dumps(r));self.assertEqual(prior_witness(p),PRIOR)
            r["cohort"]["cohort_sha256"]="0"*64;p.write_text(json.dumps(r))
            with self.assertRaisesRegex(ValueError,"CANARY_PRIOR_REFERENCE_PIN"):prior_witness(p)
    def test_skip_reference_requires_generation_and_clock_interval(self):
        store=SimpleNamespace()
        adapter=c.LiveCohort(store)
        selected=SimpleNamespace(replay=lambda at:[],clock_complete=True,clock_max=100,counts={})
        gen=SimpleNamespace(verify=lambda:"generation",reads=0,bytes=0,used={})
        witness=dict(cutoff_utc=150,generation_sha256="generation",cohort_sha256=c.digest([]))
        with patch.object(c,"Generation",return_value=gen),patch.object(c,"Selection",return_value=selected):
            adapter.cohort("NBA",2026,200,witness=witness)
            self.assertTrue(adapter.last["reference_parity"])
            self.assertIsNone(adapter.last["reference_seconds"])
            selected.clock_max=160
            adapter.cohort("NBA",2026,200,witness=witness)
            self.assertFalse(adapter.last["reference_parity"])
            selected.clock_max=100;witness["generation_sha256"]="different"
            adapter.cohort("NBA",2026,200,witness=witness)
            self.assertFalse(adapter.last["reference_parity"])


    def test_verified_historical_row_transfers_and_warm_reuses(self):
        with TemporaryDirectory() as d:
            root=Path(d).resolve();assets=root/"source/assets";assets.mkdir(parents=True)
            db=root/"source/ledger.sqlite";db.write_bytes(b"ledger")
            scratch=root/"audit";scratch.mkdir()
            raw=b'{"value":1}';(assets/"a.json").write_bytes(raw)
            ref=dict(file="a.json",sha256=c.digest({"value":1}))
            snapshot=dict(input_asset=ref,prepared_asset=ref,source_assets=[ref])
            snapsha=c.digest(snapshot)
            source_audit=dict(snapshot_sha256=snapsha,status="VERIFIED_WITH_LIMITATIONS",
                frozen_history_features_reconstructed=True,replay_only=False)
            row=dict(source_audit=source_audit,input_profile=dict(snapshot_sha256=snapsha),calibration_inputs={})
            historical=SimpleNamespace(row=lambda _:row,
                expected=lambda name:dict(size=len(raw),sha256=hashlib.sha256(raw).hexdigest()))
            def prepare(*args,**kwargs):
                return dict(before="ledger",integrity="ok",jobs=[(0,snapshot)],rows=[{}])
            def finish(path,p,rows,**kwargs):
                self.assertEqual(rows,[row])
                return dict(database_bytes_unchanged=True,performance_status="READ_ONLY_NATIVE_VERIFIED")
            with patch.object(a,"implementation",return_value="a"*64), \
                 patch.object(a,"ledger_identity",return_value=("ledger",1)), \
                 patch.object(a.plan,"prepare",side_effect=prepare), \
                 patch.object(a.plan,"finish",side_effect=finish), \
                 patch.object(a.prediction_audit,"audit_snapshot",side_effect=AssertionError("scientific rerun")):
                adapter=a.LiveAudit(scratch,db,assets,historical=historical)
                adapter.run()
                self.assertEqual(adapter.last["status"],"LIVE_AUDIT_COMPLETE")
                self.assertEqual(adapter.last["transferred_rows"],1)
                self.assertEqual(adapter.last["raw_hash_calls"],1)
                self.assertEqual(adapter.last["physical_reads"],1)
                adapter.run()
                self.assertEqual(adapter.last["reused_rows"],1)
                self.assertEqual(adapter.last["physical_reads"],0)
                # A changed asset must no longer be admitted by the old row.
                (assets/"a.json").write_bytes(b'{"value":2}')
                with self.assertRaisesRegex(AssertionError,"scientific rerun"):adapter.run()
