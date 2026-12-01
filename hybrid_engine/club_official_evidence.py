"""Research-only club statement evidence. Never changes availability or forecasts.

Official team pages are a third observation channel, not a replacement for
ESPN + NBA official injury report corroboration.
"""
from datetime import datetime, timezone
from urllib.parse import urlparse
import re

STATUS = frozenset({"OUT", "QUESTIONABLE", "DOUBTFUL", "PROBABLE", "AVAILABLE", "UNSPECIFIED"})
LEAGUES = frozenset({"NBA", "EuroLeague", "EuroCup"})


def validate_club_observation(row, *, fixture_start_utc, observed_at_utc, official_hosts):
    """Validate manually or adapter-extracted evidence; fail closed.

    The URL's host must be pre-registered for the specific team. This module
    deliberately does not crawl, infer player identities or grant score access.
    """
    if not isinstance(row, dict):
        raise ValueError("CLUB_EVIDENCE_INVALID")
    if row.get("league") not in LEAGUES:
        raise ValueError("CLUB_LEAGUE_INVALID")
    if not isinstance(row.get("team_id"), str) or not row["team_id"]:
        raise ValueError("CLUB_TEAM_ID_REQUIRED")
    if not isinstance(row.get("fixture_id"), str) or not row["fixture_id"]:
        raise ValueError("CLUB_FIXTURE_ID_REQUIRED")
    if not isinstance(row.get("player_id"), str) or not row["player_id"]:
        raise ValueError("CLUB_PLAYER_ID_NOT_VERIFIED")
    url = row.get("source_url")
    if not isinstance(url, str):
        raise ValueError("CLUB_SOURCE_URL_REQUIRED")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = {str(h).lower().rstrip(".") for h in official_hosts}
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port or host not in allowed:
        raise ValueError("CLUB_SOURCE_NOT_REGISTERED")
    if row.get("status") not in STATUS:
        raise ValueError("CLUB_STATUS_NOT_VERIFIED")
    published = row.get("published_at_utc")
    if type(published) is not int or type(observed_at_utc) is not int or type(fixture_start_utc) is not int:
        raise ValueError("CLUB_SOURCE_CLOCK_REQUIRED")
    if not (0 < published <= observed_at_utc < fixture_start_utc):
        raise ValueError("CLUB_EVIDENCE_NOT_PREMATCH")
    if not isinstance(row.get("statement"), str) or not row["statement"].strip():
        raise ValueError("CLUB_STATEMENT_REQUIRED")
    return {
        "format": "CLUB_OFFICIAL_OBSERVATION_V1",
        "league": row["league"],
        "team_id": row["team_id"],
        "fixture_id": row["fixture_id"],
        "player_id": row["player_id"],
        "source_url": url,
        "source_host": host,
        "published_at_utc": published,
        "observed_at_utc": observed_at_utc,
        "status": row["status"],
        "statement": row["statement"].strip()[:500],
        "independent_status_verified": False,
        "forecast_eligible": False,
        "minutes_eligible": False,
        "production_changed": False,
        "evidence_role": "CLUB_CONTEXT_ONLY_PENDING_CORROBORATION",
    }
