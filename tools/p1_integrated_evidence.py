"""Strict read-only reporting for integrated archive and existing staging seals."""
import hashlib
import json
from pathlib import Path
import sys

LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")
BASELINE = {"NBA":138, "EUROLEAGUE":31, "EUROCUP":13}


def summarize_leagues(archives, comparisons, scan_state, protocol_failures):
    matches = {code:set() for code in LEAGUES}
    groups = dict.fromkeys(LEAGUES,0)
    for _, by_group in comparisons:
        for rows in by_group.values():
            present = set()
            for _, base in rows:
                code = base["league"]
                matches[code].add((base["season"],base["fixture_id"]))
                present.add(code)
            for code in present:
                groups[code] += 1
    result = {}
    for code in LEAGUES:
        archive = archives.get(code,{})
        eligible = archive.get("eligible_fixtures")
        reason = archive.get("reason")
        read = archive.get("status") == "READ"
        matched = len(matches[code])
        state = "PARTIAL"
        if read and type(eligible) is int and eligible >= BASELINE[code] and scan_state == "COMPLETE" and not protocol_failures:
            state = "COMPLETE" if matched == eligible else "PARTIAL"
        result[code] = dict(archive_status=archive.get("status","NOT_OBSERVED"),
                            archive_reason=reason, eligible_fixtures=eligible,
                            baseline_eligible=BASELINE[code], matched_unique_fixtures=matched,
                            unmatched_eligible=(eligible-matched if read and type(eligible) is int else None),
                            paired_groups=groups[code], coverage_state=state,
                            protocol_scan_state=scan_state,
                            inaccessible=bool(reason and reason.startswith("INACCESSIBLE_")),
                            unassigned_protocol_failures=len(protocol_failures))
    return result


def staging_seal(root):
    from hybrid_engine import pipeline_orchestrator as po
    blocked,recovered = [],[]
    folders,_,ready,incomplete = po.archive_inventory(root,blocked=blocked,recovered=recovered)
    if not ready:
        raise ValueError("CENTRAL_NO_READABLE_GENERATION")
    folder = ready[-1]
    cycle,seals = (po.read_generation_relative(folder)[:2] if folder in recovered
                   else po.read_generation(folder))
    a3 = seals[2]["payload"]
    data = a3.get("data",{})
    paired = data.get("reports",{}).get("paired_archive",{})
    coverage = paired.get("coverage",{})
    implementation = hashlib.sha256(Path(po.__file__).read_bytes()).hexdigest()
    same = a3.get("implementation_sha256") == implementation
    elapsed = a3["seconds"]
    observed = a3.get("status")
    # A seal proves the historical cycle, not current activation or delivery.
    state = "PASS" if same and elapsed < 90 and observed == "PASS" and coverage.get("state") == "COMPLETE" and not data.get("errors") and all(paired.get("archives",{}).get(code,{}).get("status")=="READ" and paired["archives"][code].get("eligible_fixtures",0)>=BASELINE[code] for code in LEAGUES) and data.get("network_requests")==0 else ("NEEDS_SLICE" if elapsed>=90 or coverage.get("state")=="PENDING" else "PARTIAL")
    return dict(scope="LATEST_EXISTING_SEALED_STAGING_CYCLE_NOT_NEW_EXECUTION",
                cycle=cycle, completed_at_utc=a3["completed_at_utc"],
                elapsed_seconds=elapsed, stage_limit_seconds=90,
                acceptance=state, a3_status=observed, reason=a3.get("reason"),
                implementation_matches_checkout=same,
                implementation_sha256=a3.get("implementation_sha256"),
                checkout_implementation_sha256=implementation,
                records=a3["records"], coverage=coverage,
                archives=paired.get("archives",{}), errors=data.get("errors",{}),
                network_requests=data.get("network_requests"),
                slices=None, slices_reason="SEALED_CYCLE_DOES_NOT_PROVE_CUMULATIVE_SLICE_COUNT",
                verified_seals=len(seals), listed=len(folders), incomplete=len(incomplete),
                inaccessible=[dict(cycle=v["folder"].name,operation=v["error"].operation,
                                   errno=v["error"].errno) for v in blocked],
                telegram_delivery_verified=False)


def main():
    import socket
    def deny(*args, **kwargs):
        raise PermissionError("P1_NETWORK_DENIED")
    socket.socket.connect=deny
    socket.socket.connect_ex=deny
    socket.create_connection=deny
    socket.getaddrinfo=deny
    try:
        result=staging_seal(Path("/home/userland/zeynal-test-isolated/data/central-agents"))
    except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
        result=dict(scope="SEALED_STAGING_CYCLE",acceptance="PARTIAL",
                    reason=type(exc).__name__,errno=getattr(exc,"errno",None))
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return 0 if result["acceptance"]=="PASS" else 1


if __name__=="__main__":
    sys.exit(main())
