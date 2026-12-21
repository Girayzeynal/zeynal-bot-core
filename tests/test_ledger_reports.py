"""Read-only command integration on isolated synthetic SQLite files."""
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from core.team_identity import digest
from ledger_reports import LedgerReports, accuracy_command, compare_command, render_accuracy, render_compare
from hybrid_engine.ledger_report_diagnostics import (
    report_failure, cohort_inventory, accuracy_command as diagnostic_accuracy_command,
)
from hybrid_engine.runtime_reports import RuntimeLedgerReports, _is_legacy_empty_source
from hybrid_engine.ledger_result_probe import (
    classify_result, render as render_result_summary, tally, verdict_row,
)
from hybrid_engine.ledger_shape_diag import (
    identity_diff, quarters_shape, shape_key,
)
from hybrid_engine.production_parity import accuracy_command as production_accuracy_command
from live_analysis_ledger import LiveAnalysisLedger
from prediction_ledger import PredictionLedger, PredictionRecord
from season_archive_inventory import archive_catalog
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import nba, NOW, START


def fixture(path, *, settled=True, models=1):
    PredictionLedger(str(path)).record_prediction(PredictionRecord('legacy','NBA',START-9999,100,100,None))
    ledger=LiveAnalysisLedger(path)
    with patch('time.time',return_value=NOW):
        b=archive_catalog({'events':[nba()]},provider='ESPN',observed_at_utc=NOW-1,ingested_at_utc=NOW)
    g=b['payload']['fixtures'][0]
    for i in range(models):
        p=live_payload(START);p.update(fixture_id=g['canonical_id'],scope='REGULATION_ONLY',model_digest=str(i)*64,
            model_version='SYNTHETIC_V'+str(i),input_clocks=[dict(observed_at_utc=START-102,ingested_at_utc=START-101)])
        p['home']['official_name']='Synthetic Home';p['away']['official_name']='Synthetic Away'
        with patch('time.time',return_value=START-100+i):ledger.commit(p)
    if settled:
        with patch('time.time',return_value=NOW):ledger.reconcile(b,trusted_sha256=b['sha256'])
    return ledger,g


class ReadOnlyLedgerTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.path=Path(self.tmp.name)/'test.sqlite'

    def test_missing_database_is_not_created(self):
        report=LedgerReports(self.path).read();self.assertEqual(report['status'],'ARCHIVE_UNAVAILABLE')
        self.assertFalse(self.path.exists())

    def test_legacy_only_is_not_labeled_verified_live(self):
        PredictionLedger(str(self.path))
        self.assertEqual(LedgerReports(self.path).read()['status'],'NO_VERIFIED_LIVE_SCHEMA')

    def test_settled_native_final_and_commit_proofs_produce_descriptive_metrics_only(self):
        fixture(self.path,models=2);r=LedgerReports(self.path).read('NBA')
        self.assertEqual(r['unique_fixtures'],1);self.assertEqual(len(r['groups']),2)
        self.assertTrue(all(g['n']==1 and g['team_mae']==7 for g in r['groups']))
        self.assertFalse(r['research_backtests_included']);self.assertNotIn('%',render_accuracy(r))

    def test_reads_are_idempotent_and_do_not_modify_any_sqlite_bytes(self):
        fixture(self.path);before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        service=LedgerReports(self.path)
        for _ in range(3):self.assertEqual(service.read('NBA')['groups'][0]['n'],1)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)

    def test_read_only_cohort_inventory_counts_missing_receipts_with_left_join(self):
        fixture(self.path, models=2)
        with sqlite3.connect(self.path) as db:
            db.execute('DROP TRIGGER live_receipt_no_delete')
            db.execute("DELETE FROM live_analysis_commit_receipts WHERE model_digest=?", ('0'*64,))
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        report=cohort_inventory(LedgerReports(self.path))
        row=report['leagues']['NBA']
        self.assertEqual(report['status'],'READ_ONLY_COHORT_INVENTORY')
        self.assertEqual(row['total_forecasts'],2)
        self.assertEqual(row['matching_receipts'],1)
        self.assertEqual(row['missing_receipts'],1)
        self.assertEqual(row['verified_finals'],1)
        self.assertEqual(row['result_predictions']['verified'],1)
        self.assertEqual(row['result_fixtures']['verified_only'],1)
        self.assertEqual(row['result_predictions']['invalid'],0)
        self.assertEqual(
            row["quarter_shapes"], {"SYNTHETIC_V1|None": 1}
        )
        self.assertTrue(report['query_read_only'])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)

    def test_safe_error_codes_preserve_validation_category_without_exception_text(self):
        code,stage=report_failure(ValueError('COMMIT_PROOF_CONFLICT'))
        self.assertEqual(code,'REPORT_COMMIT_PROOF_CONFLICT')
        self.assertEqual(stage,'commit_receipt_validation')
        code,stage=report_failure(ValueError('NATIVE_SCORE_CONFLICT'))
        self.assertEqual(code,'REPORT_NATIVE_SCORE_CONFLICT')
        self.assertEqual(stage,'native_final_validation')
        code,stage=report_failure(sqlite3.OperationalError('SECRET_DATABASE_PATH'))
        self.assertEqual(code,'REPORT_SQLITE_READ_FAILED')
        self.assertNotIn('SECRET',code)

    def test_pending_forecasts_have_no_fabricated_accuracy(self):
        fixture(self.path,settled=False);r=LedgerReports(self.path).read('NBA')
        self.assertEqual(r['pending'],1);self.assertEqual(r['groups'],[])
        self.assertIn('Başarı oranı ve kalibrasyon hesaplanamadı',render_accuracy(r))
        self.assertIn('Tek kayıtlı model',render_compare(r))

    def test_provider_id_lookup_filters_same_fixture_and_league(self):
        fixture(self.path,models=2);service=LedgerReports(self.path)
        self.assertEqual(len(service.read('NBA','401000123')['forecasts']),2)
        self.assertEqual(service.read('EUROLEAGUE','401000123')['forecasts'],[])
        self.assertEqual(len(service.read('NBA','nonexistent')['forecasts']),0)

    def test_tampered_result_with_recomputed_local_hash_still_requires_native_scores(self):
        fixture(self.path)
        with sqlite3.connect(self.path) as db:
            db.execute('DROP TRIGGER analysis_result_no_update')
            raw=db.execute('SELECT payload FROM verified_analysis_results').fetchone()[0]
            p=json.loads(raw);p['actual'][0]=999
            db.execute('UPDATE verified_analysis_results SET payload=?,sha256=?',(json.dumps(p),digest(p)))
        with self.assertRaisesRegex(ValueError,'NATIVE_SCORE_CONFLICT'):LedgerReports(self.path).read()

    def test_tampered_commit_receipt_is_excluded_by_error_not_counted(self):
        fixture(self.path)
        with sqlite3.connect(self.path) as db:
            db.execute('DROP TRIGGER live_receipt_no_update');db.execute('UPDATE live_analysis_commit_receipts SET snapshot_sha256=?',('bad',))
        with self.assertRaisesRegex(ValueError,'COMMIT_PROOF_CONFLICT'):LedgerReports(self.path).read()

    def test_unconfirmed_snapshot_and_research_table_are_not_included(self):
        fixture(self.path,settled=False)
        with sqlite3.connect(self.path) as db:
            db.execute('DROP TRIGGER live_receipt_no_delete');db.execute('DELETE FROM live_analysis_commit_receipts')
            db.execute('CREATE TABLE research_results (score INTEGER)');db.execute('INSERT INTO research_results VALUES(999)')
        self.assertEqual(LedgerReports(self.path).read()['forecasts'],[])

    def test_unknown_league_and_symlink_are_refused(self):
        fixture(self.path)
        with self.assertRaises(ValueError):LedgerReports(self.path).read('unknown')
        p=self.path.parent/'link.sqlite';p.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError,'SYMLINK'):LedgerReports(p).read()


