import unittest

from hybrid_engine.evidence_consensus import (
    MAX_EVIDENCE_SOURCES, source_inventory, summarize_observations,
)


class EvidenceConsensusTests(unittest.TestCase):
    def test_two_independent_sources_agree(self):
        rows = [
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="NBA_OFFICIAL_PDF"),
        ]
        result = summarize_observations(
            rows, entity_fields=("fixture_id", "team_id", "player_id"), value_field="status")
        self.assertEqual(result["status"], "MULTI_SOURCE_CONSENSUS")
        self.assertEqual(result["entities"][0]["status"], "CONSENSUS")
        self.assertEqual(result["entities"][0]["source_count"], 2)

    def test_conflict_is_not_resolved_by_majority(self):
        rows = [
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="ESPN"),
            dict(fixture_id="f1", team_id="h", player_id="p1", status="OUT", source="NBA_OFFICIAL_PDF"),
            dict(fixture_id="f1", team_id="h", player_id="p1", status="AVAILABLE", source="EUROLEAGUE_LIVE"),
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

    def test_source_inventory_never_exceeds_sixteen(self):
        rows = [dict(source="SOURCE_%02d" % i) for i in range(MAX_EVIDENCE_SOURCES + 3)]
        result = source_inventory(rows)
        self.assertEqual(result["source_count"], 16)
        self.assertEqual(result["rejected_source_count"], 3)
        self.assertEqual(len(result["sources"]), 16)


if __name__ == "__main__":
    unittest.main()
