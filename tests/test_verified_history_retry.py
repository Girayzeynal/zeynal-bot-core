import pytest

from prematch_history_transport import fetch_nba_history_with_retry
from providers.season_participants import ParticipantSourceError
from verified_history import checked_fetch

URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/1/schedule?season=2027&seasontype=2"


def test_transient_espn_history_network_failure_retries_once(monkeypatch):
    monkeypatch.setattr("prematch_history_transport.time.sleep", lambda _: None)
    calls = []
    good = {"status": "DOCUMENT_RECEIVED"}
    def fetch(provider, url):
        calls.append((provider, url))
        return {"status": "SOURCE_NETWORK_ERROR"} if len(calls) == 1 else good
    assert fetch_nba_history_with_retry(fetch, "ESPN", URL) is good
    assert len(calls) == 2


def test_persistent_network_failure_retries_once_then_checked_fetch_fails_closed(monkeypatch):
    monkeypatch.setattr("prematch_history_transport.time.sleep", lambda _: None)
    calls = []
    def fetch(provider, url):
        calls.append((provider, url))
        return {"status": "SOURCE_NETWORK_ERROR"}
    with pytest.raises(ParticipantSourceError):
        checked_fetch(lambda p, u: fetch_nba_history_with_retry(fetch, p, u), "ESPN", URL)
    assert len(calls) == 2


def test_non_network_failure_is_not_retried(monkeypatch):
    monkeypatch.setattr("prematch_history_transport.time.sleep", lambda _: None)
    calls = []
    def fetch(provider, url):
        calls.append((provider, url))
        return {"status": "HTTP_ERROR"}
    assert fetch_nba_history_with_retry(fetch, "ESPN", URL)["status"] == "HTTP_ERROR"
    assert len(calls) == 1


def test_non_history_espn_endpoint_is_not_retried(monkeypatch):
    monkeypatch.setattr("prematch_history_transport.time.sleep", lambda _: None)
    calls = []
    def fetch(provider, url):
        calls.append(url)
        return {"status": "SOURCE_NETWORK_ERROR"}
    fetch_nba_history_with_retry(fetch, "ESPN", "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261221")
    assert len(calls) == 1