class ReportCommandTests(IsolatedAsyncioTestCase):
    async def test_registered_commands_dispatch_to_read_only_service(self):
        with TemporaryDirectory() as tmp:
            with patch.dict(os.environ,{'TELEGRAM_BOT_TOKEN':'123456:SYNTHETIC_ONLY','API_SPORTS_KEY':''}):
                main=importlib.import_module('main');engine=main.Faz23Engine
                with patch.object(main,'Faz23Engine',lambda:engine(str(Path(tmp)/'faz23.sqlite'))):app=main.build_app()
            names={n for hs in app.handlers.values() for h in hs for n in h.commands}
            self.assertTrue({'nba','analyze','accuracy','compare'}<=names)
            path=Path(tmp)/'test.sqlite';fixture(path);app.bot_data['ledger_reports']=LedgerReports(path)
            reply=AsyncMock();update=SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply))
            await accuracy_command(update,SimpleNamespace(args=['NBA'],application=app))
            await compare_command(update,SimpleNamespace(args=['NBA','401000123'],application=app))
            self.assertIn('MAE',reply.call_args_list[0].args[0]);self.assertIn('Tek kayıtlı model',reply.call_args_list[1].args[0])

    async def test_europe_success_runs_bounded_read_only_inventory(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic-europe-report.sqlite"
            fixture(path)
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            reader = RuntimeLedgerReports(path)
            reply = AsyncMock()
            update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply))
            app = SimpleNamespace(bot_data={"ledger_reports": reader})
            context = SimpleNamespace(application=app)
            await diagnostic_accuracy_command(update, context, league="EUROLEAGUE")
            rendered = "\n".join(call.args[0] for call in reply.call_args_list)
            self.assertIn("Salt-okunur kohort (EUROLEAGUE", rendered)
            self.assertIn("karar/MAE girdisi değildir", rendered)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    async def test_usage_and_invalid_data_do_not_expose_exception_details(self):
        reply=AsyncMock();update=SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply))
        await compare_command(update,SimpleNamespace(args=[],application=None))
        self.assertIn('Kullanım',reply.call_args.args[0])
        service=SimpleNamespace(read=lambda *args:(_ for _ in ()).throw(sqlite3.OperationalError('SECRET_MUST_NOT_APPEAR')))
        ctx=SimpleNamespace(args=[],application=SimpleNamespace(bot_data={'ledger_reports':service}))
        await production_accuracy_command(update,ctx)
        self.assertNotIn('SECRET_MUST_NOT_APPEAR',reply.call_args.args[0])
        self.assertIn('REPORT_SQLITE_READ_FAILED',reply.call_args.args[0])
        self.assertIn('Aşama: archive_read',reply.call_args.args[0])



