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
