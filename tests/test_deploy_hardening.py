"""Faz 2.2: deploy workflow hardening (text checks) and the snapshot-age precheck script."""
import importlib.util
import json
from pathlib import Path
import re
import tempfile
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/fly-existing-machine-deploy.yml"
_spec = importlib.util.spec_from_file_location("check_volume_snapshots", ROOT / "scripts/check_volume_snapshots.py")
snap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(snap)
NOW = 1798457400                                   # 28.12.2026 11:30 UTC


def iso(seconds_ago):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat().replace("+00:00", "Z")


def step(text, name):
    start = text.index(f"- name: {name}")
    end = text.find("\n      - ", start + 1)
    return text[start:] if end < 0 else text[start:end]


class SnapshotCheckTests(TestCase):
    def test_recent_snapshot_passes_and_reports_its_age(self):
        ok, message = snap.check([dict(id="vs_old", created_at=iso(90 * 3600)), dict(id="vs_new", created_at=iso(5 * 3600))], NOW)
        self.assertTrue(ok)
        self.assertEqual(message, "Existing snapshot recorded (newest 5.0 h old, 2 snapshots); original volume will not be modified")

    def test_age_limit_is_inclusive_at_48_hours(self):
        self.assertTrue(snap.check([dict(id="vs_a", created_at=iso(48 * 3600))], NOW)[0])
        ok, message = snap.check([dict(id="vs_a", created_at=iso(48 * 3600 + 60))], NOW)
        self.assertFalse(ok)
        self.assertEqual(message, "Newest snapshot is 48.0 h old (limit 48 h); deploy aborted")

    def test_fail_closed_cases(self):
        cases = [
            ({"id": "vs_a"}, "Snapshot list is not a JSON array; deploy aborted"),
            ([], "No recoverable existing Fly volume snapshot verified; deploy aborted"),
            ([dict(id="snap_a", created_at=iso(10))], "No recoverable existing Fly volume snapshot verified; deploy aborted"),
            ([dict(id="vs_a")], "No snapshot with a readable creation time; deploy aborted"),
            ([dict(id="vs_a", created_at="yesterday")], "No snapshot with a readable creation time; deploy aborted"),
            ([dict(id="vs_a", created_at="2026-12-28T10:00:00")], "No snapshot with a readable creation time; deploy aborted"),
            ([dict(id="vs_a", created_at=iso(-3600))], "Newest snapshot is dated in the future; deploy aborted"),
        ]
        for data, message in cases:
            with self.subTest(message=message, data=data):
                self.assertEqual(snap.check(data, NOW), (False, message))

    def test_capitalised_time_key_is_read(self):
        self.assertTrue(snap.check([dict(id="vs_a", CreatedAt=iso(3600))], NOW)[0])

    def test_entry_point_exit_codes(self):
        for data, code in (([dict(id="vs_a", created_at=iso(60))], 0), ([], 1)):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump(data, f)
            original = snap.time.time
            snap.time.time = lambda: NOW
            try:
                self.assertEqual(snap.main(["x", f.name]), code)
            finally:
                snap.time.time = original
                Path(f.name).unlink()


