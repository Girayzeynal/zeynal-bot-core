"""PR-2: official injury-report rows can never reach the model while the gate is closed by code.

Synthetic sources only (fixed clocks, no network). The candidate path is the one /analyze uses:
CurrentRosterReview.review -> verified_analysis._collect_roster_evidence -> player_inputs ->
project_scores.
"""
import ast
import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from core.team_identity import digest
from hybrid_engine import current_roster as cr
from hybrid_engine.current_roster import CurrentRosterReview, context_for
from hybrid_engine.player_inputs import assess_player_input_eligibility
from hybrid_engine.universal_premium_ui import _player_gate_line
from tests.test_current_roster import NOW, START, PDF, FixtureSources, snapshot, summary
from verified_analysis import _collect_roster_evidence, project_scores

ROOT = Path(__file__).resolve().parents[1]
TITLE = "InjuryReport:11/16/2610:00AM"          # the report URL in FixtureSources is 2026-11-16 10:00 AM


def extraction(status="Out", titles=(TITLE,)):
    rows = [dict(game_date="11/16/2026", game_time="07:00(ET)", matchup="AWY@HOM", team="Test Away",
                 player_name="Player, Test", status=status, reason="Injury/Illness - Knee")]
    value = dict(status="PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION", rows=rows, rows_sha256=digest(rows),
                 source_pdf_sha256=hashlib.sha256(PDF).hexdigest(), extraction_verified=False,
                 rejected_count=0, parser_version="test")
    if titles:
        value["report_titles"] = list(titles)
    return value


def reviewer(tmp, *, sources=None, status="Out", titles=(TITLE,), **kwargs):
    fake = sources or FixtureSources()
    return CurrentRosterReview(Path(tmp) / "roster", getter=fake, clock=lambda: fake.now,
                               extractor=lambda path, deadline: extraction(status, titles), **kwargs)


def target():
    s = snapshot()
    return dict(league="NBA", season=s["season"], fixture_id=s["fixture_id"],
                provider_fixture_ids=s["provider_fixture_ids"], fixture_start_utc=s["fixture_start_utc"],
                prediction_generated_at_utc=s["prediction_generated_at_utc"], model_digest=s["model_digest"],
                home=s["home"], away=s["away"], home_team_id=s["home"]["provider_id"],
                away_team_id=s["away"]["provider_id"])


def history():
    games = []
    for i in range(12):
        home, away = ("1", "2") if i % 2 == 0 else ("2", "1")
        games.append(dict(canonical_id=f"g{i}", provider_fixture_ids=[f"p{i}"], home_team_id=home, away_team_id=away,
                          start_ts_utc=START - (12 - i) * 2 * 86400,
                          periods=dict(home=[25 + i % 3, 27, 24 + i % 2, 26], away=[24, 26 + i % 2, 25, 23 + i % 3])))
    return games


