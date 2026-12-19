"""Explain native-final failures without replacing the authoritative verdict.

The production LedgerReports._result method remains the only validator. This
module replays its local archive_catalog call only to label a failed verdict.
It performs no network access and writes no files or database rows.
"""
import json
import os
from collections import Counter

from hybrid_engine.ledger_shape_diag import identity_diff


def _namespace(service):
    method = service._result
    function = getattr(method, "__func__", method)
    namespace = getattr(function, "__globals__", None)
    if not isinstance(namespace, dict):
        raise TypeError("PROBE_SERVICE_NAMESPACE_UNAVAILABLE")
    return namespace


def _last_frame(exc):
    """Return a safe innermost source location, never exception text."""
    tb, last = exc.__traceback__, None
    while tb is not None:
        last, tb = tb, tb.tb_next
    if last is None:
        return None
    code = last.tb_frame.f_code
    return f"{os.path.basename(code.co_filename)}:{code.co_name}:{last.tb_lineno}"


def _native_games(service, raw, forecast):
    namespace = _namespace(service)
    record = json.loads(raw)
    is_nba = record["league"] == "NBA"
    source = record["source_fixture"]
    native = {"events": source} if is_nba else {
        "total": len(source), "data": source}
    options = {} if is_nba else {
        "competition_code": namespace["resolve_league"](
            record["league"]).competition_code}
    bundle = namespace["archive_catalog"](
        native,
        provider="ESPN" if is_nba else "EUROLEAGUE_LIVE",
        season_start_year=int(forecast["season"].split("/")[0]),
        observed_at_utc=record["observed_at_utc"],
        ingested_at_utc=record["ingested_at_utc"],
        **options,
    )
    fixtures = bundle["payload"]["fixtures"]
    matches = [
        game for game in fixtures
        if game["canonical_id"] == forecast["fixture_id"]
    ]
    league = record["league"]
    context = {
        "provider": "ESPN" if is_nba else "EUROLEAGUE_LIVE",
        "league": "NBA" if is_nba else (
            "EuroCup" if options["competition_code"] == "U" else "EuroLeague"
        ),
        "season_start_year": int(forecast["season"].split("/")[0]),
    }
    return record, fixtures, matches, context


def _why_final_required(matches, fixtures, forecast, identity_context):
    detail = {
        "total_matches": len(matches),
        "eligible": sum(
            1 for game in matches
            if game["completed"] and game["periods"]),
    }
    if not matches:
        detail.update(
            payload_fixtures=len(fixtures),
            payload_completed=sum(1 for game in fixtures if game["completed"]),
        )
        label, identity_detail = identity_diff(
            fixtures, forecast, identity_context)
        detail["identity"] = {"label": label, **identity_detail}
        return "NO_FIXTURE_MATCH", detail
    if len(matches) != 1:
        return "ARCHIVE_REPLAY_DIVERGENCE", detail
    game = matches[0]
    if not game["completed"]:
        return "NOT_COMPLETED", detail
    if not game["periods"]:
        return "NO_PERIODS", detail
    # _result() rejected this exact replay although its predicate now passes.
    return "ARCHIVE_REPLAY_DIVERGENCE", detail


def _why_conflict(game, record, forecast):
    checks = {
        "home_team_id": (
            game["home_team_id"] == forecast["home"]["provider_id"]),
        "away_team_id": (
            game["away_team_id"] == forecast["away"]["provider_id"]),
        "provider_fixture_ids": bool(
            set(game["provider_fixture_ids"])
            & set(forecast["provider_fixture_ids"])),
        "start_ts_utc": (
            game["start_ts_utc"] == forecast["fixture_start_utc"]),
        "final_scores": game["final_scores"] == record["final_with_ot"],
        "periods": game["periods"] == record["periods"],
        "actual": [
            sum(game["periods"][side][:4]) for side in ("home", "away")
        ] == record["actual"],
    }
    return [field for field, passed in checks.items() if not passed]


def _explain(service, raw, forecast, exc):
    code = (
        exc.args[0]
        if exc.args and isinstance(exc.args[0], str)
        else ""
    )
    if not code.startswith("REPORT_"):
        code = "UNCODED_" + type(exc).__name__

    if code not in (
        "REPORT_NATIVE_FINAL_REQUIRED",
        "REPORT_NATIVE_SCORE_CONFLICT",
    ):
        return code, {}

    try:
        record, fixtures, matches, identity_context = _native_games(
            service, raw, forecast)
        if code == "REPORT_NATIVE_FINAL_REQUIRED":
            reason, detail = _why_final_required(
                matches, fixtures, forecast, identity_context)
            return f"{code}/{reason}", detail

        eligible = [
            game for game in matches
            if game["completed"] and game["periods"]
        ]
        if len(matches) != 1 or len(eligible) != 1:
            return "REPORT_NATIVE_SCORE_CONFLICT/ARCHIVE_REPLAY_DIVERGENCE", {
                "total_matches": len(matches),
                "eligible": len(eligible),
            }
        return code, {"fields": _why_conflict(
            eligible[0], record, forecast)}
    except Exception as probe_exc:
        # Keep the original verdict; report only the probe exception class.
        return code, {"probe_failed": type(probe_exc).__name__}


