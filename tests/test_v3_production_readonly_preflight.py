import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from scripts import v3_production_readonly_preflight as p

class ProductionPreflightTests(TestCase):
    def test_missing_db_never_created(self):
        with TemporaryDirectory() as root:
            path=Path(root).resolve()/"missing.sqlite"
            self.assertFalse(p.db_inventory(path)["present"])
            self.assertFalse(path.exists())

    def test_shape_and_league_counts_are_not_science_acceptance(self):
        with TemporaryDirectory() as root:
            path=Path(root).resolve()/"ledger.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE live_analysis_snapshots(league, fixture_id, model_digest, payload, sha256)")
                db.execute("CREATE TABLE live_analysis_commit_receipts(league, fixture_id, model_digest, snapshot_sha256)")
                db.execute("CREATE TABLE verified_analysis_results(fixture_id)")
                for league, fixture, body, pin in [
                    ("NBA","1",{k:None for k in p.NATIVE_FIELDS},"x"),
                    ("NBA","2",{},"y"),("EUROCUP","3",{},"z")]:
                    db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?)",
                               (league,fixture,"m",json.dumps(body),pin))
                    db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?)",
                               (league,fixture,"m",pin))
            before=path.read_bytes()
            r=p.db_inventory(path)
            self.assertTrue(r["schema_observed"])
            self.assertEqual(r["committed_sample_counts"],{"NBA":2,"EUROCUP":1})
            self.assertEqual(r["nba_native_field_rows"],1)
            self.assertEqual(r["nba_missing_native_fields"],1)
            self.assertTrue(r["native_shape_only_not_scientifically_audited"])
            self.assertEqual(path.read_bytes(),before)

    def test_missing_volume_refuses_before_ledger_open(self):
        with patch.dict("os.environ",{"FLY_APP_NAME":p.APP,"FLY_MACHINE_ID":"a123"}), \
             patch.object(p,"running_main",return_value=[(123,"4",{"ZEYNAL_RELEASE_SHA":"a"*40})]), \
             patch("os.path.ismount",return_value=False), \
             patch.object(p,"db_inventory") as read:
            r=p.inspect()
            self.assertEqual(r["status"],"PRODUCTION_VOLUME_NOT_OBSERVED")
            self.assertFalse(r["production_live_v3_worker_integration_verified"])
            read.assert_not_called()

    def test_symlink_refused(self):
        with TemporaryDirectory() as root:
            d=Path(root).resolve()
            path=d/"target";path.write_text("test")
            link=d/"link";link.symlink_to(path)
            self.assertFalse(p.db_inventory(link)["present"])