class LedgerIntegrityRegressionTests(TestCase):
    """Regression coverage for index identity, source pins, and orphan rows."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "integrity-regression.sqlite"
        self.ledger, _ = fixture(self.path)

    def test_cohort_inventory_enforces_python_side_deadline(self):
        clock = {"now": 0.0}

        def advance_during_classification(*args, **kwargs):
            clock["now"] = 3.0
            return ("verified", "OK", {})

        with patch(
            "hybrid_engine.ledger_report_diagnostics.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            with patch(
                "hybrid_engine.ledger_report_diagnostics.classify_result",
                side_effect=advance_during_classification,
            ):
                with self.assertRaisesRegex(
                    ValueError, "REPORT_INVENTORY_TIMEOUT"
                ):
                    cohort_inventory(LedgerReports(self.path))

    def test_integrity_rejects_snapshot_database_key_payload_identity_mismatch(self):
        with sqlite3.connect(self.path) as db:
            db.execute(
                """
                INSERT INTO live_analysis_snapshots
                    (league,fixture_id,model_digest,created_utc,payload,sha256)
                SELECT league,fixture_id || '-DB-KEY-MISMATCH',model_digest,
                       created_utc,payload,sha256
                FROM live_analysis_snapshots
                WHERE league='NBA'
                """
            )
        with self.assertRaisesRegex(
            ValueError, "SNAPSHOT_INDEX_PAYLOAD_CONFLICT"
        ):
            self.ledger.integrity()

    def test_integrity_rejects_native_source_hash_mismatch(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER analysis_result_no_update")
            raw = db.execute(
                "SELECT payload FROM verified_analysis_results"
            ).fetchone()[0]
            record = json.loads(raw)
            record["source_fixture"].append({"id": "SYNTHETIC_TAMPER"})
            # Deliberately retain source_fixture_sha256; refresh only outer pin.
            db.execute(
                "UPDATE verified_analysis_results SET payload=?,sha256=?",
                (json.dumps(record, sort_keys=True), digest(record)),
            )
        with self.assertRaisesRegex(
            ValueError, "RESULT_SOURCE_HASH_MISMATCH"
        ):
            self.ledger.integrity()

    def test_cohort_inventory_counts_orphan_result_without_snapshot(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER live_analysis_no_delete")
            db.execute("DROP TRIGGER live_receipt_no_delete")
            db.execute("DELETE FROM live_analysis_snapshots")
            db.execute("DELETE FROM live_analysis_commit_receipts")
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        report = cohort_inventory(LedgerReports(self.path))
        row = report["leagues"]["NBA"]
        self.assertEqual(row["result_rows"], 1)
        self.assertEqual(row["orphan_result_rows"], 1)
        self.assertEqual(row["result_predictions"]["missing"], 1)
        self.assertTrue(report["query_read_only"])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_cohort_inventory_counts_orphan_receipt_without_snapshot(self):
        with sqlite3.connect(self.path) as db:
            db.execute(
                """
                INSERT INTO live_analysis_commit_receipts
                    (league,fixture_id,model_digest,snapshot_sha256,completed_utc)
                VALUES(?,?,?,?,?)
                """,
                ("NBA", "ORPHAN-FIXTURE", "f" * 64, "a" * 64, NOW - 10),
            )
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        report = cohort_inventory(LedgerReports(self.path))
        row = report["leagues"]["NBA"]
        self.assertEqual(row["receipt_rows"], 2)
        self.assertEqual(row["orphan_receipt_rows"], 1)
        self.assertTrue(report["query_read_only"])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_shared_final_is_classified_once_per_model_but_counted_once_per_fixture(self):
        # Two model forecasts share one native final; each prediction must be
        # classified while fixture/result-row inventory remains deduplicated.
        self.ledger, _ = fixture(self.path.parent / "multi-snapshot.sqlite", models=2)
        path = self.path.parent / "multi-snapshot.sqlite"
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        report = cohort_inventory(LedgerReports(path))
        row = report["leagues"]["NBA"]
        self.assertEqual(row["total_forecasts"], 2)
        self.assertEqual(row["matching_receipts"], 2)
        self.assertEqual(row["result_rows"], 1)
        self.assertEqual(row["result_predictions"]["verified"], 2)
        self.assertEqual(row["result_fixtures"]["verified_only"], 1)
        self.assertTrue(report["query_read_only"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)


class NativeResultProbeTests(TestCase):
    """Exercise the classifier against the real archive_catalog implementation."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "probe.sqlite"
        fixture(self.path)
        self.service = LedgerReports(self.path)
        with sqlite3.connect(self.path) as db:
            self.raw, self.pin = db.execute(
                "SELECT payload,sha256 FROM verified_analysis_results "
                "WHERE league='NBA'"
            ).fetchone()
            snapshot_raw, snapshot_pin, league, fixture_id, model = db.execute(
                "SELECT payload,sha256,league,fixture_id,model_digest "
                "FROM live_analysis_snapshots WHERE league='NBA'"
            ).fetchone()
        self.forecast = LiveAnalysisLedger._decode(
            snapshot_raw, snapshot_pin,
            expected=(league, fixture_id, model),
        )

    def _classify_mutation(self, mutate):
        record = json.loads(self.raw)
        mutate(record)
        record["source_fixture_sha256"] = digest(record["source_fixture"])
        raw = json.dumps(record, separators=(",", ":"), sort_keys=True)
        with patch("time.time", return_value=NOW):
            return classify_result(
                self.service, raw, digest(record), self.forecast)

    def test_real_archive_catalog_accepts_native_final(self):
        with patch("time.time", return_value=NOW):
            verdict = classify_result(
                self.service, self.raw, self.pin, self.forecast)
        self.assertEqual(verdict[0], "verified")
        self.assertEqual(verdict[1], "OK")

    def test_real_archive_catalog_explains_non_completed_fixture(self):
        def mutate(record):
            event = record["source_fixture"][0]
            for status in (
                event["status"]["type"],
                event["competitions"][0]["status"]["type"],
            ):
                status.update(state="pre", completed=False, name="STATUS_SCHEDULED")
        verdict = self._classify_mutation(mutate)
        self.assertEqual(verdict[1], "REPORT_NATIVE_FINAL_REQUIRED/NOT_COMPLETED")

    def test_real_archive_catalog_explains_missing_periods(self):
        def mutate(record):
            event = record["source_fixture"][0]
            for competitor in event["competitions"][0]["competitors"]:
                competitor["linescores"] = None
        verdict = self._classify_mutation(mutate)
        self.assertEqual(verdict[1], "REPORT_NATIVE_FINAL_REQUIRED/NO_PERIODS")

    def test_real_archive_catalog_explains_canonical_fixture_mismatch(self):
        def mutate(record):
            event = record["source_fixture"][0]
            event["date"] = "2026-10-26T23:00:00Z"
        verdict = self._classify_mutation(mutate)
        self.assertEqual(verdict[1], "REPORT_NATIVE_FINAL_REQUIRED/NO_FIXTURE_MATCH")

    def test_no_fixture_match_reports_canonical_identity_difference(self):
        def mutate(record):
            event = record["source_fixture"][0]
            event["date"] = "2026-10-26T23:00:00Z"
        verdict = self._classify_mutation(mutate)
        self.assertEqual(
            verdict[1],
            "REPORT_NATIVE_FINAL_REQUIRED/NO_FIXTURE_MATCH",
        )
        self.assertEqual(
            verdict[2]["identity"]["label"],
            "DIFFERS_start_ts_utc",
        )
        self.assertEqual(
            verdict[2]["identity"]["provider_id_candidates"], 1,
        )

    def test_shape_labels_are_bounded_and_do_not_expose_values(self):
        self.assertEqual(
            quarters_shape({"home": [1, 2, 3, 4], "away": [5, 6, 7, 8]}),
            "dict:home_away(list[4]:flat,list[4]:flat)",
        )
        self.assertEqual(
            shape_key("V3", [[1, 2], [3, 4]]),
            "V3|list[2x2]",
        )
        self.assertEqual(
            shape_key("V3", list(range(20))),
            "V3|list[20]:flat:truncated",
        )

    def test_identity_diff_checks_all_candidates_and_strict_types(self):
        forecast = {
            "provider_fixture_ids": ["EU2026_1"],
            "fixture_start_utc": 100,
            "home": {"provider_id": "H"},
            "away": {"provider_id": "A"},
        }
        context = {
            "provider": "EUROLEAGUE_LIVE",
            "league": "EuroLeague",
            "season_start_year": 2026,
        }
        fixtures = [
            {
                "provider_fixture_ids": ["EU2026_1"],
                "provider": "EUROLEAGUE_LIVE",
                "league": "EuroLeague",
                "season_start_year": 2026,
                "start_ts_utc": 101,
                "home_team_id": "H",
                "away_team_id": "A",
            },
            {
                "provider_fixture_ids": ["EU2026_1"],
                "provider": "EUROLEAGUE_LIVE",
                "league": "EuroLeague",
                "season_start_year": 2026,
                "start_ts_utc": 100,
                "home_team_id": "H",
                "away_team_id": "A",
            },
        ]
        label, detail = identity_diff(fixtures, forecast, context)
        self.assertEqual(label, "COMPARED_FIELDS_EQUAL_UNEXPLAINED")
        self.assertEqual(detail["provider_id_candidates"], 2)
        self.assertEqual(detail["candidates_differing"], {"start_ts_utc": 1})
        fixtures[1]["start_ts_utc"] = "100"
        label, detail = identity_diff(fixtures, forecast, context)
        self.assertEqual(label, "TYPE_MISMATCH_start_ts_utc")

    def test_identity_diff_rejects_duplicate_provider_ids_without_raising(self):
        label, detail = identity_diff(
            [], {"provider_fixture_ids": ["x", "x"]},
            {"provider": "P", "league": "L", "season_start_year": 2026},
        )
        self.assertEqual(label, "EMPTY_PAYLOAD")
        label, detail = identity_diff(
            [{}], {"provider_fixture_ids": ["x", "x"]},
            {"provider": "P", "league": "L", "season_start_year": 2026},
        )
        self.assertEqual(label, "FORECAST_PROVIDER_IDS_MALFORMED")

    def test_real_archive_catalog_identifies_native_score_conflict(self):
        def mutate(record):
            record["final_with_ot"][0] += 1
        verdict = self._classify_mutation(mutate)
        self.assertEqual(verdict[1], "REPORT_NATIVE_SCORE_CONFLICT")
        self.assertIn("final_scores", verdict[2]["fields"])

    def test_probe_failure_preserves_original_result_verdict_and_location(self):
        class BrokenService:
            def _result(self, raw, pin, forecast):
                raise ValueError("REPORT_NATIVE_FINAL_REQUIRED")

        with patch(__name__ + ".archive_catalog", side_effect=RuntimeError("probe")):
            verdict = classify_result(
                BrokenService(), self.raw, self.pin, self.forecast)
        self.assertEqual(verdict[1], "REPORT_NATIVE_FINAL_REQUIRED")
        self.assertEqual(verdict[2]["probe_failed"], "RuntimeError")
        self.assertIn("_result:", verdict[2]["at"])

    def test_missing_and_invalid_sibling_predictions_are_both_retained(self):
        rows = [
            verdict_row("NBA", "fixture-A", ("missing", "NO_RESULT_ROW", {})),
            verdict_row("NBA", "fixture-A", (
                "invalid", "REPORT_NATIVE_SCORE_CONFLICT",
                {"fields": ["final_scores"], "at": "ledger.py:_result:42"},
            )),
        ]
        result = tally(rows)["NBA"]
        self.assertEqual(result["predictions"]["missing"], 1)
        self.assertEqual(
            result["predictions"]["invalid"]["REPORT_NATIVE_SCORE_CONFLICT"], 1)
        self.assertEqual(result["fixtures"]["mixed"], 1)
        self.assertEqual(result["fixtures"]["with_verified"], 0)
        self.assertEqual(result["fields"]["final_scores"], 1)
        self.assertIn("REPORT_NATIVE_SCORE_CONFLICT", "\n".join(
            render_result_summary({"NBA": result})))

    def test_identity_labels_are_rendered_as_bounded_counts(self):
        rows = [
            verdict_row("EUROLEAGUE", "fixture-X", (
                "invalid", "REPORT_NATIVE_FINAL_REQUIRED/NO_FIXTURE_MATCH",
                {"identity": {"label": "DIFFERS_start_ts_utc",
                              "provider_id_candidates": 2}},
            )),
        ]
        summary = tally(rows)
        rendered = "\n".join(render_result_summary(summary))
        self.assertIn("kimlik teşhisi: DIFFERS_start_ts_utc 1", rendered)
        self.assertNotIn("fixture-X", rendered)

    def test_verified_and_invalid_sibling_counts_fixture_as_verified(self):
        rows = [
            verdict_row("NBA", "fixture-C", (
                "verified", "OK", {},
            )),
            verdict_row("NBA", "fixture-C", (
                "invalid", "UNCODED_TypeError", {"at": "ledger.py:_result:42"},
            )),
        ]
        result = tally(rows)["NBA"]
        self.assertEqual(result["fixtures"]["mixed"], 1)
        self.assertEqual(result["fixtures"]["with_verified"], 1)

    def test_fixture_aggregation_is_independent_of_row_order(self):
        rows = [
            verdict_row("NBA", "fixture-B", ("missing", "NO_RESULT_ROW", {})),
            verdict_row("NBA", "fixture-B", ("invalid", "UNCODED_TypeError", {})),
        ]
        forward = tally(rows)["NBA"]["fixtures"]
        reverse = tally(list(reversed(rows)))["NBA"]["fixtures"]
        self.assertEqual(forward, reverse)
        self.assertEqual(forward["mixed"], 1)



