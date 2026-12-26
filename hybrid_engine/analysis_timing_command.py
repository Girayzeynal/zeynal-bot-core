"""/sure_olcumu NBA|EUROLEAGUE|EUROCUP — how long archived analyses took, from their sealed clocks.

Every committed snapshot stores the receipts of the source documents it used (input_clocks:
provider, source_url, observed_at_utc) and the moment it was written (created_at_utc). Before
the write, verified_analysis and LiveAnalysisLedger.commit refuse a snapshot whose oldest
receipt is more than 300 seconds old. This command measures, per league and from those
stored clocks only:

  · first source response → write   (created_at_utc − earliest observed_at_utc; the 300 s limit)
  · last source response → write    (roster, market, computation and the write itself)
  · ESPN history requests (team schedule + game summary): count, span, longest single gap
  · when each request stage ended, counted from the first response
  · the same first-response → write figure per release
  · which stage the oldest receipt came from, and how much older it is than the first receipt of
    any other stage (a large lead points to a cached receipt; it is an indicator, not proof)

Participant receipts (providers/season_participants source_pins) carry exactly url,
document_sha256, observed_at_utc and ingested_at_utc and no provider field; only receipts of that
exact shape are labelled PARTICIPANTS. Any other receipt without a recognised provider is OTHER.

Groups. The report status of every record comes from the archive inventory's own classifier
(hybrid_engine.archive_inventory.inventory — the same checks /accuracy applies). Main figures use
only records the report includes (settled or pending). Records the report leaves out — e.g. the
Europe records excluded under the data-rights decision — are a separate, labelled comparison
group and never enter the main figures. A record the inventory did not classify (it could not
run, or the record arrived between the two reads) is its own group; nothing is guessed.

Limits, stated in the reply: only analyses that were written are in the archive (the ones that
ran past the limit left no record, so figures look better than reality); clocks are whole
seconds; the command start, the first request's own duration and computation time are not
recorded; a cached response keeps its original clock.

Read only: SQLite opened with mode=ro and PRAGMA query_only, each snapshot hash checked with
LiveAnalysisLedger._decode and matched to its commit receipt, only clock fields are read,
nothing is written, no network request is made. No MODEL_DIGEST or protocol-pinned file is
changed.
"""
import asyncio
from collections import defaultdict
from contextlib import closing
import logging
import math
import re
import sqlite3
import threading
import time

LOG = logging.getLogger(__name__)
COMMAND = "sure_olcumu"
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")
FRESHNESS_LIMIT_SECONDS = 300
TIMEOUT_SECONDS = 25
SCAN_SECONDS = 15
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_RECORDS = 2000
MAX_RELEASES_SHOWN = 8
HISTORY_STAGES = ("TEAM_SCHEDULE", "GAME_SUMMARY")
STAGE_ORDER = ("PARTICIPANTS", "FIXTURE_LOOKUP", "TEAM_SCHEDULE", "GAME_SUMMARY", "ESPN_OTHER")
PARTICIPANT_PIN_KEYS = frozenset({"url", "document_sha256", "observed_at_utc", "ingested_at_utc"})
LEAD_THRESHOLDS = (60, 120)
USAGE = f"Kullanım: /{COMMAND} NBA|EUROLEAGUE|EUROCUP"
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error)
UNVERIFIABLE = "DOĞRULANAMADI"
REPORT, EXCLUDED, UNCLASSIFIED = "REPORT", "EXCLUDED", "UNCLASSIFIED"
GROUP_OF_STATUS = {"SETTLED": REPORT, "PENDING": REPORT, "EXCLUDED": EXCLUDED}
_RUNNING = threading.Lock()


class Unmeasurable(ValueError):
    """A record (or a run) whose clocks cannot be measured honestly; the code says why."""