class ReviewGateTests(TestCase):
    def test_forbidden_403_is_reported_as_an_http_error(self):
        fake = FixtureSources()
        fake.fail = {cr.season_index("2026/2027")}
        original = fake.__call__

        def denied(url, *, deadline):
            if url in (cr.season_index("2026/2027"), cr.NBA_COM_INJURY_URL):
                fake.calls.append(url)
                return dict(status="SOURCE_HTTP_ERROR", http_status=403, retry_after=600)
            return original(url, deadline=deadline)
        with TemporaryDirectory() as tmp:
            r = CurrentRosterReview(Path(tmp) / "roster", getter=denied, clock=lambda: fake.now,
                                    extractor=lambda p, deadline: extraction()).review(context_for(snapshot()))
        self.assertEqual(r["player_model_gate"], "PDF_HTTP_ERROR")
        self.assertEqual(r["official_code"], "ROSTER_INDEX_HTTP_403_ACCESS_DENIED")
        self.assertEqual((r["official_rows_parsed"], r["official_rows_title_verified"],
                          r["official_rows_withheld_by_gate"]), (0, 0, 0))
        self.assertNotIn("official_pdf_clock_verified", r)
        self.assertNotIn("official_code_before_gate", r)

    def test_reached_pdf_without_a_verified_title_is_unverified_not_closed(self):
        with TemporaryDirectory() as tmp:
            r = reviewer(tmp, titles=()).review(context_for(snapshot()))
        self.assertEqual(r["player_model_gate"], "PDF_UNVERIFIED")
        self.assertEqual((r["official_rows_parsed"], r["official_rows_title_verified"],
                          r["official_rows_withheld_by_gate"]), (1, 0, 0))
        self.assertEqual(r["official_code"], "SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED")
        self.assertNotIn("official_pdf_clock_verified", r)

    def test_title_mismatch_is_unverified(self):
        with TemporaryDirectory() as tmp:
            r = reviewer(tmp, titles=("InjuryReport:11/16/2609:30AM",)).review(context_for(snapshot()))
        self.assertEqual(r["player_model_gate"], "PDF_UNVERIFIED")
        self.assertNotIn("official_pdf_clock_verified", r)
        self.assertNotIn("official_pdf_title_verified", r)

    def test_verified_title_with_matching_out_rows_is_closed_and_flags_the_withheld_candidate(self):
        with TemporaryDirectory() as tmp:
            r = reviewer(tmp).review(context_for(snapshot()))
        self.assertEqual(r["player_model_gate"], "CLOSED_BY_CODE")
        self.assertTrue(r["official_pdf_title_verified"])
        self.assertNotIn("official_pdf_clock_verified", r)
        self.assertEqual(r["official_code"], cr.GATE_CLOSED_CANDIDATE_CODE)
        self.assertEqual(r["official_code_before_gate"], "SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED")
        self.assertEqual(r["gate_possible_candidates"], 1)
        self.assertEqual((r["official_rows_parsed"], r["official_rows_title_verified"],
                          r["official_rows_withheld_by_gate"]), (1, 1, 1))
        self.assertEqual(r["official_fixture_rows"], 1)

    def test_verified_title_without_an_out_match_is_closed_without_a_candidate_flag(self):
        with TemporaryDirectory() as tmp:
            r = reviewer(tmp, status="Questionable").review(context_for(snapshot()))
        self.assertEqual(r["official_code"], cr.GATE_CLOSED_CODE)
        self.assertEqual(r["gate_possible_candidates"], 0)

    def test_official_out_without_an_espn_out_for_the_same_player_is_not_a_candidate(self):
        fake = FixtureSources()
        fake.document["injuries"][1]["injuries"][0]["status"] = "Questionable"     # ESPN disagrees
        with TemporaryDirectory() as tmp:
            r = reviewer(tmp, sources=fake).review(context_for(snapshot()))
        self.assertEqual(r["player_model_gate"], "CLOSED_BY_CODE")
        self.assertEqual(r["official_code"], cr.GATE_CLOSED_CODE)
        self.assertEqual(r["gate_possible_candidates"], 0)
        self.assertEqual(r["official_rows_withheld_by_gate"], 1)

    def test_test_only_open_gate_keeps_the_previous_behaviour(self):
        with TemporaryDirectory() as tmp:
            r = reviewer(tmp, player_model_input_enabled=True).review(context_for(snapshot()))
        self.assertTrue(r["official_pdf_clock_verified"])
        self.assertEqual(r["player_model_gate"], "OPEN_TEST_ONLY")
        self.assertEqual(r["official_code"], "SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED")
        self.assertEqual(r["official_rows_withheld_by_gate"], 0)
        self.assertNotIn("official_code_before_gate", r)

    def test_the_gate_flag_must_be_a_real_bool(self):
        for value in (1, "true", None):
            with self.subTest(value=value), TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    CurrentRosterReview(Path(tmp), player_model_input_enabled=value)


class ModelPathTests(TestCase):
    """The admission path /analyze uses, with the same sources and both gate states."""

    def packets(self):
        with TemporaryDirectory() as a, TemporaryDirectory() as b:
            closed = _collect_roster_evidence(target(), reviewer(a))
            opened = _collect_roster_evidence(target(), reviewer(b, player_model_input_enabled=True))
        return closed, opened

    def test_closed_gate_forms_no_candidate_while_the_same_sources_with_an_open_gate_do(self):
        closed, opened = self.packets()
        self.assertEqual(closed["player_candidates"], [])
        self.assertEqual(len(opened["player_candidates"]), 1)          # the gate is what blocks it
        self.assertTrue(opened["player_candidates"][0]["model_input"])
        self.assertEqual(closed["diagnostics"]["candidate_block_reason"], "UNVERIFIED_NO_PLAYER_INPUTS")
        self.assertFalse(closed["diagnostics"]["official_pdf_clock_verified"])
        self.assertEqual(closed["diagnostics"]["official_code"], cr.GATE_CLOSED_CANDIDATE_CODE)
        self.assertFalse(closed["model_input"])

    def test_scores_probabilities_and_quantiles_equal_the_no_player_reference(self):
        closed, _ = self.packets()
        t = target()
        kwargs = dict(fixture_id=t["fixture_id"], prediction_generated_at_utc=NOW, fixture_start_utc=START,
                      home_team_id="1", away_team_id="2")
        gated = assess_player_input_eligibility(closed["player_candidates"], **kwargs)
        reference = assess_player_input_eligibility([], **kwargs)
        self.assertEqual(gated, reference)
        games = history()
        gated_prediction, gated_series = project_scores(deepcopy(games), "1", "2", gated["players"], [], START)
        reference_prediction, reference_series = project_scores(deepcopy(games), "1", "2", reference["players"], [], START)
        self.assertEqual(json.dumps(gated_prediction, sort_keys=True, default=str),
                         json.dumps(reference_prediction, sort_keys=True, default=str))
        self.assertEqual(gated_series, reference_series)
        self.assertIsNotNone(gated_prediction.get("simulation"))           # probabilities and quantiles compared too