class WorkflowTests(TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_flyctl_action_is_pinned_to_a_commit(self):
        self.assertNotIn("@master", self.text)
        uses = re.findall(r"uses: superfly/flyctl-actions/setup-flyctl@(\S+)", self.text)
        self.assertEqual(uses, ["bbcd1a56a152a17ba6a0f72011ea586b7364cbaa"])

    def test_manual_deploy_requires_green_regression_ci_for_the_exact_commit(self):
        green = step(self.text, "Require green regression CI for the exact release commit")
        self.assertIn("if: ${{ env.ZEYNAL_DEPLOY_MODE == 'DEPLOY' }}", green)
        self.assertIn("head_sha=${ZEYNAL_RELEASE_COMMIT}", green)
        self.assertIn('.name=="Python regression tests"', green)
        self.assertIn('.head_branch=="main"', green)
        self.assertIn('.conclusion=="success"', green)
        self.assertIn("event=push", green)
        self.assertIn("exit 1", green)
        self.assertIn("set -euo pipefail", green)
        self.assertRegex(self.text, r"permissions:\n  contents: read\n  actions: read")
        order = [self.text.index(f"- name: {n}") for n in (
            "Require access-guard secret names before changing anything",
            "Require green regression CI for the exact release commit",
            "Require existing recoverable volume snapshot before deployment",
            "Build and push versioned Docker image",
            "Update only the existing volume-attached machine")]
        self.assertEqual(order, sorted(order))

    def test_snapshot_check_runs_in_both_modes_and_uses_the_age_script(self):
        snapshot = step(self.text, "Require existing recoverable volume snapshot before deployment")
        self.assertNotIn("\n        if:", snapshot)
        self.assertIn("flyctl volumes snapshots list vol_4581deoz3xjnp594 --app zeynal-bot-core --json", snapshot)
        self.assertIn("python3 scripts/check_volume_snapshots.py /tmp/zeynal-snapshots.json", snapshot)
        self.assertNotIn("snapshots create", self.text)
        self.assertNotIn("volumes destroy", self.text)


class SecondMachineTests(TestCase):
    """31.12.2026: a November machine of the same app woke up and answered Telegram; the deploy check only
    asked whether the right machine was there, never whether another one was."""
    MAIN = dict(id="830932f77d2598", state="started", region="ams", config=dict(
        image="registry.fly.io/zeynal-bot-core:github-" + "a" * 40, env=dict(ZEYNAL_RELEASE_SHA="a" * 40, SECRETISH="do-not-print"),
        guest=dict(memory_mb=256), mounts=[dict(volume="vol_4581deoz3xjnp594", path="/data")]),
        events=[dict(type="exit", status="stopped", source="flyd", timestamp=1798675980000,
                     request=dict(exit_event=dict(exit_code=137, oom_killed=True, requested_stop=False)))])
    OLD = dict(id="2876926b073608", state="suspended", region="ams", config=dict(image="registry.fly.io/zeynal-bot-core:deployment-old"))

    def precheck(self, machines):
        import subprocess, sys, textwrap
        body = step(WORKFLOW.read_text(), "Verify exact app, machine and volume before changing anything")
        code = textwrap.dedent(body.split("<<'PY'\n", 1)[1].rsplit("          PY", 1)[0])
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "zeynal-machine.json").write_text(json.dumps(machines))
            Path(tmp, "zeynal-volumes.json").write_text(json.dumps([dict(id="vol_4581deoz3xjnp594", attached_machine_id="830932f77d2598")]))
            return subprocess.run([sys.executable, "-c", code.replace("/tmp/", tmp + "/")], capture_output=True, text=True)

    def test_deploy_stops_while_another_machine_exists(self):
        self.assertEqual(self.precheck([self.MAIN]).returncode, 0)
        for state in ("started", "stopped", "suspended"):
            result = self.precheck([self.MAIN, dict(self.OLD, state=state)])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Unexpected extra machine(s) in this app: 2876926b073608", result.stderr)
        self.assertEqual(self.precheck([self.MAIN, dict(self.OLD, state="destroyed")]).returncode, 0)

    def inventory(self):
        spec = importlib.util.spec_from_file_location("fly_machine_inventory", ROOT / "scripts/fly_machine_inventory.py")
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        return module

    def test_inventory_names_the_extra_machine_and_the_stop_reason_without_values(self):
        text, code = self.inventory().summarize([self.MAIN, self.OLD])
        self.assertEqual(code, 3)
        self.assertIn("FAZLADAN makine 2876926b073608", text)
        self.assertIn("çıkış kodu 137 · BELLEK YETMEDİ (OOM) · istenmeden durdu", text)
        self.assertIn("31.12.2026", text)
        self.assertNotIn("do-not-print", text); self.assertNotIn("SECRETISH", text)
        self.assertEqual(self.inventory().summarize([self.MAIN])[1], 0)
        self.assertEqual(self.inventory().summarize([self.OLD])[1], 3)
        with self.assertRaises(ValueError):
            self.inventory().summarize({})

    def test_inventory_workflow_is_manual_and_changes_nothing(self):
        text = (ROOT / ".github/workflows/fly-machine-inventory.yml").read_text()
        self.assertIn("workflow_dispatch:", text)
        for word in ("schedule:", "push:", "pull_request", "machine update", "machine destroy", "machine stop", "machine start",
                     "fly deploy", "flyctl deploy", "secrets list", "upload-artifact"):
            self.assertNotIn(word, text)
        self.assertEqual(re.findall(r"flyctl [a-z]+ [a-z]+", text), ["flyctl machines list"])


class RegressionWorkflowTests(TestCase):
    def test_no_job_of_a_pull_request_can_be_skipped(self):
        """europe-source-audit stood as "skipped" on every PR; the site had answered 429 when it did run (removed 02.01.2027)."""
        for name in ("python-tests.yml", "europe-multisource-test.yml"):
            text = (ROOT / ".github/workflows" / name).read_text()
            self.assertIn("pull_request:", text)
            self.assertNotRegex(text, r"(?m)^    if:", name)
