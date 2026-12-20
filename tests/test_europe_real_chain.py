"""Real Europe archive -> live ledger -> native result validation chain."""
from datetime import datetime, timezone
import json
import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from ledger_reports import LedgerReports
from live_analysis_ledger import LiveAnalysisLedger
from hybrid_engine.ledger_result_probe import classify_result
from season_archive_inventory import archive_catalog
from tests.test_release_integration import live_payload
from tests.test_season_archive_audit import euro, NOW, START


EURO_YEAR = 2026


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _build_europe_chain(path, **game_overrides):
    game = euro()
    game.update(utcDate=_iso(START), **game_overrides)
    document = {"total": 1, "data": [game]}
    with patch("time.time", return_value=NOW):
        bundle = archive_catalog(
            document,
            provider="EUROLEAGUE_LIVE",
            competition_code="E",
            season_start_year=EURO_YEAR,
            observed_at_utc=NOW - 1,
            ingested_at_utc=NOW,
        )

    fixture_row = bundle["payload"]["fixtures"][0]
    ledger = LiveAnalysisLedger(path)
    payload = live_payload(START)
    payload.update(
        league="EUROLEAGUE",
        season=f"{EURO_YEAR}/{EURO_YEAR + 1}",
        fixture_id=fixture_row["canonical_id"],
        scope="REGULATION_ONLY",
        model_digest="0" * 64,
        model_version="SYNTHETIC_EURO_CHAIN_TEST",
        provider_fixture_ids=list(fixture_row["provider_fixture_ids"]),
        fixture_start_utc=fixture_row["start_ts_utc"],
        input_clocks=[
            dict(
                observed_at_utc=START - 102,
                ingested_at_utc=START - 101,
            )
        ],
    )
    payload["home"].update(
        provider_id=fixture_row["home_team_id"],
        official_name="Synthetic Home",
    )
    payload["away"].update(
        provider_id=fixture_row["away_team_id"],
        official_name="Synthetic Away",
    )
    with patch("time.time", return_value=START - 100):
        ledger.commit(payload)
    with patch("time.time", return_value=NOW):
        ledger.reconcile(bundle, trusted_sha256=bundle["sha256"])
    return fixture_row


class EuropeRealChainTests(TestCase):
    VARIANTS = {
        "no_id": {},
        "numeric_id": {"id": 12345},
        "null_id": {"id": None},
        "unrelated_id": {"id": "UNRELATED"},
    }

    def _run(self, overrides):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "europe-real-chain.sqlite"
            fixture_row = _build_europe_chain(path, **overrides)
            service = LedgerReports(path)
            with sqlite3.connect(path) as db:
                raw, pin = db.execute(
                    "SELECT payload, sha256 FROM verified_analysis_results "
                    "WHERE league='EUROLEAGUE'"
                ).fetchone()
                snapshot_raw, snapshot_pin, league, fixture_id, model = db.execute(
                    "SELECT payload, sha256, league, fixture_id, model_digest "
                    "FROM live_analysis_snapshots WHERE league='EUROLEAGUE'"
                ).fetchone()

            forecast = LiveAnalysisLedger._decode(
                snapshot_raw,
                snapshot_pin,
                expected=(league, fixture_id, model),
            )
            stored = json.loads(raw)["source_fixture"]
            with patch("time.time", return_value=NOW):
                verdict = classify_result(service, raw, pin, forecast)
            return fixture_row, stored, verdict

    def test_chain_fixture_is_built_from_native_europe_source(self):
        fixture_row, stored, verdict = self._run({})
        self.assertEqual(len(stored), 1)
        self.assertEqual(
            stored[0]["identifier"],
            fixture_row["provider_fixture_ids"][0],
        )
        self.assertEqual(verdict[0], "verified", verdict)

    def test_native_id_shadowing_variants_are_not_silently_misidentified(self):
        for name, overrides in self.VARIANTS.items():
            with self.subTest(variant=name):
                fixture_row, stored, verdict = self._run(overrides)
                if name == "no_id":
                    self.assertEqual(len(stored), 1)
                    self.assertEqual(verdict[0], "verified", verdict)
                else:
                    self.assertEqual(stored, [])
                    self.assertEqual(verdict[0], "invalid", verdict)
                    self.assertEqual(
                        verdict[1],
                        "REPORT_NATIVE_FINAL_REQUIRED/NO_FIXTURE_MATCH",
                        verdict,
                    )


def _variant_tests(name, overrides):
    def stored_source_contains_expected_game(self):
        fixture_row, stored, _ = self._run(overrides)
        self.assertEqual(
            len(stored),
            1,
            f"{name}: source_fixture beklenen oyunu içermiyor",
        )
        self.assertEqual(
            stored[0]["identifier"],
            fixture_row["provider_fixture_ids"][0],
            f"{name}: saklanan oyun beklenen karşılaşma değil",
        )

    def real_validation_verifies(self):
        _, _, verdict = self._run(overrides)
        self.assertEqual(
            verdict[0],
            "verified",
            f"{name}: {verdict}",
        )

    return stored_source_contains_expected_game, real_validation_verifies


# Separate unittest methods keep each raw provider shape visible in pytest -q.
for _name, _overrides in EuropeRealChainTests.VARIANTS.items():
    _stored, _verified = _variant_tests(_name, _overrides)
    setattr(
        EuropeRealChainTests,
        f"test_stored_source_fixture_{_name}",
        _stored,
    )
    setattr(
        EuropeRealChainTests,
        f"test_real_validation_{_name}",
        _verified,
    )
