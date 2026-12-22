import ast
from pathlib import Path
import unittest


class LivePredictionLedgerWiringTests(unittest.TestCase):
    def test_analyze_routes_only_through_verified_production_service(self):
        source = Path("main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        analyze = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "analyze_command"
        )
        calls = [
            node for node in ast.walk(analyze)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "analyze"
        ]
        self.assertTrue(calls, "Verified analysis service call missing")
        self.assertIn("release_service.analyze(league,date_str,home,away)", source.replace(" ", ""))
        self.assertIn("await reply_analysis(update,context,report,release_service)", source.replace(" ", ""))
        self.assertNotIn("run_prematch", source)
        self.assertNotIn("Faz13Engine", source)
        self.assertIn("verified_analysis_service", source)
        self.assertIn("if release_service is None:", source)


if __name__ == "__main__":
    unittest.main()
