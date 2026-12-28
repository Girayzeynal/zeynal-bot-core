"""Per-process /analyze counters for /test runtime (matrix 1.2).

Memory only: every process starts from zero, a restart resets them, nothing is written to /data
or any file. They count what the handler did; they never change a forecast, a seal or a reply.

Each request ends in exactly one outcome, so the outcomes add up to the requests. A failed
Telegram reply is counted separately and never as an analysis error.
"""
import os
import threading
import time
import uuid

SCOPE = "PROCESS_MEMORY_RESETS_ON_RESTART"
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")
OTHER_LEAGUE = "OTHER"
OUTCOMES = ("NEW_FORECAST", "ARCHIVE_SHOWN", "ABSTAIN", "ANALYSIS_ERROR", "PARAMETER_ERROR",
            "RESEARCH_ONLY", "HANDLER_ERROR")
ABSTAIN_CATEGORIES = ("ZAMAN", "KAYNAK", "MODEL_KAPISI", "ARSIV", "SINIFLANAMADI")
LATENCY_LABELS = ("<1s", "1-3s", "3-10s", "10-30s", ">=30s")
LATENCY_BOUNDS = (1.0, 3.0, 10.0, 30.0)

# ABSTAIN classification, pinned by tests. A reason or code that is not listed here is counted
# as SINIFLANAMADI; it is never pushed into a category silently.
REASON_CATEGORY = {
    "SOURCE_NETWORK_ERROR": "KAYNAK",
    "unverified_game_status": "KAYNAK",                  # postponed / not pre-game in the source
    "INSUFFICIENT_VERIFIED_HISTORY": "MODEL_KAPISI",
    "PARTICIPANT_ADAPTER_NOT_CONFIGURED": "MODEL_KAPISI",
    "nba_regular_season_identity_required": "MODEL_KAPISI",  # model scope: regular season only
    "NON_REGULAR_SEASON_FIXTURE": "MODEL_KAPISI",            # Faz 2.7a: playoff/preseason target
    "CONFLICTING_FIXTURE_PHASE": "KAYNAK",                   # Faz 2.7a: same pair, same day, two phases
}
STAGE_CATEGORY = {
    "TIME": "ZAMAN",
    "PROVIDER": "KAYNAK", "SEASON_PARTICIPANTS": "KAYNAK", "TEAM_IDENTITY": "KAYNAK",
    "FIXTURE": "KAYNAK", "HISTORY": "KAYNAK",
    "LEAGUE": "MODEL_KAPISI", "MODEL_INPUTS": "MODEL_KAPISI",
}
# ABSTAIN replies without a preflight record end with one of these codes.
CODE_CATEGORY = {
    "LEAGUE_MODEL_NOT_CONFIGURED": "MODEL_KAPISI",
    "SERVICE_NOT_CONFIGURED": "MODEL_KAPISI",
    "TIPOFF_BEFORE_CACHED_RESPONSE": "ZAMAN",
    "ARCHIVE_UNAVAILABLE": "ARSIV",
    "ARCHIVE_LOCKED_OR_UNAVAILABLE": "ARSIV",
    "SOURCE_OR_ARCHIVE_ERROR": "SINIFLANAMADI",
}
# Checked before the preflight record: after tip-off the stored snapshot failed its identity,
# SHA-256 or commit-receipt check. That is an archive integrity problem, not a timing one.
# (ARCHIVED_SNAPSHOT_NOT_FOUND stays with the TIME preflight: no forecast was made before tip-off.)
ARCHIVE_OVERRIDE_CODES = ("ARCHIVED_SNAPSHOT_UNVERIFIED",)


def abstain_category(report):
    text = str((report or {}).get("html") or "") if isinstance(report, dict) else ""
    if any(code in text for code in ARCHIVE_OVERRIDE_CODES):
        return "ARSIV"
    preflight = report.get("preflight") if isinstance(report, dict) else None
    if isinstance(preflight, dict):
        reason, stage = preflight.get("reason"), preflight.get("stage")
        if reason in REASON_CATEGORY:
            return REASON_CATEGORY[reason]
        if stage in STAGE_CATEGORY:
            return STAGE_CATEGORY[stage]
        return "SINIFLANAMADI"
    matches = {category for code, category in CODE_CATEGORY.items() if code in text}
    return matches.pop() if len(matches) == 1 else "SINIFLANAMADI"


def classify(report):
    """(outcome, abstain category or None) for a report the analysis service returned."""
    status = report.get("status") if isinstance(report, dict) else None
    if status == "ANALYSIS_OK":
        return ("NEW_FORECAST" if report.get("new_record") is True else "ARCHIVE_SHOWN"), None
    if status == "ABSTAIN":
        if report.get("archived_snapshot") is True and isinstance(report.get("snapshot"), dict):
            return "ARCHIVE_SHOWN", None
        return "ABSTAIN", abstain_category(report)
    return "HANDLER_ERROR", None


