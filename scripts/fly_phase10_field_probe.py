"""Faz 1.0 read-only field probe of the production prediction ledger (matrix 1.0).

Runs once on the existing machine through fly-readonly-archive-audit.yml (mode phase10_field_probe).
The workflow fetches this file into memory, checks its SHA-256 and executes it from memory with
python3 -B: nothing is downloaded to disk and no bytecode is written.

What it does:
- Opens the ledger with sqlite3 URI mode=ro and PRAGMA query_only=ON; never INSERT, UPDATE,
  DELETE, ALTER, CREATE, VACUUM, repair or immutable=1. It writes no file.
- Copies the rows it needs inside one short read transaction (hard limit READ_DEADLINE_SECONDS,
  measured from BEGIN to its end, while the shared lock is held) and closes it; JSON is decoded
  afterwards, outside the transaction.
- Reports journal mode, file states before and after, and PRAGMA data_version around the read.
- Prints exactly one line, PHASE10_PROBE_JSON:{...}: table and column names, types and counts
  only. No team, player, user or chat identifiers, no raw payload, URL, token or forecast value.
  Published counts of 1 or 2 are shown as "1-2" (the GitHub Actions log is public); the
  AVAILABLE / PARTIAL / MISSING classification uses exact counts.

A hot or locked rollback journal stops the probe with HOT_JOURNAL_OR_LOCKED and no partial result.
"""
import hashlib
import json
import math
import os
import sqlite3
import stat
import sys
import time

FORMAT = "PHASE10_READ_ONLY_FIELD_PROBE_V1"
PREFIX = "PHASE10_PROBE_JSON:"
DEFAULT_LEDGER = "/data/prediction_ledger.sqlite"
READ_DEADLINE_SECONDS = 0.25
BUSY_TIMEOUT_SECONDS = 0.05
MAX_ROWS = 200_000
MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
SIDE_SUFFIXES = ("-journal", "-wal", "-shm")
QUANTILES = ("p05", "p25", "p50", "p75", "p95")

# PR-6 checklist (matrix 1.0 / 1.1). "expected" is what the stored record format implies today;
# an item marked MISSING there is a known gap, reported as a finding.
CHECKLIST = (
    ("regulation_probabilities", "snapshot",
     "prediction.simulation home/away regulation win and regulation tie probabilities", None),
    ("regulation_probabilities_sum_to_one", "snapshot",
     "the three regulation probabilities are finite, non-negative and sum to 1 within 1e-6", None),
    ("total_quantiles_p05_p95", "snapshot", "prediction.simulation.total_quantiles p05..p95, ordered", None),
    ("total_quantiles_p10_p90", "snapshot", "p10 and p90 total quantiles", "MISSING"),
    ("margin_quantiles", "snapshot", "quantiles of the home margin", "MISSING"),
    ("point_projection", "snapshot", "prediction home, away, total and margin", None),
    ("prediction_clock", "snapshot", "prediction_generated_at_utc", None),
    ("fixture_start_clock", "snapshot", "fixture_start_utc (horizon groups)", None),
    ("model_digest", "snapshot", "model_digest in the payload equals the key column", None),
    ("commit_receipt", "snapshot", "a commit receipt whose snapshot_sha256 equals the stored sha256", None),
    ("receipt_clock_order", "snapshot", "receipt completed_utc >= snapshot created_utc", None),
    ("result_actual_regulation", "result", "actual = [home, away] regulation score", None),
    ("result_final_with_ot", "result", "final_with_ot kept separately from actual", None),
    ("result_scope_regulation_only", "result", "scope column REGULATION_ONLY", None),
    ("result_matches_snapshot", "result", "a result row has a snapshot with the same league and fixture_id", None),
)


def canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def published(count):
    """Counts as they appear in the public log: 1 and 2 become "1-2"."""
    return "1-2" if count in (1, 2) else count


def file_state(path, *, with_hash):
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return dict(exists=False)
    state = dict(exists=True, bytes=info.st_size, mtime_ns=info.st_mtime_ns,
                 mode=stat.filemode(info.st_mode))
    if with_hash and stat.S_ISREG(info.st_mode):
        h = hashlib.sha256()
        with open(path, "rb") as stream:             # read-only open
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
        state["sha256"] = h.hexdigest()
    return state


