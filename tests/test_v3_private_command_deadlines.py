"""Regression for the real 2026-12-08 late private-command admission."""
import pytest

from scripts import v3_private_staging_cutover as cutover

SHA = "a" * 40
READY = {"release_sha": SHA, "ready_at_utc": 1000}
ATTEMPT = {"release_sha": SHA, "update_id": 7, "at_utc": 1220}
RECEIPT = {"release_sha": SHA, "status": "CONTROLLED_LIVE_STAGING_PRIVATE_E2E_PASS",
           "command_update_id": 7}


def test_late_command_gets_full_worker_budget(monkeypatch, tmp_path):
    # Real failure: command at +220s; old combined deadline at +245s.
    # Model returns 117s after admission, within its own allowed budget.
    now = [1000]
    calls = []
    events = {"attempt.json": (1220, ATTEMPT), "receipt.json": (1337, RECEIPT)}

    def wait(child, path, seconds):
        calls.append((path.name, seconds, now[0]))
        when, payload = events[path.name]
        if when > now[0] + seconds:
            now[0] += seconds
            return None
        now[0] = max(now[0], when)
        return payload

    monkeypatch.setattr(cutover, "await_document", wait)
    monkeypatch.setattr(cutover.time, "time", lambda: now[0])
    assert cutover.await_private_receipt(object(), tmp_path, SHA, READY) == RECEIPT
    assert calls == [("attempt.json", 245, 1000), ("receipt.json", 150, 1220)]
    assert now[0] == 1337


def test_no_command_does_not_start_second_wait(monkeypatch, tmp_path):
    calls = []
    def wait(child, path, seconds):
        calls.append(path.name)
        return None
    monkeypatch.setattr(cutover, "await_document", wait)
    with pytest.raises(ValueError, match="^PRIVATE_COMMAND_NOT_OBSERVED$"):
        cutover.await_private_receipt(object(), tmp_path, SHA, READY)
    assert calls == ["attempt.json"]


@pytest.mark.parametrize("attempt", [
    dict(ATTEMPT, release_sha="b" * 40),
    dict(ATTEMPT, at_utc=999),
    dict(ATTEMPT, at_utc=1221),
    dict(ATTEMPT, update_id=True),
])
def test_invalid_attempt_fails_closed(monkeypatch, tmp_path, attempt):
    monkeypatch.setattr(cutover, "await_document", lambda *args: attempt)
    monkeypatch.setattr(cutover.time, "time", lambda: 1220)
    with pytest.raises(ValueError, match="^PRIVATE_COMMAND_ATTEMPT_BINDING$"):
        cutover.await_private_receipt(object(), tmp_path, SHA, READY)


@pytest.mark.parametrize("receipt,reason", [
    (None, "PRIVATE_E2E_RECEIPT_NOT_OBSERVED_AFTER_COMMAND"),
    (dict(RECEIPT, release_sha="b" * 40), "PRIVATE_E2E_RECEIPT_NOT_OBSERVED_AFTER_COMMAND"),
    (dict(RECEIPT, command_update_id=8), "PRIVATE_RECEIPT_COMMAND_BINDING"),
])
def test_receipt_scope_and_timeout(monkeypatch, tmp_path, receipt, reason):
    values = iter([ATTEMPT, receipt])
    monkeypatch.setattr(cutover, "await_document", lambda *args: next(values))
    monkeypatch.setattr(cutover.time, "time", lambda: 1220)
    with pytest.raises(ValueError, match="^" + reason + "$"):
        cutover.await_private_receipt(object(), tmp_path, SHA, READY)


def test_negative_receipt_is_not_promoted(monkeypatch, tmp_path):
    failure = {"release_sha": SHA, "status": "CONTROLLED_LIVE_STAGING_NOT_ACCEPTED",
               "error_type": "CancelledError"}
    values = iter([ATTEMPT, failure])
    monkeypatch.setattr(cutover, "await_document", lambda *args: next(values))
    monkeypatch.setattr(cutover.time, "time", lambda: 1220)
    assert cutover.await_private_receipt(object(), tmp_path, SHA, READY) == failure