def _open_read_only(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    return db


def _stage(pin):
    from analysis_failure_diagnostics import _stage as espn_stage
    provider = pin.get("provider")
    if provider is None and set(pin) == PARTICIPANT_PIN_KEYS:
        return "PARTICIPANTS"
    if provider == "ESPN":
        return espn_stage(pin.get("source_url"))
    if type(provider) is str and re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", provider):
        return provider
    return "OTHER"


def _clock(value, code):
    if type(value) is not int or value <= 0:
        raise Unmeasurable(code)
    return value


def measure(payload):
    """Clock figures of one decoded snapshot (seconds); raises Unmeasurable, never guesses."""
    created = _clock(payload.get("created_at_utc"), "CREATED_AT_INVALID")
    pins = payload.get("input_clocks")
    if not isinstance(pins, list) or not pins or not all(isinstance(p, dict) for p in pins):
        raise Unmeasurable("INPUT_CLOCKS_MISSING")
    observed = [_clock(p.get("observed_at_utc"), "OBSERVED_AT_INVALID") for p in pins]
    first, last = min(observed), max(observed)
    if last > created:
        raise Unmeasurable("SOURCE_AFTER_WRITE")
    stages = defaultdict(list)
    for pin, clock in zip(pins, observed):
        stages[_stage(pin)].append(clock)
    history = sorted(c for s in HISTORY_STAGES for c in stages.get(s, ()))
    oldest = sorted(s for s, c in stages.items() if min(c) == first)
    others = [min(c) for s, c in stages.items() if s not in oldest]
    release = payload.get("release_sha")
    return dict(
        span=created - first, tail=created - last, created=created,
        release=release[:7] if isinstance(release, str) and re.fullmatch(r"[0-9a-f]{7,40}", release) else "BİLİNMİYOR",
        history_count=len(history),
        history_span=(history[-1] - history[0]) if history else None,
        history_gap=max((b - a for a, b in zip(history, history[1:])), default=0) if history else None,
        stage_end={s: max(c) - first for s, c in stages.items()},
        oldest="+".join(oldest), lead=(min(others) - first) if others else None)


def _read(path, league):
    """Decoded, receipt-confirmed snapshots of one league plus counted refusals."""
    from live_analysis_ledger import LiveAnalysisLedger
    payloads, refused = [], defaultdict(int)
    with closing(_open_read_only(path)) as db:
        db.execute("BEGIN")
        deadline = time.monotonic() + SCAN_SECONDS
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"live_analysis_snapshots", "live_analysis_commit_receipts"} <= tables:
            raise Unmeasurable("NO_VERIFIED_LIVE_SCHEMA")
        rows = db.execute(
            "SELECT s.fixture_id, s.model_digest,"
            " CASE WHEN length(CAST(s.payload AS BLOB))<=? THEN s.payload END, s.sha256, r.snapshot_sha256"
            " FROM live_analysis_snapshots s JOIN live_analysis_commit_receipts r USING(league,fixture_id,model_digest)"
            " WHERE s.league=? ORDER BY s.fixture_id, s.model_digest LIMIT ?",
            (MAX_SNAPSHOT_BYTES, league, MAX_RECORDS + 1)).fetchall()
        db.rollback()
    if len(rows) > MAX_RECORDS:
        raise Unmeasurable("SCAN_LIMIT")
    for fixture, model, raw, pin, receipt in rows:
        if raw is None:
            refused["SNAPSHOT_SIZE_LIMIT"] += 1
            continue
        if receipt != pin:
            refused["COMMIT_RECEIPT_CONFLICT"] += 1
            continue
        try:
            payloads.append(((fixture, model), LiveAnalysisLedger._decode(raw, pin, expected=(league, fixture, model))))
        except (ValueError, KeyError, TypeError) as exc:
            refused["SNAPSHOT_HASH_OR_RECORD_INVALID:" + type(exc).__name__] += 1
    return payloads, refused


