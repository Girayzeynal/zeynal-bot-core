import unittest
from types import SimpleNamespace

from hybrid_engine.evidence_consensus import (
    MAX_EVIDENCE_SOURCES, APPROVED_OBSERVATION_SOURCES, source_inventory,
    summarize_observations, summarize_market_coverage,
)


class EvidenceConsensusTests(unittest.TestCase):
    def test_two_independent_approved_sources_agree_on_exact_entity_and_value(self):
        rows = [
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="NBA_OFFICIAL_PDF"),
        ]
        result = summarize_observations(
            rows, entity_fields=("fixture_id", "team_id", "player_id"), value_field="status")
        self.assertEqual(result["status"], "MULTI_SOURCE_CONSENSUS")
        self.assertEqual(result["entities"][0]["status"], "CONSENSUS")
        self.assertEqual(result["entities"][0]["source_count"], 2)
        self.assertEqual(result["unapproved_source_count"], 0)

    def test_conflict_is_not_resolved_by_majority(self):
        rows = [
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", team_id="h", player_id="p1", status="AVAILABLE", source="NBA_OFFICIAL_PDF"),
        ]
        result = summarize_observations(
            rows, entity_fields=("fixture_id", "team_id", "player_id"), value_field="status")
        self.assertEqual(result["entities"][0]["status"], "CONFLICT")
        self.assertIsNone(result["entities"][0]["value"])
        self.assertEqual(result["counts"]["CONFLICT"], 1)

    def test_one_source_is_explicitly_unconfirmed(self):
        result = summarize_observations([
            dict(fixture_id="f1", player_id="p1", status="OUT", source="NBA_OFFICIAL_PDF")
        ], entity_fields=("fixture_id", "player_id"), value_field="status")
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["entities"][0]["status"], "SINGLE_SOURCE_UNCONFIRMED")

    def test_duplicate_rows_from_one_publisher_are_one_vote(self):
        rows = [
            dict(fixture_id="f1", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", player_id="p1", status="OUT", source="ESPN"),
        ]
        result = summarize_observations(rows, entity_fields=("fixture_id", "player_id"),
                                        value_field="status")
        self.assertEqual(result["entities"][0]["source_count"], 1)
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")

    def test_unapproved_publisher_cannot_create_a_second_vote(self):
        rows = [
            dict(fixture_id="f1", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", player_id="p1", status="OUT", source="UNKNOWN_BLOG"),
        ]
        result = summarize_observations(rows, entity_fields=("fixture_id", "player_id"),
                                        value_field="status")
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["entities"][0]["source_count"], 1)
        self.assertEqual(result["sources"], ["ESPN"])
        self.assertEqual(result["unapproved_source_count"], 1)

    def test_approved_source_allowlist_is_immutable_and_caller_cannot_override_it(self):
        self.assertIsInstance(APPROVED_OBSERVATION_SOURCES, frozenset)
        self.assertEqual(APPROVED_OBSERVATION_SOURCES, frozenset({"ESPN", "NBA_OFFICIAL_PDF"}))
        rows = [
            dict(fixture_id="f1", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", player_id="p1", status="OUT", source="UNKNOWN_BLOG"),
        ]
        with self.assertRaises(TypeError):
            summarize_observations(
                rows, entity_fields=("fixture_id", "player_id"), value_field="status",
                approved_sources={"ESPN", "UNKNOWN_BLOG"})

    def test_multiple_unapproved_publishers_never_create_consensus_or_conflict_vote(self):
        rows = [
            dict(fixture_id="f1", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", player_id="p1", status="OUT", source="UNKNOWN_BLOG"),
            dict(fixture_id="f1", player_id="p1", status="AVAILABLE", source="UNTRUSTED_FEED"),
        ]
        result = summarize_observations(
            rows, entity_fields=("fixture_id", "player_id"), value_field="status")
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["entities"][0]["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["entities"][0]["source_count"], 1)
        self.assertEqual(result["entities"][0]["sources"], ["ESPN"])
        self.assertEqual(result["unapproved_source_count"], 2)

    def test_source_inventory_never_exceeds_sixteen(self):
        rows = [dict(source="SOURCE_%02d" % i) for i in range(MAX_EVIDENCE_SOURCES + 3)]
        result = source_inventory(rows)
        self.assertEqual(result["source_count"], 16)
        self.assertEqual(result["rejected_source_count"], 3)
        self.assertEqual(len(result["sources"]), 16)
        self.assertEqual(result["status"], "SOURCE_INVENTORY_ONLY")

    def test_single_source_inventory_keeps_single_source_unconfirmed(self):
        result = source_inventory([dict(source="ESPN")])
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["source_count"], 1)

    def test_market_coverage_counts_sources_only_on_exact_line_identity(self):
        rows = [
            dict(payload=dict(fixture_id="f1", period="FULL", market="TOTAL", line=220.5,
                              source_provider="IDDAA", bookmaker="İddaa")),
            dict(payload=dict(fixture_id="f1", period="FULL", market="TOTAL", line=220.5,
                              source_provider="THE_ODDS_API", bookmaker_id="book-a")),
            dict(payload=dict(fixture_id="f1", period="FULL", market="TOTAL", line=221.5,
                              source_provider="API_BASKETBALL", bookmaker_id="book-b")),
        ]
        result = summarize_market_coverage(rows)
        self.assertEqual(result["status"], "VERIFIED_MULTI_SOURCE_LINE")
        exact = next(x for x in result["entities"] if x["identity"]["line"] == 220.5)
        self.assertEqual(exact["source_count"], 2)
        self.assertEqual(exact["status"], "VERIFIED_MULTI_SOURCE_LINE")
        other = next(x for x in result["entities"] if x["identity"]["line"] == 221.5)
        self.assertEqual(other["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["status"], "VERIFIED_MULTI_SOURCE_LINE")

    def test_inventory_breadth_never_claims_entity_consensus(self):
        result = source_inventory([dict(source="ESPN"), dict(source="NBA_OFFICIAL_PDF")])
        self.assertEqual(result["status"], "SOURCE_INVENTORY_ONLY")
        self.assertEqual(result["source_count"], 2)

    def test_multiple_sources_on_different_lines_are_not_line_consensus(self):
        rows = [
            dict(payload=dict(fixture_id="f1", period="FULL", market="TOTAL", line=220.5,
                              source_provider="IDDAA")),
            dict(payload=dict(fixture_id="f1", period="FULL", market="TOTAL", line=221.5,
                              source_provider="THE_ODDS_API")),
        ]
        result = summarize_market_coverage(rows)
        self.assertEqual(result["status"], "MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS")
        self.assertTrue(all(x["status"] == "SINGLE_SOURCE_UNCONFIRMED" for x in result["entities"]))

    def test_market_coverage_accepts_typed_quote_evidence(self):
        quote=SimpleNamespace(payload=dict(fixture_id="f1",period="FULL",market="TOTAL",
            line=220.5,source_url="https://api.the-odds-api.com/v4/sports"))
        result = summarize_market_coverage([quote])
        self.assertEqual(result["status"], "SINGLE_SOURCE_UNCONFIRMED")
        self.assertEqual(result["sources"], ["THE_ODDS_API"])


if __name__ == "__main__":
    unittest.main()
