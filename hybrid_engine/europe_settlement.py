"""User-triggered settlement of verified EuroLeague / EuroCup finals (one league per run).

No new write logic: results are written only by hybrid_engine.europe_result_writer
(reconcile_europe), the same writer /analyze uses for EUROLEAGUE_LIVE catalogs since
#246. It selects the native row by ``identifier``, replays it exactly as the report
reader will, re-checks fixture identity (provider ids, tipoff, both team ids), refuses
an empty or non-replayable source per fixture, never updates an existing result and
aborts that call (one transaction per season catalog) on a conflicting result or
fixture. Atomicity is per season catalog: when several seasons are due, results of a
season already committed stay if a later season fails; the command reports the count
committed before the error.

This module only decides whether a fetch is needed and which season catalog to fetch:
the due list comes from the runtime reader's verified forecasts of that league
(fail closed unless status is VERIFIED_LIVE_REPORT). It calls reconcile_europe
directly, never ledger.reconcile, so the registered pinned reconcile (which stored
empty sources for Europe) can never be selected by the ledger class in use.
"""
import time

from core.league_identity import resolve_league
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog

LEAGUES = ("EUROLEAGUE", "EUROCUP")
PROVIDER = "EUROLEAGUE_LIVE"


def settle_europe(ledger, league, *, fetcher=fetch_document, progress=None):
    """Returns counts, per-fixture refusals and unavailable seasons; raises on fatal errors.

    ``progress`` (optional dict) receives ``written`` after each committed season, so a
    caller can report what was already committed if a later season fails.
    """
    from hybrid_engine.europe_result_writer import reconcile_europe
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    from providers.season_participants import ParticipantSourceError
    from verified_analysis import _europe_catalog_url
    from verified_history import checked_fetch

    code = resolve_league(league).code
    if code not in LEAGUES:
        raise ValueError("EUROPE_SETTLEMENT_LEAGUE_UNSUPPORTED")
    progress = {} if progress is None else progress
    progress["written"] = 0
    reader = RuntimeLedgerReports(ledger.path)
    initial = reader.read(code)
    if initial.get("status") != "VERIFIED_LIVE_REPORT":
        raise ValueError("SETTLEMENT_ARCHIVE_NOT_VERIFIED:" + str(initial.get("status")))
    forecasts = [f for f in initial.get("forecasts", []) if f.get("league") == code]
    names = {f["fixture_id"]: f"{f.get('home')} – {f.get('away')}" for f in forecasts}
    now = int(time.time())
    due = [f for f in forecasts if f["actual"] is None and f["fixture_start_utc"] < now]
    result = dict(league=code, checked=len(forecasts), due=len(due), settled=0, pending=initial.get("pending"),
                  refusals=[], unavailable_seasons=[], excluded_count=initial.get("excluded_count", 0),
                  status="CHECKED")
    if not due:
        return result
    competition = resolve_league(code).competition_code
    refusals = []
    for year in sorted({int(f["season"].split("/")[0]) for f in due}):
        url = _europe_catalog_url(code, year)
        try:
            receipt = checked_fetch(fetcher, PROVIDER, url)
        except (ParticipantSourceError, OSError) as exc:
            reason = str(exc) if str(exc).isupper() and len(str(exc)) < 80 else type(exc).__name__
            result["unavailable_seasons"].append(dict(season=year, reason=reason))
            continue
        catalog = archive_catalog(receipt["document"], provider=PROVIDER, season_start_year=year,
                                  competition_code=competition, observed_at_utc=receipt["observed_at_utc"],
                                  ingested_at_utc=receipt["ingested_at_utc"],
                                  regular_season_filter=True)   # as /analyze: playoff rows are excluded, not fatal
        for g in catalog["payload"]["fixtures"]:
            if g["completed"] and g["start_ts_utc"] >= receipt["observed_at_utc"]:
                raise ValueError("SETTLEMENT_FINAL_BEFORE_TIPOFF")
        result["settled"] += reconcile_europe(ledger, catalog, trusted_sha256=catalog["sha256"], refusals=refusals)
        progress["written"] = result["settled"]
    seen = {}
    for item in refusals:                       # one line per fixture, however many versions forecast it
        if item["league"] != code:
            continue
        key = (item["fixture_id"], item["reason"])
        seen[key] = seen.get(key, 0) + 1
    result["refusals"] = [dict(fixture_id=f, reason=r, records=n, match=names.get(f)) for (f, r), n in sorted(seen.items())]
    after = reader.read(code)
    if after.get("status") != "VERIFIED_LIVE_REPORT":
        raise ValueError("SETTLEMENT_ARCHIVE_NOT_VERIFIED:" + str(after.get("status")))
    result["pending"] = after.get("pending")
    if result["unavailable_seasons"]:
        result["status"] = "SOURCE_INCOMPLETE"
    return result