def league_key(value):
    if not isinstance(value, str) or not value:
        return OTHER_LEAGUE
    try:
        from core.league_identity import resolve_league
        code = resolve_league(value).code
    except Exception:
        return OTHER_LEAGUE
    return code if code in LEAGUES else OTHER_LEAGUE


def _bucket(seconds):
    for label, bound in zip(LATENCY_LABELS, LATENCY_BOUNDS):
        if seconds < bound:
            return label
    return LATENCY_LABELS[-1]


def _empty():
    latency = lambda: dict(buckets={label: 0 for label in LATENCY_LABELS}, max_seconds=None)
    return dict(requests=0, outcomes={name: 0 for name in OUTCOMES},
                abstain_by_category={name: 0 for name in ABSTAIN_CATEGORIES},
                delivery_failures=0, latency_seconds=dict(service=latency(), total=latency()))


class RuntimeCounters:
    def __init__(self, *, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self.started_at_utc = int(clock())
        self.boot_id = uuid.uuid4().hex[:12]
        self.pid = os.getpid()
        self._leagues = {}

    def record(self, league, outcome, *, category=None, service_seconds=None, total_seconds=None,
               delivery_failed=False):
        if outcome not in OUTCOMES:
            outcome = "HANDLER_ERROR"
        if outcome == "ABSTAIN" and category not in ABSTAIN_CATEGORIES:
            category = "SINIFLANAMADI"
        with self._lock:
            row = self._leagues.setdefault(league_key(league), _empty())
            row["requests"] += 1
            row["outcomes"][outcome] += 1
            if outcome == "ABSTAIN":
                row["abstain_by_category"][category] += 1
            if delivery_failed:
                row["delivery_failures"] += 1
            for kind, seconds in (("service", service_seconds), ("total", total_seconds)):
                if isinstance(seconds, (int, float)) and seconds >= 0:
                    slot = row["latency_seconds"][kind]
                    slot["buckets"][_bucket(seconds)] += 1
                    slot["max_seconds"] = round(max(slot["max_seconds"] or 0.0, float(seconds)), 3)

    def record_request(self, track, *, total_seconds):
        """Record one /analyze request from what the handler noted in ``track``."""
        report = track.get("report")
        outcome, category = track.get("outcome"), track.get("category")
        if outcome is None:
            outcome, category = classify(report) if report is not None else ("HANDLER_ERROR", None)
        self.record(track.get("league"), outcome, category=category,
                    service_seconds=track.get("service_seconds"), total_seconds=total_seconds,
                    delivery_failed=track.get("delivery_failed") is True)

    def summary(self):
        with self._lock:
            leagues = {name: _copy(row) for name, row in self._leagues.items()}
        total = _empty()
        for row in leagues.values():
            total["requests"] += row["requests"]
            total["delivery_failures"] += row["delivery_failures"]
            for key in ("outcomes", "abstain_by_category"):
                for name, count in row[key].items():
                    total[key][name] += count
            for kind in ("service", "total"):
                slot, source = total["latency_seconds"][kind], row["latency_seconds"][kind]
                for label, count in source["buckets"].items():
                    slot["buckets"][label] += count
                if source["max_seconds"] is not None:
                    slot["max_seconds"] = max(slot["max_seconds"] or 0.0, source["max_seconds"])
        hours = round(max(0, int(self._clock()) - self.started_at_utc) / 3600, 1)
        return dict(scope=SCOPE,
                    label=f"süreç içi sayaç · yeniden başlatmadan beri {hours:.1f} saat · kalıcı değildir",
                    process=dict(boot_id=self.boot_id, pid=self.pid, started_at_utc=self.started_at_utc),
                    uptime_hours=hours, total=total,
                    by_league={name: _compact(leagues[name]) for name in (*LEAGUES, OTHER_LEAGUE) if name in leagues})


def _compact(row):
    """Per league: counts only, zero entries left out; the latency distribution is in the total."""
    return dict(requests=row["requests"],
                outcomes={name: count for name, count in row["outcomes"].items() if count},
                abstain_by_category={name: count for name, count in row["abstain_by_category"].items() if count},
                delivery_failures=row["delivery_failures"])


def _copy(row):
    return dict(requests=row["requests"], outcomes=dict(row["outcomes"]),
                abstain_by_category=dict(row["abstain_by_category"]), delivery_failures=row["delivery_failures"],
                latency_seconds={kind: dict(buckets=dict(slot["buckets"]), max_seconds=slot["max_seconds"])
                                 for kind, slot in row["latency_seconds"].items()})


def install(state):
    """One counter set per process (created with the application)."""
    counters = state.get("runtime_counters")
    if not isinstance(counters, RuntimeCounters):
        counters = state["runtime_counters"] = RuntimeCounters()
    return counters
