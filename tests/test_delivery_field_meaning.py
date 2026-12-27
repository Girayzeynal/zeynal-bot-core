"""Matrix 0.8: Bot API acceptance is never reported as verified Telegram delivery.

The Bot API accepting sendMessage does not show that the user received the message, and nothing in
the bot can verify that. So actual_telegram_delivery_verified is always False; acceptance is
telegram_bot_api_accepted. Older records that used the old field for acceptance are not rewritten;
they are read as Bot API acceptance and marked as such.
"""
import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

from hybrid_engine import runtime_identity as ri
from hybrid_engine.device_verification import acceptance_gates, inspect
from hybrid_engine.telegram_evidence import evidence_report
from tests.test_device_verification import suite

ROOT = Path(__file__).resolve().parents[1]
FIELD = "actual_telegram_delivery_verified"


def true_writers():
    """Every place in non-test code that could set the field to True."""
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in ("tests", ".git"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.keyword) and node.arg == FIELD:
                if not (isinstance(node.value, ast.Constant) and node.value.value is False):
                    found.append(f"{rel}:{node.value.lineno}")
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if (isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant)
                            and target.slice.value == FIELD
                            and not (isinstance(node.value, ast.Constant) and node.value.value is False)):
                        found.append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant) and key.value == FIELD
                            and not (isinstance(value, ast.Constant) and value.value is False)):
                        found.append(f"{rel}:{key.lineno}")
    return found


class StaticTests(TestCase):
    def test_no_code_can_set_actual_delivery_to_anything_but_false(self):
        # Every writer, delivery_view() included, writes the constant False.
        self.assertEqual(true_writers(), [])


class DeliveryViewTests(TestCase):
    def test_legacy_record_is_read_as_bot_api_acceptance_and_not_rewritten(self):
        legacy = {"status": "ANALYSIS_OK", FIELD: True, "evidence": "TELEGRAM_BOT_API_SEND_ACCEPTED",
                  "telegram_delivery_observed_at_utc": 1798378124}
        original = dict(legacy)
        view = ri.delivery_view(legacy)
        self.assertEqual(legacy, original)                       # the stored record is unchanged
        self.assertIs(view["telegram_bot_api_accepted"], True)
        self.assertEqual(view["telegram_bot_api_accepted_at_utc"], 1798378124)
        self.assertEqual(view["legacy_delivery_field"], ri.LEGACY_DELIVERY_FIELD)
        self.assertIs(view[FIELD], False)

    def test_records_without_acceptance_stay_not_accepted(self):
        for entry in ({FIELD: False}, {"status": "ABSTAIN"}, {FIELD: "yes"}):
            with self.subTest(entry=entry):
                view = ri.delivery_view(entry)
                self.assertIs(view["telegram_bot_api_accepted"], False)
                self.assertIs(view[FIELD], False)
                self.assertNotIn("legacy_delivery_field", view)

    def test_new_records_keep_their_acceptance_and_can_never_claim_delivery(self):
        view = ri.delivery_view({"telegram_bot_api_accepted": True, "telegram_bot_api_accepted_at_utc": 5,
                                 FIELD: True})
        self.assertEqual((view["telegram_bot_api_accepted"], view["telegram_bot_api_accepted_at_utc"], view[FIELD]),
                         (True, 5, False))
        self.assertNotIn("legacy_delivery_field", view)
        self.assertIsNone(ri.delivery_view(None))


class Journal:
    def __init__(self, last_analysis=None):
        self.observed, self.scheduler_errors, self.last_analysis = [], {}, last_analysis

    def observe(self, name, value):
        self.observed.append((name, value))

    def status_snapshot(self):
        return {}, {"last_analysis": self.last_analysis}


