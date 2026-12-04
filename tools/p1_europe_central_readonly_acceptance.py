"""Independent European archive and central-agent containment evidence.

No repair, source requests, activation, new forecast or archive mutation.
A containment pass is NOT a claim that the physical EPERM disappeared.
"""
import json
import os
from pathlib import Path
import socket
import sys
import time

ROOT = Path("/home/userland/zeynal-test-isolated/data")
KNOWN_CYCLE = "cycle-1796294466971926737"


def deny(*args, **kwargs):
    raise PermissionError("P1_NETWORK_OR_WRITE_DENIED")


def main():
    socket.socket.connect = deny
    socket.socket.connect_ex = deny
    socket.create_connection = deny
    socket.getaddrinfo = deny
    original_open = os.open

    def read_only_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            return deny()
        return original_open(path, flags, *args, **kwargs)

    os.open = read_only_open
    from hybrid_engine.data import local_path
    from hybrid_engine.europe_live import EuropeanRegistry, EuropeanService
    from hybrid_engine.europe_reports import EuropeanReports
    from hybrid_engine.unified_results_view import normalized_rows
    from hybrid_engine.runtime_reports import failure
    from hybrid_engine.pipeline_orchestrator import (
        archive_inventory, read_generation, read_generation_relative,
        BLOCKED_CYCLE_RESERVE,
    )

    class ReadOnlyRegistry(EuropeanRegistry):
        def __init__(self, league, path):
            self.root = local_path(path)
            self.league = league

    class ReadOnlyService(EuropeanService):
        def __init__(self, league, path):
            self.league = league
            self.registry = ReadOnlyRegistry(league, path)

    now = int(time.time())
    europe = {}
    for league in ("EUROLEAGUE", "EUROCUP"):
        folder = ROOT / "europe" / league.lower()
        started = time.monotonic()
        item = dict(path=str(folder), status="NOT_ACCEPTED")
        try:
            if not folder.is_dir():
                raise ValueError("EUROPE_INDEPENDENT_ARCHIVE_MISSING")
            report = EuropeanReports(ReadOnlyService(league, folder)).read(league, None)
            fixtures = normalized_rows(report, league)
            finals = {r["fixture_id"] for rows in fixtures for r in rows if r.get("actual") is not None}
            eligible = set()
            for rows in fixtures:
                for row in rows:
                    if (row.get("actual") is None or row.get("legacy_publication_clock_unrecorded")
                            or row.get("eligible_for_live_performance") is not True
                            or row["model_version"] != "BAYES_QMC"):
                        continue
                    clocks = [row.get(k) for k in ("prediction_generated_at_utc",
                              "first_archived_at_utc", "fixture_start_utc", "label_available_utc")]
                    if all(type(v) is int for v in clocks) and 0 < clocks[0] <= clocks[1] < clocks[2] < clocks[3] <= now:
                        eligible.add(row["fixture_id"])
            item.update(status="INDEPENDENT_ARCHIVE_PASS" if eligible else "NO_ELIGIBLE_VERIFIED_FINAL",
                        archived=len(fixtures), verified_final_fixtures=len(finals),
                        eligible_fixtures=len(eligible), model="BAYES_QMC")
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            item.update(reason=failure(exc), errno=getattr(exc, "errno", None))
        item["elapsed_seconds"] = round(time.monotonic()-started, 3)
        europe[league] = item
        print(json.dumps(dict(europe={league:item}), ensure_ascii=False), flush=True)

    central = dict(status="NOT_ACCEPTED")
    started = time.monotonic()
    root = ROOT / "central-agents"
    try:
        blocked, recovered = [], []
        folders, used, ready, incomplete = archive_inventory(root, blocked=blocked, recovered=recovered)
        blocked_paths = {v["folder"] for v in blocked}
        target = root / KNOWN_CYCLE
        if not ready:
            raise ValueError("CENTRAL_NO_READABLE_GENERATION")
        if blocked_paths.intersection(ready):
            raise ValueError("CENTRAL_BLOCKED_GENERATION_ADMITTED")
        if any(v["charged_bytes"] < BLOCKED_CYCLE_RESERVE for v in blocked):
            raise ValueError("CENTRAL_BLOCKED_RESERVE_MISSING")
        latest = ready[-1]
        cycle, seals = (read_generation_relative(latest)[:2] if latest in recovered
                        else read_generation(latest))
        if len(seals) != 4:
            raise ValueError("CENTRAL_FOUR_SEALS_REQUIRED")
        target_state = "UNVERIFIED"
        if target in blocked_paths:
            target_state = "INACCESSIBLE_PRESERVED_EXCLUDED"
        elif target in ready:
            target_cycle, target_seals = (read_generation_relative(target)[:2] if target in recovered
                                          else read_generation(target))
            if len(target_seals) == 4:
                target_state = "READABLE_FOUR_SEALS_VERIFIED"
        central.update(status=("CONTAINMENT_PASS_NOT_PHYSICAL_REPAIR" if target_state == "INACCESSIBLE_PRESERVED_EXCLUDED"
                               else "KNOWN_CYCLE_READ_PASS" if target_state == "READABLE_FOUR_SEALS_VERIFIED"
                               else "KNOWN_CYCLE_NOT_VERIFIED"),
                       known_cycle=KNOWN_CYCLE, known_cycle_state=target_state,
                       listed=len(folders), ready=len(ready), incomplete=len(incomplete),
                       inaccessible=len(blocked), reserved_bytes=sum(v["charged_bytes"] for v in blocked),
                       accounted_bytes=used, latest_verified_cycle=cycle, latest_verified_seals=len(seals),
                       blocked=[dict(cycle=v["folder"].name, operation=v["error"].operation,
                                     errno=v["error"].errno, relative_refusal=v.get("relative_refusal"))
                                for v in blocked])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        central.update(reason=failure(exc), errno=getattr(exc, "errno", None))
    central["elapsed_seconds"] = round(time.monotonic()-started, 3)
    accepted = (all(v["status"] == "INDEPENDENT_ARCHIVE_PASS" for v in europe.values())
                and central["status"] in ("CONTAINMENT_PASS_NOT_PHYSICAL_REPAIR", "KNOWN_CYCLE_READ_PASS"))
    print(json.dumps(dict(europe=europe, central=central,
                          acceptance_scope="INDEPENDENT_EUROPE_AND_CENTRAL_CONTAINMENT_ONLY",
                          acceptance="PASS" if accepted else "NOT_ACCEPTED",
                          physical_repair_performed=False, staging_acceptance=False,
                          source_requests=0), ensure_ascii=False), flush=True)
    return 0 if accepted else 1


if __name__ == "__main__":
    sys.exit(main())
