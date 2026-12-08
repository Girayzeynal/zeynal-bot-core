"""One-shot opt-in observation of the pinned V3 worker in normal MAIN_STAGING.
No handler triggers it. No publication, source collection or model promotion.
The existing research scheduler owns ordering; the worker remains an isolated
network-denied child at the exact previously accepted release.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import time

from hybrid_engine.data import local_path
from hybrid_engine.runtime_v3_private_entry import run_worker, validate_worker, write_once

WORKER_SHA = "2f803a3c39c3699cf3b73ff38c39d62381166ac2"
SHA = re.compile(r"[0-9a-f]{40}")
PIN = re.compile(r"[0-9a-f]{64}")


def read_record(path):
    path = local_path(path)
    if not path.is_file() or path.stat().st_size > 2 * 1024**2:
        raise ValueError("NORMAL_ACCEPTANCE_RECORD")
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def verify_prior(session):
    r, receipt_pin = read_record(session / "receipt.json")
    worker, worker_pin = read_record(session / "worker.json")
    attempt, _ = read_record(session / "attempt.json")
    if not (r.get("status") == "CONTROLLED_LIVE_STAGING_PRIVATE_E2E_PASS"
            and r.get("release_sha") == WORKER_SHA
            and r.get("live_v3_worker_integration_verified") is True
            and r.get("actual_telegram_delivery_verified") is True
            and r.get("production_changed") is False
            and r.get("provider_queries") == 0
            and r.get("publication_enabled") is False
            and r.get("worker_receipt_sha256") == worker_pin
            and attempt.get("release_sha") == WORKER_SHA
            and type(attempt.get("at_utc")) is int
            and type(attempt.get("update_id")) is int
            and r.get("command_update_id") == attempt["update_id"]
            and validate_worker(worker, WORKER_SHA, attempt["at_utc"])
            and r.get("generation_sha256") == worker["cohort"]["generation_sha256"]
            and r.get("audit") == worker["audit"]):
        raise ValueError("NORMAL_PRIOR_PRIVATE_E2E_REFUSED")
    return receipt_pin


class NormalV3Acceptance:
    def __init__(self, *, host_sha, worker_repo, workspace, session, prior_pin,
                 polling_at, runner=run_worker):
        self.host_sha = host_sha
        self.worker_repo = worker_repo
        self.workspace = workspace
        self.session = session
        self.prior_pin = prior_pin
        self.polling_at = polling_at
        self.runner = runner
        self.done = False

    def execute(self, started):
        base = dict(host_release_sha=self.host_sha, worker_release_sha=WORKER_SHA,
                    prior_private_receipt_sha256=self.prior_pin,
                    scheduler="ResearchCycle.run", polling_started_at_utc=self.polling_at,
                    scheduler_started_at_utc=started, manual_command=False,
                    publication_enabled=False, provider_queries_scope="THIS_V3_WORKER_ONLY",
                    production_changed=False, production_live_v3_worker_integration_verified=False)
        try:
            write_once(self.session / "scheduler-attempt.json", base)
            code, worker = self.runner(self.worker_repo, WORKER_SHA, self.workspace)
            path = self.session / "scheduler-worker.json"
            write_once(path, worker)
            if code != 0 or not validate_worker(worker, WORKER_SHA, started):
                raise ValueError("NORMAL_CURRENT_WORKER_NOT_ACCEPTED")
            result = dict(base, status="NORMAL_STAGING_SCHEDULER_V3_PASS",
                          normal_staging_scheduler_integration_verified=True,
                          worker_receipt_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                          generation_sha256=worker["cohort"]["generation_sha256"],
                          audit=worker["audit"], worker_seconds=worker["seconds"],
                          provider_queries=worker["provider_queries"])
        except Exception as exc:
            result = dict(base, status="NORMAL_STAGING_SCHEDULER_V3_NOT_ACCEPTED",
                          normal_staging_scheduler_integration_verified=False,
                          error_type=type(exc).__name__,
                          reason="NORMAL_CURRENT_WORKER_NOT_ACCEPTED" if
                          isinstance(exc, ValueError) and str(exc) ==
                          "NORMAL_CURRENT_WORKER_NOT_ACCEPTED" else "NORMAL_WORKER_OR_EVIDENCE_FAILURE")
        result["completed_at_utc"] = int(time.time())
        write_once(self.session / "scheduler-receipt.json", result)
        return result

    async def tick(self, app):
        if self.done:
            return
        # Mark before awaiting: no concurrent invocation and no automatic retry.
        self.done = True
        task = asyncio.create_task(asyncio.to_thread(self.execute, int(time.time())))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Do not release the poller or child ownership on a cancelled waiter.
            await asyncio.shield(task)
            raise
        app.bot_data["normal_v3_acceptance_status"] = result


def install(app):
    if os.getenv("ZEYNAL_V3_NORMAL_ACCEPTANCE") != "1":
        return
    state = app.bot_data
    identity = state.get("operational_identity") or {}
    cycle = state.get("research_cycle")
    host_sha = os.environ["ZEYNAL_RELEASE_SHA"]
    home = Path.home()
    workspace = local_path(home / "zeynal-live-v3-canary")
    session = local_path(os.environ["ZEYNAL_V3_NORMAL_SESSION"])
    prior = local_path(os.environ["ZEYNAL_V3_NORMAL_PRIOR"])
    worker_repo = local_path(os.environ["ZEYNAL_V3_NORMAL_WORKER_REPO"])
    if not (state.get("entry_profile") == "MAIN_STAGING"
            and cycle is not None and identity.get("release_verified") is True
            and identity.get("release_sha") == host_sha and SHA.fullmatch(host_sha)
            and identity.get("application_data_root") == str(home / "zeynal-test-isolated/data")
            and identity.get("workspace_verified") is True
            and session.parent == workspace / "private-cutovers"
            and prior.parent == session.parent and prior != session
            and session.is_dir() and not session.stat().st_mode & 0o077
            and prior.is_dir() and not prior.stat().st_mode & 0o077
            and worker_repo.is_dir()):
        raise ValueError("NORMAL_SCHEDULER_ACCEPTANCE_SCOPE")
    prior_pin = verify_prior(prior)
    now = int(time.time())
    write_once(session / "scheduler-ready.json", dict(host_release_sha=host_sha,
        worker_release_sha=WORKER_SHA, prior_private_receipt_sha256=prior_pin,
        polling_started_at_utc=now, publication_enabled=False))
    cycle.normal_v3_acceptance = NormalV3Acceptance(host_sha=host_sha,
        worker_repo=worker_repo, workspace=workspace, session=session,
        prior_pin=prior_pin, polling_at=now)