def production_sources():
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", ".git/")) or "/__pycache__/" in rel or rel.startswith("docs/"):
            continue
        yield rel, path.read_text(encoding="utf-8", errors="replace")


class StaticGuaranteeTests(TestCase):
    def test_production_default_is_closed(self):
        self.assertIs(cr.PLAYER_MODEL_INPUT_ENABLED, False)
        with TemporaryDirectory() as tmp:
            # Constructed exactly as verified_analysis does for /analyze.
            self.assertIs(CurrentRosterReview(Path(tmp) / "nba", report_archive=None).player_model_input_enabled, False)

    def test_no_production_call_passes_the_gate_argument(self):
        offenders = []
        for rel, text in production_sources():
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and any(k.arg == "player_model_input_enabled" for k in node.keywords):
                    offenders.append(f"{rel}:{node.lineno}")
                if isinstance(node, ast.Call) and any(k.arg is None for k in node.keywords) and \
                        "CurrentRosterReview" in ast.unparse(node.func):
                    offenders.append(f"{rel}:{node.lineno} (**kwargs)")
        self.assertEqual(offenders, [])

    def test_model_input_true_is_produced_in_exactly_one_place(self):
        pattern = re.compile(r"""model_input\s*=\s*True|['"]model_input['"]\s*:\s*True""")
        hits = [(rel, m.start()) for rel, text in production_sources() for m in pattern.finditer(text)]
        self.assertEqual([rel for rel, _ in hits], ["verified_analysis.py"])

    def test_the_clock_flag_is_granted_in_exactly_one_place_behind_the_gate(self):
        pattern = re.compile(r"""official_pdf_clock_verified['"]?\s*\]?\s*=\s*True|['"]official_pdf_clock_verified['"]\s*:\s*True""")
        hits = [rel for rel, text in production_sources() for _ in pattern.finditer(text)]
        self.assertEqual(hits, ["hybrid_engine/current_roster.py"])
        tree = ast.parse((ROOT / "hybrid_engine/current_roster.py").read_text())
        guarded = []
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and "player_model_input_enabled" in ast.unparse(node.test):
                for child in ast.walk(node):
                    if isinstance(child, ast.Assign) and "official_pdf_clock_verified" in ast.unparse(child.targets[0]):
                        guarded.append(child.lineno)
        self.assertEqual(len(guarded), 1)


class DisplayTests(TestCase):
    def test_closed_gate_line_names_rows_candidate_and_no_score_effect(self):
        line = _player_gate_line(dict(official_code=cr.GATE_CLOSED_CANDIDATE_CODE, official_fixture_rows=3))
        self.assertIn("KAPALI (kod)", line)
        self.assertIn("bu maçın 3 satırı modele alınmadı", line)
        self.assertIn("aday oluşacaktı", line)
        self.assertIn("skor etkisi YOK", line)
        plain = _player_gate_line(dict(official_code=cr.GATE_CLOSED_CODE, official_fixture_rows=0))
        self.assertNotIn("aday oluşacaktı", plain)

    def test_other_states_show_the_code_level_gate_without_claiming_a_verified_report(self):
        for diag in ({}, dict(official_code="ROSTER_INDEX_HTTP_403_ACCESS_DENIED"),
                     dict(official_code="SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED", official_fixture_rows=2)):
            with self.subTest(diag=diag):
                line = _player_gate_line(diag)
                self.assertIn("Oyuncu girdisi kapısı (bu sürüm): KAPALI (kod)", line)
                self.assertNotIn("doğrulandı", line)
