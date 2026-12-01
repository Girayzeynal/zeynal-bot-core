"""Read-only 82-club article -> frozen forecast evidence screen.

A registered URL is NOT a verified news feed. An eligible shadow record is
NOT a player availability, minute projection, or production score input.
"""
from urllib.parse import urlsplit

from hybrid_engine.club_official_registry_bridge import official_club_hosts
from hybrid_engine.official_club_coverage import load_coverage
from hybrid_engine.official_club_sources import _bounded_https
from hybrid_engine.official_club_prematch_gate import assess_against_frozen_forecast


def screen_registered_club_article(article, *, frozen=None, captured=None,
                                   binding=None, participants_snapshot=None,
                                   trusted_participant_sha256=None):
    if type(article) is not dict or type(article.get("club_key")) is not str:
        raise ValueError("CLUB_ARTICLE_IDENTITY_REQUIRED")
    club, hosts = official_club_hosts(article["club_key"])
    url = article.get("source_url")
    try:
        parsed = _bounded_https(url)
    except (ValueError, TypeError):
        raise ValueError("CLUB_ARTICLE_URL_REFUSED") from None
    if parsed.hostname not in hosts:
        raise ValueError("CLUB_ARTICLE_HOST_NOT_REGISTERED")
    if article.get("league") != club["league"]:
        raise ValueError("CLUB_ARTICLE_LEAGUE_MISMATCH")
    coverage = next((x for x in load_coverage()["teams"]
                     if x["club_key"] == article["club_key"]), None)
    if coverage is None:
        raise ValueError("CLUB_COVERAGE_ENTRY_MISSING")
    # A registry URL is not an observed news source. Do not allow the 76\n    # unverified clubs to reach the identity/fixture shadow-review gate.\n    if coverage["status"] != "PILOT_INDEX_OBSERVED_PLAYER_UNVERIFIED":\n        raise ValueError("CLUB_NEWS_SOURCE_NOT_VERIFIED")\n    identity = dict(club_key=club["club_key"], league=club["league"],
                    name=coverage["team_name"],
                    native_team_id=coverage["native_team_id"])
    result = assess_against_frozen_forecast(
        article, club=identity, frozen=frozen, captured=captured,
        binding=binding, participants_snapshot=participants_snapshot,
        trusted_participant_sha256=trusted_participant_sha256)
    result["registry_scope"] = "82_URLS_6_PILOT_NEWS_SOURCES"
    result["verified_live_player_feed"] = False
    result["model_input"] = False
    result["production_changed"] = False
    return result
