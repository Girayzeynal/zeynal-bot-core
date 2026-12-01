"""Convert existing official article probe output to bounded club evidence candidates.

This stage intentionally does NOT turn names into native player IDs or infer
fixture, kickoff or publication clocks. It is safe to run on historical
research records without changing the production roster or score.
"""
from hybrid_engine.club_official_registry_bridge import official_club_hosts
from hybrid_engine.official_club_sources import _bounded_https

def article_evidence_candidates(article):
    if not isinstance(article,dict):
        raise ValueError("CLUB_ARTICLE_REQUIRED")
    key=article.get("club_key")
    if not isinstance(key,str):
        raise ValueError("CLUB_ARTICLE_KEY_REQUIRED")
    club,hosts=official_club_hosts(key)
    if article.get("league")!=club["league"]:
        raise ValueError("CLUB_ARTICLE_LEAGUE_MISMATCH")
    if article.get("status")!="OFFICIAL_ARTICLE_OBSERVED_NOT_ROSTER_VERIFIED":
        raise ValueError("CLUB_ARTICLE_NOT_OBSERVED")
    url=article.get("source_url")
    try:
        parsed=_bounded_https(url)
    except (ValueError, TypeError):
        raise ValueError("CLUB_ARTICLE_HOST_NOT_REGISTERED") from None
    if parsed.hostname not in hosts:
        raise ValueError("CLUB_ARTICLE_HOST_NOT_REGISTERED")
    if article.get("player_status_verified") is not False or article.get("model_input") is not False:
        raise ValueError("CLUB_ARTICLE_UNSAFE_PROMOTION")
    claims=article.get("injury_absence_claim_candidates") or []
    if type(claims) is not list or len(claims)>4:
        raise ValueError("CLUB_CLAIMS_BUDGET_EXCEEDED")
    output=[]
    for claim in claims:
        if not isinstance(claim,dict):
            raise ValueError("CLUB_CLAIM_INVALID")
        name=claim.get("player_name_text")
        if not isinstance(name,str) or not name.strip() or len(name)>160:
            raise ValueError("CLUB_CLAIM_PLAYER_NAME_INVALID")
        if claim.get("native_player_id") is not None or claim.get("fixture_id") is not None:
            raise ValueError("CLUB_CLAIM_UNEXPECTED_NATIVE_ID")
        if claim.get("model_input") is not False:
            raise ValueError("CLUB_CLAIM_UNSAFE_PROMOTION")
        output.append(dict(
            format="CLUB_OFFICIAL_TEXT_CANDIDATE_V1",
            club_key=key,league=club["league"],
            player_name_text=name.strip(),
            reported_status=claim.get("reported_status"),
            source_url=url,
            publication_time_status=article.get("publication_time_status"),
            published_utc=article.get("published_utc"),
            native_player_id=None,fixture_id=None,
            identity_verified=False,fixture_verified=False,
            forecast_eligible=False,minutes_eligible=False,
            model_input=False,production_changed=False,
            next_gate="PIN_NATIVE_PLAYER_FIXTURE_AND_PRETIPOFF_CLOCK",
        ))
    return output