def _nearest_rank(values, share):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def _median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def classify(reader, league):
    """{(fixture, model): group} from the archive inventory, or (None, code) when it cannot say."""
    from hybrid_engine.archive_inventory import inventory
    try:
        result = inventory(reader, league)
    except ERRORS as exc:
        return None, "INVENTORY_FAILED:" + type(exc).__name__
    if not isinstance(result, dict) or result.get("status") != "READ_ONLY_ARCHIVE_INVENTORY":
        return None, "INVENTORY_" + str((result or {}).get("status") if isinstance(result, dict) else "INVALID")
    return {(r["fixture"], r["model"]): GROUP_OF_STATUS.get(r["status"], UNCLASSIFIED)
            for r in result["records"]}, None


def _figures(measured):
    spans = [m["span"] for m in measured]
    report = dict(measured=len(measured))
    report.update(
        span=dict(median=_median(spans), p90=_nearest_rank(spans, .9), max=max(spans)),
        narrowest_margin=FRESHNESS_LIMIT_SECONDS - max(spans),
        over={limit: sum(s > limit for s in spans) for limit in (200, 250, FRESHNESS_LIMIT_SECONDS)},
        tail=dict(median=_median([m["tail"] for m in measured]), max=max(m["tail"] for m in measured)))
    history = [m for m in measured if m["history_count"]]
    if history:
        report["history"] = dict(
            records=len(history), count=_median([m["history_count"] for m in history]),
            span=_median([m["history_span"] for m in history]), span_max=max(m["history_span"] for m in history),
            gap_max=max(m["history_gap"] for m in history))
    stages = defaultdict(list)
    for m in measured:
        for stage, end in m["stage_end"].items():
            stages[stage].append(end)
    oldest = defaultdict(int)
    for m in measured:
        oldest[m["oldest"]] += 1
    report["oldest"] = sorted(oldest.items(), key=lambda kv: (-kv[1], kv[0]))
    leads = [m["lead"] for m in measured if m["lead"] is not None]
    report["lead"] = dict(records=len(leads), median=_median(leads), p90=_nearest_rank(leads, .9), max=max(leads),
                          over={t: sum(v > t for v in leads) for t in LEAD_THRESHOLDS}) if leads else None
    order = {s: i for i, s in enumerate(STAGE_ORDER)}
    report["stages"] = [(s, _median(v), max(v), len(v)) for s, v in
                        sorted(stages.items(), key=lambda kv: (order.get(kv[0], len(order)), kv[0]))]
    releases = defaultdict(list)
    for m in measured:
        releases[m["release"]].append(m)
    report["releases"] = [(name, len(rows), _median([r["span"] for r in rows]), max(r["span"] for r in rows))
                          for name, rows in sorted(releases.items(), key=lambda kv: -max(r["created"] for r in kv[1]))]
    return report


def summarise(league, keyed_payloads, refused, groups, classification_error=None):
    """Main figures from report records only; excluded and unclassified records kept apart."""
    measured, refused = defaultdict(list), dict(refused)
    for key, payload in keyed_payloads:
        try:
            figures = measure(payload)
        except Unmeasurable as exc:
            refused[str(exc)] = refused.get(str(exc), 0) + 1
            continue
        group = UNCLASSIFIED if groups is None else groups.get(key, UNCLASSIFIED)
        measured[group].append(figures)
    report = dict(league=league, refused=refused, classification_error=classification_error,
                  measured=sum(len(v) for v in measured.values()))
    for group in (REPORT, EXCLUDED, UNCLASSIFIED):
        report[group] = _figures(measured[group]) if measured[group] else dict(measured=0)
    return report


def run(reader, league):
    """Report dict; never writes. A worker-thread entry point (releases the run lock)."""
    try:
        keyed, refused = _read(reader.path, league)
        groups, error = classify(reader, league)
        return summarise(league, keyed, refused, groups, error)
    finally:
        _RUNNING.release()


def _seconds(value):
    return f"{value:g} sn"


