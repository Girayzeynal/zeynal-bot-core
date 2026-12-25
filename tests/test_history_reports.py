"""Regression tests for per-fixture history isolation; synthetic SQLite only."""
import hashlib
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from hybrid_engine.history_reports import read_history
from ledger_reports import LedgerReports
from tests.test_ledger_reports import fixture
from tests.test_season_archive_audit import START


def test_history_keeps_valid_fixture_and_excludes_corrupt_fixture_without_mutation():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        _, game = fixture(path, settled=False)
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, START-500, "{}", "0"*64))
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, "0"*64, START-400))
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        report = read_history(LedgerReports(path), "NBA")
        after = hashlib.sha256(path.read_bytes()).hexdigest()
        assert before == after
        assert report["status"] == "VERIFIED_LIVE_REPORT"
        assert [row["fixture_id"] for row in report["forecasts"]] == [game["canonical_id"]]
        assert report["rejected_fixture_groups"] == 1
        assert report["partial_archive"] is True


def test_history_missing_archive_is_read_only_and_not_created():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "missing.sqlite"
        report = read_history(LedgerReports(path), "NBA")
        assert report["status"] == "ARCHIVE_UNAVAILABLE"
        assert not path.exists()


def test_history_rejects_symlinked_archive():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "real.sqlite"
        fixture(path, settled=False)
        link = Path(tmp) / "link.sqlite"
        link.symlink_to(path)
        try:
            read_history(LedgerReports(link), "NBA")
        except ValueError as exc:
            assert "SYMLINK" in str(exc)
        else:
            raise AssertionError("symlinked history database accepted")


def test_history_counts_rejection_reasons_by_code():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        _, game = fixture(path, settled=False)
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, START-500, "{}", "0"*64))
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, "0"*64, START-400))
        report = read_history(LedgerReports(path), "NBA")
        assert report["rejected_fixture_groups"] == 1
        assert sum(report["rejected_reasons"].values()) == 1
        (code,) = report["rejected_reasons"]
        assert code.isupper() and " " not in code          # a reader code, never record contents


def test_unknown_uppercase_message_is_reported_by_type_only():
    from hybrid_engine import history_reports
    class Reader(LedgerReports):
        def read(self, league=None, fixture_id=None):
            raise ValueError("SECRET_PAYLOAD_TEXT_FROM_A_RECORD")   # upper case, but not a reader code
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        fixture(path, settled=False)
        report = read_history(Reader(path), "NBA")
    assert report["rejected_reasons"] == {"ValueError": 1}
    assert "SECRET" not in repr(report)
    assert "SECRET_PAYLOAD_TEXT_FROM_A_RECORD" not in history_reports.KNOWN_REJECTION_CODES


def test_known_codes_cover_every_literal_reader_code():
    # Keeps the allowlist in step with the readers: every REPORT_* string literal (either quote
    # style) in the three reader files is listed. Not a complete inventory of every error: codes
    # built at run time or named otherwise are not seen here; they are shown by exception type
    # only (see test_unknown_uppercase_message_is_reported_by_type_only), never by message.
    import re as _re
    from hybrid_engine.history_reports import KNOWN_REJECTION_CODES
    root = Path(__file__).resolve().parents[1]
    codes = set()
    for name in ("ledger_reports.py", "hybrid_engine/runtime_reports.py", "hybrid_engine/report_exclusions.py"):
        codes |= set(_re.findall(r"""['"](REPORT_[A-Z0-9_]+)['"]""", (root / name).read_text()))
    assert {"REPORT_EXCLUSION_LIST_INVALID", "REPORT_NATIVE_FINAL_REQUIRED"} <= codes   # double-quoted in report_exclusions
    assert codes <= KNOWN_REJECTION_CODES, sorted(codes - KNOWN_REJECTION_CODES)


def test_runtime_reader_still_rejects_a_broken_seal_and_names_it():
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "history.sqlite"
        _, game = fixture(path, settled=False)
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, START-500, "{}", "0"*64))
            db.execute("INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)",
                       ("NBA", "corrupt-fixture", "b"*64, "0"*64, START-400))
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        report = read_history(RuntimeLedgerReports(path), "NBA")
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert [row["fixture_id"] for row in report["forecasts"]] == [game["canonical_id"]]
    assert report["rejected_fixture_groups"] == 1
    assert report["rejected_reasons"] == {"LIVE_SNAPSHOT_HASH_MISMATCH": 1}


def test_pinned_reader_rejects_production_quarter_shape_and_names_it():
    # The live 25.12 /history cause: production dict quarters make the pinned metrics raise
    # TypeError, so every settled match was hidden; the runtime reader shows them.
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    from tests.test_accuracy_runtime_reader import DICT_PERIODS, ledger
    with TemporaryDirectory() as tmp:
        path = ledger(Path(tmp) / "dict.sqlite", DICT_PERIODS)
        pinned = read_history(LedgerReports(path), "NBA")
        runtime = read_history(RuntimeLedgerReports(path), "NBA")
    assert (pinned["rejected_fixture_groups"], pinned["rejected_reasons"], pinned["forecasts"]) == (1, {"TypeError": 1}, [])
    assert (runtime["rejected_fixture_groups"], runtime["rejected_reasons"], len(runtime["forecasts"])) == (0, {}, 1)
