import unittest

from scripts.fly_manifest_schema_probe import summarize_document, summarize_node


class ManifestSchemaProbeTests(unittest.TestCase):
    def test_object_summary_reports_only_key_names_and_types(self):
        document = {
            "files": [{"filename": "secret.bin", "sha256": "not-emitted"}],
            "version": 3,
            "metadata": None,
        }
        summary = summarize_document(document)
        self.assertEqual(summary["top_level_type"], "object")
        self.assertEqual(
            summary["top_level_keys"],
            [
                {"key": "files", "type": "array"},
                {"key": "metadata", "type": "null"},
                {"key": "version", "type": "integer"},
            ],
        )
        self.assertNotIn("secret.bin", repr(summary))
        self.assertNotIn("not-emitted", repr(summary))

    def test_array_summary_reports_item_shapes_without_values(self):
        document = [{"path": "secret/path", "size": 10}, "private-value", None]
        summary = summarize_document(document)
        self.assertEqual(summary["top_level_type"], "array")
        self.assertEqual(summary["top_level_item_count"], 3)
        self.assertEqual(
            summary["top_level_item_type_counts"],
            {"object": 1, "string": 1, "null": 1},
        )
        self.assertEqual(
            summary["list_item_shape_samples"][0]["keys"],
            [{"key": "path", "type": "string"}, {"key": "size", "type": "integer"}],
        )
        self.assertNotIn("secret/path", repr(summary))
        self.assertNotIn("private-value", repr(summary))

    def test_nested_payload_schema_reports_structure_without_values(self):
        payload = {
            "artifacts": [{"relative_path": "private/archive.bin", "sha256": "secret-hash", "bytes": 42}],
            "metadata": {"format": "private-format", "version": 3},
        }
        summary = summarize_node(payload)
        rendered = repr(summary)
        self.assertEqual(summary["type"], "object")
        self.assertNotIn("private/archive.bin", rendered)
        self.assertNotIn("secret-hash", rendered)
        self.assertNotIn("private-format", rendered)
        self.assertIn("relative_path", rendered)
        self.assertIn("artifacts", rendered)

    def test_nested_schema_respects_node_budget(self):
        budget = {"nodes": 0, "truncated": False}
        summary = summarize_node({"a": {"b": {"c": "value"}}}, budget=budget)
        self.assertEqual(summary["type"], "object")
        self.assertGreater(budget["nodes"], 0)
        self.assertFalse(budget["truncated"])


if __name__ == "__main__":
    unittest.main()
