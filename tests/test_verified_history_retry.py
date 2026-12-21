import pytest

import verified_history
from core.team_identity import digest
from providers.season_participants import ParticipantSourceError


def _receipt(url):
    document = {"ok": True}
    return {"status": "DOCUMENT_RECEIVED", "provider": "ESPN", "source_url": url,
            "http_status": 200, "document": document, "document_sha256": digest(document),
            "observed_at_utc": 100, "ingested_at_utc": 100}


def test_checked_fetch_retries_one_transient_espn_network_failure(monkeypatch):
    url = "https://site.api.espn.com/history"
    calls = []
    monkeypatch.setattr(verified_history.time, "sleep", lambda _: None)
    monkeypatch.setattr(verified_history, "require_fresh_source", lambda _: None)

    def fetcher(provider, requested_url):
        calls.append((provider, requested_url))
        if len(calls) == 1:
            return {"status": "SOURCE_NETWORK_ERROR", "transport_error_type": "Timeout"}
        return _receipt(requested_url)

    result = verified_history.checked_fetch(fetcher, "ESPN", url)
    assert result["status"] == "DOCUMENT_RECEIVED"
    assert calls == [("ESPN", url), ("ESPN", url)]


def test_checked_fetch_fails_closed_after_one_espn_retry(monkeypatch):
    url = "https://site.api.espn.com/history"
    calls = []
    monkeypatch.setattr(verified_history.time, "sleep", lambda _: None)

    def fetcher(provider, requested_url):
        calls.append((provider, requested_url))
        return {"status": "SOURCE_NETWORK_ERROR", "transport_error_type": "Timeout"}

    with pytest.raises(ParticipantSourceError) as caught:
        verified_history.checked_fetch(fetcher, "ESPN", url,
            failure_context={"stage": "NBA_HISTORY_SUMMARY", "provider": "ESPN", "team_side": "HOME"})
    assert len(calls) == 2
    assert caught.value.diagnostics == {
        "error_code": "SOURCE_NETWORK_ERROR", "stage": "NBA_HISTORY_SUMMARY",
        "provider": "ESPN", "team_side": "HOME", "transport_error_type": "Timeout"}


def test_checked_fetch_does_not_retry_non_network_failure(monkeypatch):
    url = "https://site.api.espn.com/history"
    calls = []
    monkeypatch.setattr(verified_history.time, "sleep", lambda _: None)

    def fetcher(provider, requested_url):
        calls.append((provider, requested_url))
        return {"status": "SOURCE_RATE_LIMITED"}

    with pytest.raises(ParticipantSourceError):
        verified_history.checked_fetch(fetcher, "ESPN", url)
    assert len(calls) == 1