def files(path, *, with_hash):
    return {"main": file_state(path, with_hash=with_hash),
            **{suffix: file_state(path + suffix, with_hash=False) for suffix in SIDE_SUFFIXES}}


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def snapshot_checks(payload, column_digest, column_sha, receipt, created_utc):
    p = payload.get("prediction") if isinstance(payload.get("prediction"), dict) else {}
    sim = p.get("simulation") if isinstance(p.get("simulation"), dict) else {}
    probs = [sim.get(k) for k in ("home_regulation_win_probability", "away_regulation_win_probability",
                                  "regulation_tie_probability")]
    quant = sim.get("total_quantiles") if isinstance(sim.get("total_quantiles"), dict) else {}
    values = [quant.get(k) for k in QUANTILES]
    has_probs = all(number(x) for x in probs)
    return {
        "regulation_probabilities": has_probs,
        "regulation_probabilities_sum_to_one": has_probs and all(x >= 0 for x in probs)
        and abs(sum(probs) - 1.0) <= 1e-6,
        "total_quantiles_p05_p95": all(number(x) for x in values) and values == sorted(values),
        "total_quantiles_p10_p90": number(quant.get("p10")) and number(quant.get("p90")),
        "margin_quantiles": isinstance(sim.get("margin_quantiles"), dict) and bool(sim.get("margin_quantiles")),
        "point_projection": all(number(p.get(k)) for k in ("home", "away", "total", "margin")),
        "prediction_clock": type(payload.get("prediction_generated_at_utc")) is int,
        "fixture_start_clock": type(payload.get("fixture_start_utc")) is int,
        "model_digest": payload.get("model_digest") == column_digest,
        "commit_receipt": receipt is not None and receipt[0] == column_sha,
        "receipt_clock_order": receipt is not None and type(receipt[1]) is int and type(created_utc) is int
        and receipt[1] >= created_utc,
    }


def result_checks(payload, scope, has_snapshot):
    actual, final = payload.get("actual"), payload.get("final_with_ot")
    pair = lambda v: isinstance(v, list) and len(v) == 2 and all(type(x) is int and x >= 0 for x in v)
    return {
        "result_actual_regulation": pair(actual),
        "result_final_with_ot": pair(final) and "final_with_ot" in payload and "actual" in payload,
        "result_scope_regulation_only": scope == "REGULATION_ONLY",
        "result_matches_snapshot": has_snapshot,
    }


def classify(present, total, expected):
    if total == 0:
        status = "MISSING"
    elif present == total:
        status = "AVAILABLE"
    elif present == 0:
        status = "MISSING"
    else:
        status = "PARTIAL"
    row = dict(status=status, present=published(present), rows=published(total))
    if expected is not None:
        row["expected"] = expected
        row["as_expected"] = status == expected
    return row


def past(deadline):
    """The single deadline test used inside the read transaction."""
    return time.monotonic() > deadline