class RuntimeAccuracyReaderSelectionTests(TestCase):
    def test_europe_production_reader_is_wrapped_by_runtime_report_reader(self):
        from hybrid_engine.ledger_report_diagnostics import _runtime_accuracy_reader
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.sqlite"
            selected = _runtime_accuracy_reader(SimpleNamespace(path=path), "EUROLEAGUE")
            self.assertIsInstance(selected, RuntimeLedgerReports)
            self.assertEqual(selected.path, path)

    def test_nba_accuracy_keeps_the_original_pinned_reader(self):
        from hybrid_engine.ledger_report_diagnostics import _runtime_accuracy_reader
        reader = SimpleNamespace(path=Path("nba.sqlite"))
        self.assertIs(_runtime_accuracy_reader(reader, "NBA"), reader)

    def test_existing_europe_runtime_reader_is_reused(self):
        from hybrid_engine.ledger_report_diagnostics import _runtime_accuracy_reader
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        with TemporaryDirectory() as tmp:
            reader = RuntimeLedgerReports(Path(tmp) / "report.sqlite")
            self.assertIs(_runtime_accuracy_reader(reader, "EUROCUP"), reader)


class LegacyEmptySourceRuntimeReportTests(TestCase):
    """Opt-in disclosure is narrow; every other native-result failure stays fatal."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "legacy-empty-source.sqlite"
        fixture(self.path)

    def _rewrite_result(self, mutate, *, replace_pin=True):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER analysis_result_no_update")
            rowid, raw = db.execute(
                "SELECT rowid,payload FROM verified_analysis_results LIMIT 1"
            ).fetchone()
            record = json.loads(raw)
            mutate(record)
            encoded = json.dumps(record, separators=(",", ":"), sort_keys=True)
            pin = digest(record) if replace_pin else "incorrect-result-pin"
            db.execute(
                "UPDATE verified_analysis_results SET payload=?,sha256=? WHERE rowid=?",
                (encoded, pin, rowid),
            )

    def test_default_reader_remains_fail_closed_for_empty_source(self):
        self._rewrite_result(
            lambda record: record.update(
                source_fixture=[], source_fixture_sha256=digest([])))
        with self.assertRaisesRegex(ValueError, "REPORT_NATIVE_FINAL_REQUIRED"):
            RuntimeLedgerReports(self.path).read("NBA")

    def test_nba_empty_source_remains_fail_closed_even_with_europe_opt_in(self):
        self._rewrite_result(
            lambda record: record.update(
                source_fixture=[], source_fixture_sha256=digest([])))
        with self.assertRaisesRegex(ValueError, "REPORT_NATIVE_FINAL_REQUIRED"):
            RuntimeLedgerReports(self.path).read(
                "NBA", tolerate_legacy_empty_source=True)

    def test_empty_source_signature_is_narrow_and_requires_exact_error(self):
        empty = json.dumps({"source_fixture": []})
        self.assertTrue(
            _is_legacy_empty_source(ValueError("REPORT_NATIVE_FINAL_REQUIRED"), empty)
        )
        self.assertFalse(
            _is_legacy_empty_source(ValueError("REPORT_NATIVE_SCORE_CONFLICT"), empty)
        )
        self.assertFalse(
            _is_legacy_empty_source(
                ValueError("REPORT_NATIVE_FINAL_REQUIRED"),
                json.dumps({"source_fixture": [{"id": "nonempty"}]}),
            )
        )
        self.assertFalse(
            _is_legacy_empty_source(ValueError("REPORT_NATIVE_FINAL_REQUIRED"), "{bad")
        )

    def test_nonempty_unmatched_native_source_is_not_suppressed(self):
        def mismatch(record):
            source = record["source_fixture"]
            source[0]["id"] = "999999999"
            record["source_fixture_sha256"] = digest(source)
        self._rewrite_result(mismatch)
        with self.assertRaisesRegex(ValueError, "provider_id_conflict"):
            RuntimeLedgerReports(self.path).read(
                "NBA", tolerate_legacy_empty_source=True)

    def test_wrong_result_pin_is_not_suppressed(self):
        self._rewrite_result(
            lambda record: record.update(
                source_fixture=[], source_fixture_sha256=digest([])),
            replace_pin=False,
        )
        with self.assertRaisesRegex(ValueError, "REPORT_RESULT_PIN_OR_SCOPE"):
            RuntimeLedgerReports(self.path).read(
                "NBA", tolerate_legacy_empty_source=True)

    def test_malformed_result_json_is_not_suppressed(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER analysis_result_no_update")
            db.execute(
                "UPDATE verified_analysis_results SET payload=?,sha256=?",
                ("{malformed", "not-a-valid-record-pin"),
            )
        with self.assertRaises(ValueError):
            RuntimeLedgerReports(self.path).read(
                "NBA", tolerate_legacy_empty_source=True)

    def test_clean_result_output_schema_is_unchanged_by_default(self):
        base = RuntimeLedgerReports(self.path).read("NBA")
        self.assertNotIn("native_final_unverified", base)
        opted_in = RuntimeLedgerReports(self.path).read(
            "NBA", tolerate_legacy_empty_source=True)
        self.assertEqual(opted_in["native_final_unverified"], {})
        self.assertEqual(base["groups"], opted_in["groups"])
        self.assertEqual(base["pending"], opted_in["pending"])