def classify_result(service, raw, pin, forecast):
    """Return (category, reason, detail); category is verified/missing/invalid."""
    if raw is None:
        return "missing", "NO_RESULT_ROW", {}
    try:
        record = service._result(raw, pin, forecast)
        if record["observed_at_utc"] <= forecast["fixture_start_utc"]:
            return "invalid", "REPORT_FINAL_BEFORE_TIPOFF", {}
        return "verified", "OK", {}
    except Exception as exc:
        reason, detail = _explain(service, raw, forecast, exc)
        detail = dict(detail)
        detail["exc"] = type(exc).__name__
        detail["at"] = _last_frame(exc)
        return "invalid", reason, detail


def verdict_row(league, fixture_id, verdict):
    """Preserve the full classifier detail in the aggregate input row."""
    return (league, fixture_id, *verdict)


def tally(rows):
    """Aggregate prediction-record and unique-fixture outcomes separately."""
    output = {}
    fixture_categories = {}

    for league, fixture_id, category, reason, detail in rows:
        if category not in ("verified", "missing", "invalid"):
            category, reason = "invalid", "INVALID_CLASSIFICATION_CATEGORY"
        entry = output.setdefault(league, {
            "predictions": {
                "verified": 0, "missing": 0, "invalid": Counter(),
            },
            "where": {},
            "fields": Counter(),
            "probe_failures": Counter(),
            "identity": Counter(),
            "exceptions": Counter(),
            "fixtures": {
                "total": 0, "verified_only": 0, "invalid_only": 0,
                "missing_only": 0, "mixed": 0, "with_verified": 0,
            },
        })

        prediction_counts = entry["predictions"]
        if category == "invalid":
            prediction_counts["invalid"][reason] += 1
            if detail.get("at"):
                entry["where"].setdefault(reason, Counter())[
                    detail["at"]] += 1
            entry["fields"].update(detail.get("fields") or [])
            if detail.get("probe_failed"):
                entry["probe_failures"][detail["probe_failed"]] += 1
            identity = detail.get("identity") or {}
            if identity.get("label"):
                entry["identity"][identity["label"]] += 1
            if detail.get("exc"):
                entry["exceptions"][detail["exc"]] += 1
        else:
            prediction_counts[category] += 1

        fixture_categories.setdefault((league, fixture_id), set()).add(category)

    for (league, _fixture_id), categories in fixture_categories.items():
        counts = output[league]["fixtures"]
        counts["total"] += 1
        if "verified" in categories:
            counts["with_verified"] += 1
        if len(categories) > 1:
            counts["mixed"] += 1
        elif categories == {"verified"}:
            counts["verified_only"] += 1
        elif categories == {"invalid"}:
            counts["invalid_only"] += 1
        else:
            counts["missing_only"] += 1

    return output


def render(summary, *, max_reasons=8, max_locations=3):
    """Bounded plain-text summary; never render raw exception messages."""
    lines = []
    for league, entry in sorted(summary.items()):
        predictions = entry["predictions"]
        fixtures = entry["fixtures"]
        invalid_total = sum(predictions["invalid"].values())
        lines.append(
            f"{league} | tahmin: doğrulanmış {predictions['verified']} | "
            f"sonuç yok {predictions['missing']} | geçersiz {invalid_total}"
        )
        lines.append(
            f"  fixture: {fixtures['total']} | yalnız doğrulanmış "
            f"{fixtures['verified_only']} | yalnız geçersiz "
            f"{fixtures['invalid_only']} | yalnız sonuçsuz "
            f"{fixtures['missing_only']} | karışık {fixtures['mixed']}"
        )
        for reason, count in predictions["invalid"].most_common(max_reasons):
            lines.append(f"  {reason}: {count}")
            locations = entry["where"].get(reason, Counter())
            for location, location_count in locations.most_common(max_locations):
                lines.append(f"    - {location} x{location_count}")
        if entry["fields"]:
            lines.append(
                "  tutmayan alanlar: " + ", ".join(
                    f"{field} {count}"
                    for field, count in entry["fields"].most_common(7)
                )
            )
        if entry["probe_failures"]:
            lines.append(
                "  probe hataları: " + ", ".join(
                    f"{name} {count}"
                    for name, count in entry["probe_failures"].most_common(3)
                )
            )
        if entry["identity"]:
            lines.append(
                "  kimlik teşhisi: " + ", ".join(
                    f"{label} {count}"
                    for label, count in entry["identity"].most_common(3)
                )
            )
    return lines