def read_rows(path, deadline_seconds):
    """Copy what is needed inside one short read transaction; returns (rows, timings, meta)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS,
                           isolation_level=None)
    try:
        conn.execute("PRAGMA query_only=ON")
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        version_before = conn.execute("PRAGMA data_version").fetchone()[0]
        rows, budget = {}, [0]
        started = time.monotonic()
        deadline = started + deadline_seconds
        conn.set_progress_handler(lambda: int(past(deadline)), 100)

        def check_deadline():
            if past(deadline):
                raise sqlite3.OperationalError("interrupted: read deadline")
        conn.execute("BEGIN")
        try:
            tables = conn.execute("SELECT name,type FROM sqlite_master WHERE type IN ('table','index','trigger') "
                                  "ORDER BY type,name").fetchall()
            schema, counts = {}, {}
            for name, kind in tables:
                if kind != "table" or name.startswith("sqlite_"):
                    schema.setdefault(kind + "s", []).append(name)
                    continue
                quoted = '"' + name.replace('"', '""') + '"'
                schema.setdefault("tables", []).append(name)
                schema.setdefault("columns", {})[name] = [
                    dict(name=c[1], type=c[2], not_null=bool(c[3]), primary_key=bool(c[5]))
                    for c in conn.execute(f"PRAGMA table_info({quoted})")]
                counts[name] = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
                check_deadline()

            def fetch(sql):
                out = []
                cursor = conn.execute(sql)
                while True:
                    chunk = cursor.fetchmany(500)
                    check_deadline()
                    if not chunk:
                        return out
                    for row in chunk:
                        budget[0] += sum(len(x) for x in row if isinstance(x, (str, bytes)))
                        if len(out) >= MAX_ROWS or budget[0] > MAX_PAYLOAD_BYTES:
                            raise OverflowError("PROBE_ROW_OR_BYTE_BUDGET_EXCEEDED")
                        out.append(row)
            names = set(counts)
            if "live_analysis_snapshots" in names:
                rows["snapshots"] = fetch("SELECT league,fixture_id,model_digest,created_utc,payload,sha256 "
                                          "FROM live_analysis_snapshots")
            if "live_analysis_commit_receipts" in names:
                rows["receipts"] = fetch("SELECT league,fixture_id,model_digest,snapshot_sha256,completed_utc "
                                         "FROM live_analysis_commit_receipts")
            if "verified_analysis_results" in names:
                rows["results"] = fetch("SELECT league,fixture_id,scope,payload,sha256 FROM verified_analysis_results")
        finally:
            read_seconds = time.monotonic() - started
            conn.set_progress_handler(None, 0)       # the deadline must never interrupt the ROLLBACK
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        if read_seconds > deadline_seconds:
            raise sqlite3.OperationalError("interrupted: read deadline")
        version_after = conn.execute("PRAGMA data_version").fetchone()[0]
    finally:
        conn.close()
    meta = dict(journal_mode=journal_mode, data_version_changed=version_before != version_after,
                read_seconds=round(read_seconds, 4))
    return rows, schema, counts, meta


def analyse(rows):
    receipts = {(r[0], r[1], r[2]): (r[3], r[4]) for r in rows.get("receipts", [])}
    snapshot_keys = set()
    checks = {name: [0, 0] for name, *_ in CHECKLIST}
    decode_errors = dict(snapshot_json=0, snapshot_hash=0, result_json=0, result_hash=0)
    per_digest, versions = {}, {}
    for league, fixture, model, created, raw, sha in rows.get("snapshots", []):
        snapshot_keys.add((league, fixture))
        per_digest[model] = per_digest.get(model, 0) + 1
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            decode_errors["snapshot_json"] += 1
            continue
        if not isinstance(payload, dict):
            decode_errors["snapshot_json"] += 1
            continue
        if canonical_digest(payload) != sha:
            decode_errors["snapshot_hash"] += 1
        version = payload.get("model_version")
        versions[version if isinstance(version, str) and len(version) <= 80 else "UNREADABLE"] = \
            versions.get(version if isinstance(version, str) and len(version) <= 80 else "UNREADABLE", 0) + 1
        for name, ok in snapshot_checks(payload, model, sha, receipts.get((league, fixture, model)), created).items():
            checks[name][1] += 1
            checks[name][0] += bool(ok)
    scopes = {}
    for league, fixture, scope, raw, sha in rows.get("results", []):
        scopes[scope] = scopes.get(scope, 0) + 1
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            decode_errors["result_json"] += 1
            continue
        if not isinstance(payload, dict):
            decode_errors["result_json"] += 1
            continue
        if canonical_digest(payload) != sha:
            decode_errors["result_hash"] += 1
        for name, ok in result_checks(payload, scope, (league, fixture) in snapshot_keys).items():
            checks[name][1] += 1
            checks[name][0] += bool(ok)
    receipt_keys = set(receipts)
    snapshot_full = {(r[0], r[1], r[2]) for r in rows.get("snapshots", [])}
    return dict(
        checklist={name: dict(classify(*checks[name], expected), source=source, meaning=meaning)
                   for name, source, meaning, expected in CHECKLIST},
        records_per_model_digest={model[:12]: published(n) for model, n in sorted(per_digest.items())},
        model_versions={v: published(n) for v, n in sorted(versions.items())},
        result_scopes={str(s): published(n) for s, n in sorted(scopes.items(), key=lambda x: str(x[0]))},
        identity=dict(receipts_without_snapshot=published(len(receipt_keys - snapshot_full)),
                      snapshots_without_receipt=published(len(snapshot_full - receipt_keys))),
        decode_errors={k: published(v) for k, v in decode_errors.items()})


def probe(path=None, *, deadline_seconds=READ_DEADLINE_SECONDS):
    started = time.monotonic()
    path = path or os.environ.get("PREDICTION_LEDGER_DB") or DEFAULT_LEDGER
    result = dict(format=FORMAT, status="NOT_COMPLETED", stop_reason=None, read_seconds=None,
                  read_deadline_seconds=deadline_seconds,
                  read_deadline_scope="SQLITE_READ_TRANSACTION_ONLY_BEGIN_TO_END_LOCK_HELD;"
                                      "PYTHON_START_HTTPS_FETCH_SHA256_AND_JSON_DECODE_EXCLUDED",
                  writes_attempted_by_probe=0,
                  write_evidence="HOOKED_LOCAL_TESTS_PLUS_JOURNAL_MODE",
                  forbidden_operations_used=False, immutable_uri_used=False)
    before = files(path, with_hash=False)
    result["files_before"] = before
    if not before["main"].get("exists"):
        result.update(status="STOPPED", stop_reason="LEDGER_NOT_FOUND")
        return result
    journal = before["-journal"]
    if journal.get("exists") and journal.get("bytes", 0) > 0:
        result.update(status="STOPPED", stop_reason="HOT_JOURNAL_OR_LOCKED")
        return result
    try:
        rows, schema, counts, meta = read_rows(path, deadline_seconds)
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        reason = ("READ_DEADLINE_EXCEEDED" if "interrupt" in text else
                  "HOT_JOURNAL_OR_LOCKED" if ("locked" in text or "busy" in text or "readonly" in text
                                              or "read-only" in text) else "SQLITE_OPEN_OR_READ_FAILED")
        result.update(status="STOPPED", stop_reason=reason)
        return result
    except sqlite3.DatabaseError:
        result.update(status="STOPPED", stop_reason="SQLITE_OPEN_OR_READ_FAILED")
        return result
    except OverflowError as exc:
        result.update(status="STOPPED", stop_reason=str(exc))
        return result
    result.update(meta)
    result["schema"] = schema
    result["row_counts"] = {name: published(n) for name, n in sorted(counts.items())}
    result.update(analyse(rows))
    after = files(path, with_hash=True)
    before_main, after_main = before["main"], after["main"]
    result["files_after"] = after
    result["change_indicators"] = dict(
        primary=dict(data_version_changed=meta["data_version_changed"],
                     main_bytes_or_mtime_changed=(before_main.get("bytes"), before_main.get("mtime_ns"))
                     != (after_main.get("bytes"), after_main.get("mtime_ns")),
                     side_files_changed={s: before[s] != after[s] for s in SIDE_SUFFIXES}),
        secondary="main sha256 taken after the read, outside the transaction (files_after.main.sha256)",
        meaning="indicators only: a change can come from the bot committing during the probe")
    result["no_file_written_claim"] = (
        "DELETE_JOURNAL_MODE_READ_ONLY_CONNECTION_WRITES_NO_FILE" if meta["journal_mode"] == "delete" else
        "NOT_CLAIMED_IN_" + str(meta["journal_mode"]).upper() +
        "_MODE_READERS_UPDATE_WAL_INDEX_READ_MARKS_NOT_DATABASE_CONTENT")
    result["status"] = "PROBE_FINISHED"
    result["total_seconds"] = round(time.monotonic() - started, 3)
    return result


def main():
    try:
        report = probe()
    except Exception as exc:                          # never print a raw message (it could hold a path)
        report = dict(format=FORMAT, status="STOPPED", stop_reason="PROBE_INTERNAL_ERROR",
                      error_type=type(exc).__name__)
    sys.stdout.write(PREFIX + json.dumps(report, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"), allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