def _main_lines(figures):
    span, over = figures["span"], figures["over"]
    lines = [
        f"İlk kaynak yanıtı → kayıt: medyan {_seconds(span['median'])} · %90 {_seconds(span['p90'])} · "
        f"en yüksek {_seconds(span['max'])}",
        f"{FRESHNESS_LIMIT_SECONDS} sn tazelik sınırına en dar pay: {_seconds(figures['narrowest_margin'])} · "
        f"200 sn üstü: {over[200]} · 250 sn üstü: {over[250]} · {FRESHNESS_LIMIT_SECONDS} sn üstü: "
        f"{over[FRESHNESS_LIMIT_SECONDS]} kayıt",
        f"Son kaynak yanıtı → kayıt: medyan {_seconds(figures['tail']['median'])} · en yüksek "
        f"{_seconds(figures['tail']['max'])} (kadro, piyasa, hesaplama ve kayıt işlemi dahil)"]
    history = figures.get("history")
    if history:
        lines.append(
            f"ESPN geçmiş verisi (takım takvimi + maç özeti): {history['records']} kayıtta · kayıt başına medyan "
            f"{history['count']:g} yanıt · süre medyan {_seconds(history['span'])} · en yüksek "
            f"{_seconds(history['span_max'])} · en uzun tek aralık {_seconds(history['gap_max'])}")
    else:
        lines.append("ESPN geçmiş verisi (takım takvimi + maç özeti): bu ligin kayıtlarında yok")
    lines.append("Aşama sonu, ilk yanıttan itibaren (medyan / en yüksek · kayıt):")
    lines += [f"  {stage}: {_seconds(med)} / {_seconds(top)} · {n}" for stage, med, top, n in figures["stages"]]
    lines += _oldest_lines(figures)
    releases = figures["releases"]
    lines.append("Sürüme göre ilk yanıt → kayıt (medyan / en yüksek):")
    lines += [f"  {name} · {n} kayıt · {_seconds(med)} / {_seconds(top)}"
              for name, n, med, top in releases[:MAX_RELEASES_SHOWN]]
    if len(releases) > MAX_RELEASES_SHOWN:
        lines.append(f"  +{len(releases) - MAX_RELEASES_SHOWN} sürüm daha")
    return lines


def _oldest_lines(figures):
    """Where the oldest receipt came from and how far ahead of the next stage it is."""
    oldest, lead = figures.get("oldest"), figures.get("lead")
    if oldest is None:
        return []
    lines = ["En eski yanıtın aşaması (kayıt sayısı): " + " · ".join(f"{stage} {n}" for stage, n in oldest)]
    if lead is None:
        lines.append("En eski aşama ile sonraki ilk farklı aşama arası: hesaplanamadı (kayıtlarda tek aşama var)")
    else:
        lines.append(
            f"En eski aşama ile sonraki ilk farklı aşama arası: {lead['records']} kayıtta · medyan "
            f"{_seconds(lead['median'])} · %90 {_seconds(lead['p90'])} · en yüksek {_seconds(lead['max'])} · "
            + " · ".join(f"{t} sn üstü {lead['over'][t]}" for t in LEAD_THRESHOLDS) + " kayıt")
    lines.append("  Büyük bir fark, en eski yanıtın önceki bir analizden önbellekte kaldığına işaret eder; kesin "
                 "kanıt değildir. PARTICIPANTS = lig takım listesi yanıtları.")
    return lines


def _side_line(label, figures):
    if not figures["measured"]:
        return f"{label}: 0 kayıt"
    span = figures["span"]
    return (f"{label}: {figures['measured']} kayıt · ilk kaynak yanıtı → kayıt medyan {_seconds(span['median'])} · "
            f"%90 {_seconds(span['p90'])} · en yüksek {_seconds(span['max'])}")


