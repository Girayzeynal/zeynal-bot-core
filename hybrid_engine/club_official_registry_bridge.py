"""Bind the existing 82-club URL registry to research-only evidence validation.

No network calls, forecasts, roster promotions or implicit trust in news pages.
"""
from urllib.parse import urlsplit
from hybrid_engine.official_all_82_club_batch import load_all_82
from hybrid_engine.club_official_evidence import validate_club_observation

_LEAGUE = {"NBA":"NBA", "EUROLEAGUE":"EuroLeague", "EUROCUP":"EuroCup"}


def official_club_hosts(club_key):
    matches=[r for r in load_all_82() if r["club_key"]==club_key]
    if len(matches)!=1:
        raise ValueError("CLUB_NOT_IN_82_REGISTRY")
    club=matches[0]
    site=urlsplit(club["official_site_url"])
    news=urlsplit(club["official_news_entry_url"])
    # Both URLs have already been validated by load_all_82.
    return club, frozenset((site.hostname,news.hostname))


def validate_registered_club_evidence(row, *, fixture_start_utc, observed_at_utc):
    if not isinstance(row,dict) or not isinstance(row.get("club_key"),str):
        raise ValueError("CLUB_KEY_REQUIRED")
    club,hosts=official_club_hosts(row["club_key"])
    if row.get("league")!=_LEAGUE[club["league"]]:
        raise ValueError("CLUB_LEAGUE_MISMATCH")
    if row.get("team_name")!=club["official_team_name"]:
        raise ValueError("CLUB_TEAM_NAME_MISMATCH")
    # The 82 URL entries are not 82 verified team identity mappings.
    # Only the six observed pilot entries have native IDs in coverage.
    from hybrid_engine.official_club_coverage import load_coverage
    team=next((x for x in load_coverage()["teams"]
               if x["club_key"]==row["club_key"]),None)
    if team is None or not isinstance(team.get("native_team_id"),str) or not team["native_team_id"]:
        raise ValueError("CLUB_NATIVE_TEAM_ID_UNVERIFIED")
    if row.get("team_id")!=team["native_team_id"]:
        raise ValueError("CLUB_NATIVE_TEAM_ID_MISMATCH")
    result=validate_club_observation(row,fixture_start_utc=fixture_start_utc,
                                     observed_at_utc=observed_at_utc,official_hosts=hosts)
    result["club_key"]=row["club_key"]
    result["registry_scope"]="82_OFFICIAL_URLS_NOT_82_VERIFIED_INJURY_FEEDS"
    return result