class RuntimeIdentityTests(TestCase):
    def test_acceptance_marks_api_acceptance_only_in_memory_and_journal(self):
        journal = Journal()
        state = {"last_analysis_identity": {"NBA": {"status": "ANALYSIS_OK", FIELD: False}},
                 "operational_journal": journal}
        service = ri.ObservedAnalysis(SimpleNamespace(), state)
        self.assertTrue(service.mark_telegram_delivery("NBA", delivered=True))
        identity = state["last_analysis_identity"]["NBA"]
        self.assertEqual((identity["telegram_bot_api_accepted"], identity[FIELD], identity["evidence"]),
                         (True, False, "TELEGRAM_BOT_API_SEND_ACCEPTED"))
        name, written = journal.observed[-1]
        self.assertEqual(name, "last_analysis")
        self.assertEqual((written["telegram_bot_api_accepted"], written[FIELD]), (True, False))
        self.assertFalse(service.mark_telegram_delivery("NBA", delivered=False))

    def test_runtime_view_never_shows_verified_delivery_even_for_legacy_records(self):
        state = {"last_analysis_identity": {"NBA": {"status": "ANALYSIS_OK", FIELD: True,
                                                    "telegram_delivery_observed_at_utc": 7}}}
        out = ri.describe(state)
        nba = out["last_analysis"]["NBA"]
        self.assertEqual((nba["telegram_bot_api_accepted"], nba[FIELD]), (True, False))
        self.assertEqual(out["telegram_delivery_scope"], ri.DELIVERY_SCOPE)
        self.assertNotIn(f'"{FIELD}": true', json.dumps(out))
        self.assertIs(state["last_analysis_identity"]["NBA"][FIELD], True)   # memory untouched

    def test_journal_observation_from_an_older_release_is_read_the_same_way(self):
        legacy_row = {"league": "NBA", "status": "ANALYSIS_OK", FIELD: True, "observed_at_utc": 9}
        state = {"operational_journal": Journal(legacy_row),
                 "operational_identity": dict(identity_sha256="a" * 64, release_sha="b" * 40,
                                              research_service_class=None, p0_segment_mode=None,
                                              baseline_sha=None, workspace_verified=True)}
        out = ri.describe(state)
        self.assertEqual((out["last_analysis"]["telegram_bot_api_accepted"], out["last_analysis"][FIELD]),
                         (True, False))
        self.assertEqual(out["last_analysis"]["legacy_delivery_field"], ri.LEGACY_DELIVERY_FIELD)


class RuntimeCommandTests(IsolatedAsyncioTestCase):
    async def test_test_runtime_reply_after_an_accepted_send(self):
        from hybrid_engine.production_parity import runtime_command
        state = {"last_analysis_identity": {"NBA": {"status": "ANALYSIS_OK", FIELD: False}}}
        ri.ObservedAnalysis(SimpleNamespace(), state).mark_telegram_delivery("NBA", delivered=True)
        sent = []

        async def reply(text, **kwargs):
            sent.append(text)
        message = SimpleNamespace(text="/test runtime", reply_text=reply)
        await runtime_command(SimpleNamespace(message=message, effective_message=message),
                              SimpleNamespace(args=["runtime"], application=SimpleNamespace(bot_data=state)))
        text = "\n".join(sent)
        self.assertIn('"telegram_bot_api_accepted": true', text)
        self.assertIn(f'"{FIELD}": false', text)
        self.assertNotIn(f'"{FIELD}": true', text)
        self.assertIn(ri.DELIVERY_SCOPE, text)


class EvidenceToolTests(TestCase):
    def test_hash_bound_api_acknowledgements_are_acceptance_not_delivery(self):
        for events in (suite(), suite()[:2], []):
            with self.subTest(events=len(events)):
                report = evidence_report(events, asof_utc=200)
                self.assertIs(report[FIELD], False)
                self.assertIs(report["telegram_bot_api_accepted"], bool(report["api_verified"]))
                self.assertIn("NOT_USER_DEVICE_DELIVERY", report["telegram_delivery_scope"])
        self.assertTrue(evidence_report(suite(), asof_utc=200)["telegram_bot_api_accepted"])

    def test_gate_is_named_and_scoped_as_api_acceptance(self):
        complete = dict(status="LOCAL_JOURNAL_INSPECTED", telegram_bot_api_accepted=True,
                        actual_telegram_delivery_verified=False, complete_command_suite_verified=True)
        gates = acceptance_gates(dict(status="NOT_PRESENT"), complete)
        self.assertNotIn("telegram_delivery", gates)
        self.assertEqual(gates["telegram_api_acceptance"]["status"], "PASS")
        self.assertIn("NOT_USER_DEVICE_DELIVERY", gates["telegram_api_acceptance"]["scope"])

    def test_gate_reads_legacy_reports_as_api_acceptance_and_trusts_the_new_field_when_present(self):
        legacy = dict(status="LOCAL_JOURNAL_INSPECTED", actual_telegram_delivery_verified=True,
                      complete_command_suite_verified=True)
        self.assertEqual(acceptance_gates({}, legacy)["telegram_api_acceptance"]["status"], "PASS")
        refused = dict(legacy, telegram_bot_api_accepted=False)
        self.assertEqual(acceptance_gates({}, refused)["telegram_api_acceptance"]["status"], "BLOCKED")

    def test_device_review_names_the_remaining_check_as_api_suite(self):
        with TemporaryDirectory() as tmp:
            result = inspect(Path(tmp) / "missing")
        self.assertIn("TELEGRAM_API_COMMAND_SUITE", result["remaining_checks"])
        self.assertNotIn("REAL_TELEGRAM_COMMAND_SUITE", result["remaining_checks"])
        self.assertEqual((result["telegram"]["telegram_bot_api_accepted"], result["telegram"][FIELD]),
                         (False, False))