def render(report):
    league = report["league"]
    refused = report.get("refused") or {}
    main = report[REPORT]
    lines = [f"ZEYNAL | ANALİZ SÜRE ÖLÇÜMÜ | {league} | salt okunur",
             f"Ölçülen kayıt: {report['measured']} (rapora dahil {main['measured']} · rapor dışı "
             f"{report[EXCLUDED]['measured']} · sınıflandırılamayan {report[UNCLASSIFIED]['measured']}) · "
             f"ölçülemeyen: {sum(refused.values())}"
             + ("" if not refused else " (" + ", ".join(f"{k} {v}" for k, v in sorted(refused.items())) + ")")]
    if report.get("classification_error"):
        lines.append(f"Rapor durumu belirlenemedi: {report['classification_error']} — kayıtlar ana ölçüme "
                     "alınmadı, sınıflandırılamayan grubunda.")
    lines.append("ANA ÖLÇÜM · rapora dahil kayıtlar (sonuçlanmış veya bekleyen):")
    lines += _main_lines(main) if main["measured"] else ["  ölçülecek kayıt yok"]
    lines += [_side_line("AYRI GRUP · rapor dışı kayıtlar (ana ölçüme karışmaz)", report[EXCLUDED]),
              _side_line("AYRI GRUP · sınıflandırılamayan kayıtlar (ana ölçüme karışmaz)", report[UNCLASSIFIED])]
    lines += [
        "Sınırlar:",
        "· Yalnızca kaydedilmiş analizler ölçülür. Süre sınırını aşıp düşen analizler arşivde yok; "
        "süreler olduğundan iyi görünür ve hata dağılımını göstermez.",
        "· Zamanlar tam saniye. Komutun geldiği an, ilk isteğin kendi süresi ve hesaplama süreleri kayıtta yok.",
        "· Önbellekten gelen yanıt eski zamanını taşır; o adım olduğundan kısa görünebilir.",
        "· Yalnızca zaman alanları okunur; tahmin, skor ve kaynak belgesi gösterilmez.",
        "Salt okunur: hiçbir kayıt yazılmadı, ağ isteği yapılmadı."]
    return "\n".join(lines)


async def telegram_command(update, context):
    from hybrid_engine.manual_result_settlement import USERS_ENV, authorised_user_ids
    message = update.effective_message
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    allowed = authorised_user_ids()
    if not allowed:
        await message.reply_text(f"/{COMMAND} kapalı: yetkili kullanıcı yapılandırılmadı ({USERS_ENV}).")
        return
    if user_id not in allowed:
        await message.reply_text(f"/{COMMAND} için yetkiniz yok.")
        return
    args = list(getattr(context, "args", None) or [])
    if len(args) != 1 or args[0].upper() not in LEAGUES:
        await message.reply_text(USAGE)
        return
    league = args[0].upper()
    reader = context.application.bot_data.get("accuracy_reports")
    if getattr(reader, "path", None) is None:
        await message.reply_text(f"/{COMMAND}: PRODUCTION_LEDGER_NOT_CONFIGURED; hiçbir şey yazılmadı.")
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text(f"/{COMMAND} zaten çalışıyor; ikinci çalıştırma başlatılmadı.")
        return
    try:
        future = asyncio.get_running_loop().run_in_executor(None, run, reader, league)
    except BaseException:
        _RUNNING.release()
        raise
    try:
        text = render(await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS))
    except asyncio.TimeoutError:
        LOG.warning("analysis_timing_timeout")
        text = (f"/{COMMAND} {TIMEOUT_SECONDS} saniyede bitmedi: REPORT_TIMEOUT. Sonuç bilinmiyor; "
                "hiçbir şey yazılmadı. Bitene kadar yeni çalıştırma başlatılmaz.")
    except Unmeasurable as exc:
        text = f"/{COMMAND}: {UNVERIFIABLE} · {exc}. Hiçbir şey yazılmadı."
    except ERRORS as exc:
        LOG.warning("analysis_timing_failed", exc_info=True)
        text = f"/{COMMAND} çalıştırılamadı: {type(exc).__name__}. Hiçbir şey yazılmadı."
    await message.reply_text(text, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
