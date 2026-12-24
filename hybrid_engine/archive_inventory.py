"""/arsiv_envanteri NBA|EUROLEAGUE|EUROCUP — read-only inventory of the live forecast archive.

Explains, per record, why a forecast is or is not in the verified performance report:
the same per-row checks as the runtime reader (RuntimeLedgerReports._forecast_item),
applied one record at a time instead of failing the whole report on the first error.

Read only: SQLite is opened with mode=ro and PRAGMA query_only, the read transaction
is closed before any validation, and nothing is written, repaired, deleted or fetched
from the network. Leagues are inventoried separately. Results are stored per match
(league, fixture_id, scope), not per model version, so the inventory reports which
versions forecast each settled match rather than a result-to-version link.
"""
import asyncio
import hashlib
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import logging
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

from core.league_identity import resolve_league
from hybrid_engine import report_exclusions
from hybrid_engine.ledger_result_probe import classify_result
from hybrid_engine.runtime_reports import MAX_READ_BYTES, RuntimeLedgerReports, failure
from hybrid_engine.sqlite_read_guard import BUSY_SECONDS, bounded_rows, retry_read
from ledger_reports import MAX_ROWS
from live_analysis_ledger import LiveAnalysisLedger

LOG = logging.getLogger(__name__)
COMMAND = "arsiv_envanteri"
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")
EXAMPLES = 3
TIMEOUT_SECONDS = 25
VERIFY_TIMEOUT_SECONDS = 45
VERIFY_CLASSES = ("ONARIMA_UYGUN", "ÇELİŞKİLİ", "KANIT_YETERSİZ")
IST = ZoneInfo("Europe/Istanbul")
ROW_ERRORS = (ValueError, KeyError, TypeError, AttributeError, IndexError, sqlite3.Error)
NATIVE_RESULT_CODES = ("REPORT_NATIVE_FINAL_REQUIRED", "REPORT_NATIVE_SCORE_CONFLICT")
# The only reason the full-identity listing (step 1 of an explicit exclusion list) shows.
EMPTY_PAYLOAD_CODE = "REPORT_NATIVE_FINAL_REQUIRED/NO_FIXTURE_MATCH:EMPTY_PAYLOAD"
IDENTITY_FIELDS = ("season", "fixture_start_utc", "home_provider_id", "away_provider_id", "provider_fixture_ids")
# Held by the worker thread itself and released only when its read finishes. A
# timeout stops waiting but cannot stop the thread, so a new run is refused until
# the previous read has really ended (no overlapping reads after a timeout).
_RUNNING = threading.Lock()

SETTLED, PENDING, EXCLUDED, UNCONFIRMED = "SETTLED", "PENDING", "EXCLUDED", "UNCONFIRMED"


def _reason(exc):
    code = failure(exc)
    return code + "/" + type(exc).__name__ if code == "REPORT_VALIDATION_FAILED" else code


def _read_once(path, league, limit):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {row[0] for row in bounded_rows(db, "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"live_analysis_snapshots", "live_analysis_commit_receipts", "verified_analysis_results"} <= tables:
            return None
        sql = """SELECT s.league,s.fixture_id,s.model_digest,
            CASE WHEN length(CAST(s.payload AS BLOB))<=? THEN s.payload END,
            s.sha256,r.snapshot_sha256,r.completed_utc,
            CASE WHEN length(CAST(o.payload AS BLOB))<=? THEN o.payload END,
            o.sha256,length(CAST(s.payload AS BLOB)),length(CAST(o.payload AS BLOB)),s.created_utc
            FROM live_analysis_snapshots s
            LEFT JOIN live_analysis_commit_receipts r USING(league,fixture_id,model_digest)
            LEFT JOIN verified_analysis_results o
              ON o.league=s.league AND o.fixture_id=s.fixture_id AND o.scope='REGULATION_ONLY'
            WHERE s.league=? ORDER BY s.fixture_id,s.model_digest LIMIT ?"""
        rows, size = [], 0
        for row in bounded_rows(db, sql, (limit, limit, league, MAX_ROWS + 1)):
            if len(rows) >= MAX_ROWS:
                raise ValueError("REPORT_SCAN_LIMIT")
            size += (row[9] if row[3] is not None else 0) + (row[10] if row[7] is not None else 0)
            if size > MAX_READ_BYTES:
                raise ValueError("REPORT_READ_BYTES_LIMIT")
            rows.append(row)
        results = []
        for row in bounded_rows(db, "SELECT fixture_id,scope FROM verified_analysis_results WHERE league=? "
                                    "ORDER BY fixture_id,scope LIMIT ?", (league, MAX_ROWS + 1)):
            if len(results) >= MAX_ROWS:
                raise ValueError("REPORT_SCAN_LIMIT")
            results.append(row)
        return rows, results


def _identity(p):
    return dict(season=p.get("season"), fixture_start_utc=p.get("fixture_start_utc"),
                home_provider_id=(p.get("home") or {}).get("provider_id"),
                away_provider_id=(p.get("away") or {}).get("provider_id"),
                provider_fixture_ids=tuple(sorted(str(v) for v in p.get("provider_fixture_ids") or ())))


def _names(p):
    def name(side):
        team = p.get(side) if isinstance(p, dict) else None
        value = team.get("official_name") if isinstance(team, dict) else None
        return value if isinstance(value, str) and value else None
    home, away = name("home"), name("away")
    return f"{home} – {away}" if home and away else None


def _classify(service, row, limit, now):
    league, fixture, model, raw, pin, receipt, completed, outcome, outcome_pin, size, outcome_size, created = row
    rec = dict(fixture=fixture, model=model, created=created, status=None, stage=None, reason=None,
               names=None, start=None, identity=None, league=league,
               snapshot_sha256=pin, result_sha256=outcome_pin)
    decoded = None
    if raw is not None:
        try:
            decoded = LiveAnalysisLedger._decode(raw, pin, expected=(league, fixture, model))
        except ROW_ERRORS:
            decoded = None
    if isinstance(decoded, dict):
        rec.update(names=_names(decoded), start=decoded.get("fixture_start_utc"))
        try:
            rec["identity"] = _identity(decoded)
        except ROW_ERRORS:
            rec["identity"] = None
    if size > limit:
        rec.update(status=EXCLUDED, stage="tahmin", reason="REPORT_PAYLOAD_LIMIT")
        return rec
    if receipt is None:
        rec.update(status=UNCONFIRMED, reason="NO_COMMIT_RECEIPT")
        return rec
    reader_row = (league, fixture, model, raw, pin, receipt, completed, outcome, outcome_pin, size, outcome_size)
    forecast_only = reader_row[:7] + (None, None) + reader_row[9:]
    try:
        _item, p = service._forecast_item(forecast_only)
    except ROW_ERRORS as exc:
        rec.update(status=EXCLUDED, stage="tahmin", reason=_reason(exc))
        return rec
    if outcome_size is None:
        rec.update(status=PENDING, stage="saati geçmiş" if p["fixture_start_utc"] <= now else "saati gelmemiş")
        return rec
    if outcome_size > limit:
        rec.update(status=EXCLUDED, stage="sonuç", reason="REPORT_PAYLOAD_LIMIT")
        return rec
    try:
        service._forecast_item(reader_row)
    except ROW_ERRORS as exc:
        reason = _reason(exc)
        if reason in NATIVE_RESULT_CODES:
            try:
                _category, detail_reason, detail = classify_result(service, outcome, outcome_pin, p)
                label = (detail.get("identity") or {}).get("label")
                reason = detail_reason + (f":{label}" if label else "")
            except Exception:                     # the probe only adds detail; keep the reader's code
                pass
        rec.update(status=EXCLUDED, stage="sonuç", reason=reason)
        return rec
    rec["status"] = SETTLED
    return rec


def inventory(service, league, *, now=None):
    """Classify every archived forecast of one league; read only, never raises per record."""
    if not isinstance(service, RuntimeLedgerReports):
        raise ValueError("INVENTORY_READER_UNSUPPORTED")
    code = resolve_league(league).code
    if code not in LEAGUES:
        raise ValueError("INVENTORY_LEAGUE_UNSUPPORTED")
    now = int(time.time()) if now is None else now
    path = service.path
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")
    if not path.is_file():
        return dict(status="ARCHIVE_UNAVAILABLE", league=code)
    limit = service.max_record_bytes
    read = retry_read(lambda: _read_once(path, code, limit))
    if read is None:
        return dict(status="NO_VERIFIED_LIVE_SCHEMA", league=code)
    rows, results = read
    # The read transaction is closed; validation below holds no SQLite lock.
    records = [_classify(service, row, limit, now) for row in rows]

    by_fixture = defaultdict(list)
    for rec in records:
        by_fixture[rec["fixture"]].append(rec)
    mismatches = []
    for fixture, recs in sorted(by_fixture.items()):
        identities = [r["identity"] for r in recs if r["identity"] is not None]
        fields = [f for f in IDENTITY_FIELDS if len({repr(i[f]) for i in identities}) > 1]
        if fields:
            mismatches.append(dict(fixture=fixture, fields=fields, versions=len(recs),
                                   names=next((r["names"] for r in recs if r["names"]), None)))
    provider_fixtures = defaultdict(set)
    for rec in records:
        for pid in (rec["identity"] or {}).get("provider_fixture_ids", ()):
            provider_fixtures[pid].add(rec["fixture"])
    shared = sorted(pid for pid, fixtures in provider_fixtures.items() if len(fixtures) > 1)

    result_fixtures = {f for f, scope in results if scope == "REGULATION_ONLY"}
    other_scope_results = sum(1 for _f, scope in results if scope != "REGULATION_ONLY")
    committed = {r["fixture"] for r in records if r["status"] != UNCONFIRMED}
    settled_versions = Counter(r["fixture"] for r in records if r["status"] == SETTLED)
    hidden = sorted(f for f in result_fixtures if f in committed and settled_versions[f] == 0)
    # The verdict comes from the authoritative reader itself (same exclusions, same checks).
    try:
        official = service.read(code, summarize=False)
        status = official.get("status") if isinstance(official, dict) else None
        if status != "VERIFIED_LIVE_REPORT":            # e.g. ARCHIVE_UNAVAILABLE / NO_VERIFIED_LIVE_SCHEMA
            verdict = dict(ok=False, code=str(status) if status else "REPORT_STATUS_MISSING")
        else:
            verdict = dict(ok=True, completeness=official.get("report_completeness"),
                           excluded=official.get("excluded_count", 0))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, RuntimeError) as exc:
        verdict = dict(ok=False, code=_reason(exc))
    try:
        pinned = report_exclusions.entries()
    except ValueError:
        pinned = None
    for rec in records:
        rec["listed"] = pinned is not None and rec["status"] == EXCLUDED and (
            rec["league"], rec["fixture"], rec["model"], rec["snapshot_sha256"], rec["result_sha256"]) in pinned
    orphan = sorted(f for f in result_fixtures if f not in committed)
    return dict(status="READ_ONLY_ARCHIVE_INVENTORY", league=code, records=records,
                fixtures=len(by_fixture), versions_per_fixture=Counter(len(v) for v in by_fixture.values()),
                result_fixtures=len(result_fixtures), other_scope_results=other_scope_results,
                settled_versions_per_result=Counter(settled_versions[f] for f in result_fixtures if settled_versions[f]),
                results_not_in_report=hidden, results_without_committed_forecast=orphan,
                identity_mismatches=mismatches, provider_ids_shared=shared,
                identity_unavailable=sum(1 for r in records if r["identity"] is None),
                hidden_reasons={f: sorted({r["reason"] or r["status"] for r in by_fixture[f]}) for f in hidden},
                report_verdict=verdict, exclusion_list_valid=pinned is not None,
                query_read_only=True)


def _day(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d.%m.%Y") if type(ts) is int else "?"


def _example(rec):
    label = rec["names"] or f"maç kimliği {str(rec['fixture'])[:8]}"
    when = f" · {_day(rec['start'])}" if type(rec["start"]) is int else ""
    return f"{label}{when} · sürüm {str(rec['model'])[:8]}"


def render(report, running_digest=None):
    league = report.get("league")
    status = report.get("status")
    if status != "READ_ONLY_ARCHIVE_INVENTORY":
        return (f"{league} arşiv envanteri üretilemedi: {status}. "
                "Arşiv doğrulanmadığı için kayıt sayımı yapılmadı; hiçbir şey yazılmadı.")
    records = report["records"]
    counts = Counter(r["status"] for r in records)
    excluded = [r for r in records if r["status"] == EXCLUDED]
    lines = [f"ZEYNAL | ARŞİV ENVANTERİ | {league} | salt okunur",
             f"Tahmin kaydı: {len(records)} | maç: {report['fixtures']} | sürüm: {len({r['model'] for r in records})}",
             f"Raporda: sonuçlanmış {counts[SETTLED]}, sonuç bekleyen {counts[PENDING]} | "
             f"rapor dışı (geçersiz) {counts[EXCLUDED]} | kayıt makbuzu olmayan {counts[UNCONFIRMED]}"]
    pending_due = sum(1 for r in records if r["status"] == PENDING and r["stage"] == "saati geçmiş")
    if pending_due:
        lines.append(f"Maç saati geçmiş ve sonucu henüz yazılmamış tahmin: {pending_due}")
    verdict = report["report_verdict"]
    listed = sum(1 for r in excluded if r["listed"])
    if not verdict["ok"]:
        state = (f"ÜRETİLEMEZ — okuyucu hatası {verdict['code']} (rapor hiçbir kaydı sessizce atlamaz); "
                 f"rapor dışı {len(excluded)} kayıt, açık listede {listed}.")
    elif verdict["excluded"]:
        state = (f"üretilebilir — KISMİ ({verdict['completeness']}): {verdict['excluded']} kayıt açık hariç tutma "
                 "listesiyle dışarıda; tam arşiv performansı değildir.")
    else:
        state = "üretilebilir; rapora giren her kayıt doğrulamadan geçti."
    lines.append(f"Doğrulanmış performans raporu ({league}): {state}")
    if not report["exclusion_list_valid"]:
        lines.append("Açık hariç tutma listesi doğrulanamadı (REPORT_EXCLUSION_LIST_INVALID); hiçbir kayıt hariç tutulmaz.")
    if counts[UNCONFIRMED]:
        lines.append("Kayıt makbuzu olmayan tahminler maç saatinden önce kalıcı kayıt kanıtı alamadı; "
                     "tasarım gereği hiçbir rapora girmez.")

    lines.append("")
    lines.append("SÜRÜMLER (çalışan önce, sonra son tahmin tarihine göre)")
    versions = defaultdict(list)
    for r in records:
        versions[r["model"]].append(r)
    order = sorted(versions, key=lambda m: (m != running_digest,
                                            -max((r["created"] or 0) for r in versions[m]), m))
    for model in order:
        recs = versions[model]
        c = Counter(r["status"] for r in recs)
        stamps = [r["created"] for r in recs if type(r["created"]) is int]
        first, last = (_day(min(stamps)), _day(max(stamps))) if stamps else ("?", "?")
        span = first if first == last else f"{first} – {last}"
        tag = " (ÇALIŞAN)" if model == running_digest else ""
        lines.append(f"{model[:8]}{tag} · {span} · kayıt {len(recs)}: sonuçlanmış {c[SETTLED]}, "
                     f"bekleyen {c[PENDING]}, rapor dışı {c[EXCLUDED]}, makbuzsuz {c[UNCONFIRMED]}")

    if excluded:
        lines.append("")
        lines.append("RAPOR DIŞI KAYITLAR (neden kodu · aşama · sayı)")
        groups = defaultdict(list)
        for r in excluded:
            groups[(r["reason"], r["stage"])].append(r)
        for (reason, stage), recs in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            in_list = sum(1 for r in recs if r["listed"])
            lines.append(f"{reason} · {stage} · {len(recs)}" + (f" · açık listede {in_list}" if in_list else ""))
            lines.extend("  " + _example(r) for r in recs[:EXAMPLES])
            if len(recs) > EXAMPLES:
                lines.append(f"  … {len(recs) - EXAMPLES} kayıt daha")

    lines.append("")
    lines.append("MAÇ–SÜRÜM İLİŞKİSİ")
    lines.append("Bir maçın kaç sürümde tahmin edildiği: " + ", ".join(
        f"{k} sürüm: {v} maç" for k, v in sorted(report["versions_per_fixture"].items())))
    lines.append(f"Sonucu yazılmış maç: {report['result_fixtures']} "
                 "(sonuç maç başına bir kez yazılır; o maçı tahmin eden her sürüm aynı sonuçla karşılaştırılır)")
    if report["settled_versions_per_result"]:
        lines.append("Sonuçlu maçların raporda kaç sürümde göründüğü: " + ", ".join(
            f"{k} sürüm: {v} maç" for k, v in sorted(report["settled_versions_per_result"].items())))
    hidden = report["results_not_in_report"]
    lines.append(f"Sonucu olup hiçbir sürümün raporunda görünmeyen maç: {len(hidden)}")
    for fixture in hidden[:EXAMPLES]:
        lines.append(f"  maç kimliği {fixture[:8]} · nedenler: {', '.join(report['hidden_reasons'][fixture])}")
    orphan = report["results_without_committed_forecast"]
    lines.append(f"Sonucu olup kayıtlı (makbuzlu) tahmini olmayan maç: {len(orphan)}")
    if report["other_scope_results"]:
        lines.append(f"Normal süre dışı kapsamdaki sonuç satırı: {report['other_scope_results']} (rapora girmez)")

    lines.append("")
    lines.append("KİMLİK TUTARLILIĞI")
    mismatches = report["identity_mismatches"]
    lines.append(f"Aynı maç kimliğinin sürümler arasında farklı takım/saat/sağlayıcı kimliği taşıdığı maç: {len(mismatches)}")
    for m in mismatches[:EXAMPLES]:
        lines.append(f"  FIXTURE_IDENTITY_MISMATCH · {m['names'] or 'maç kimliği ' + m['fixture'][:8]} · "
                     f"farklı alanlar: {', '.join(m['fields'])}")
    if report["identity_unavailable"]:
        lines.append(f"Kimliği karşılaştırılamayan kayıt (kayıt çözümlenemedi): {report['identity_unavailable']} "
                     "— bu kayıtlar kimlik denetimine girmedi; nedenleri rapor dışı listesinde.")
    shared = report["provider_ids_shared"]
    lines.append(f"Birden fazla maç kimliğine bağlı sağlayıcı maç numarası: {len(shared)}")
    for pid in shared[:EXAMPLES]:
        lines.append(f"  PROVIDER_ID_SHARED_ACROSS_FIXTURES · {pid}")
    lines.append("Sonuç satırının kimliği, her kayıtta rapor okuyucusunun resmî final kontrolüyle "
                 "(takımlar, saat, sağlayıcı numarası, skor) ayrıca doğrulanır; uyuşmayan kayıt rapor dışında görünür.")

    lines.append("")
    lines.append("Salt okunur: veritabanı yalnızca okuma kipinde açıldı; hiçbir kayıt yazılmadı, onarılmadı veya "
                 "silinmedi, ağ isteği yapılmadı. Eski predictions/outcomes tabloları bu envanterin kapsamı dışında.")
    return "\n".join(lines)


def render_full_ids(report):
    """Full stored identities of records excluded with exactly EMPTY_PAYLOAD_CODE.

    Each line: league, fixture_id, model_digest, the forecast's stored sha256 and the
    result row's stored sha256 (both canonical-JSON SHA-256 written with the row and
    re-verified by the reader before this code can be reached), then the exact code.
    Lines are numbered NN/TOTAL; the summary SHA-256 covers the numbered lines joined
    by a newline, so a lost, repeated or reordered line is detectable.
    """
    league = report.get("league")
    if report.get("status") != "READ_ONLY_ARCHIVE_INVENTORY":
        return (f"{league} tam kimlik çıktısı üretilemedi: {report.get('status')}. "
                "Arşiv doğrulanmadığı için kayıt listelenmedi; hiçbir şey yazılmadı.")
    excluded = [r for r in report["records"] if r["status"] == EXCLUDED]
    chosen = sorted((r for r in excluded if r["reason"] == EMPTY_PAYLOAD_CODE),
                    key=lambda r: (r["fixture"], r["model"]))
    others = Counter(r["reason"] for r in excluded if r["reason"] != EMPTY_PAYLOAD_CODE)
    total = len(chosen)
    width = max(2, len(str(total)))
    rows = [f"{i:0{width}d}/{total:0{width}d} {r['league']} {r['fixture']} {r['model']} "
            f"{r['snapshot_sha256']} {r['result_sha256']} {r['reason']}"
            for i, r in enumerate(chosen, 1)]
    summary = hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()
    lines = [f"ZEYNAL | TAM KİMLİK ÇIKTISI | {league} | salt okunur",
             f"Yalnızca okuyucunun tam olarak {EMPTY_PAYLOAD_CODE} koduyla rapor dışı bıraktığı kayıtlar.",
             "Sütunlar: sıra lig fixture_id model_digest tahmin_sha256 sonuç_sha256 neden_kodu "
             "(hash'ler kayıtla birlikte saklanan, okuyucunun yeniden doğruladığı değerlerdir).",
             *rows,
             f"TOPLAM: {total} satır | ÖZET SHA-256: {summary}",
             "Özet, numaralı satırların aralarında tek satır sonu ile birleştirilmiş UTF-8 metninin SHA-256'sıdır."]
    if others:
        lines.append("Başka kodla rapor dışı kalan ve listelenmeyen kayıt: "
                     + ", ".join(f"{k}={v}" for k, v in sorted(others.items())))
    else:
        lines.append("Başka kodla rapor dışı kalan kayıt: 0")
    lines.append("Salt okunur: hiçbir kayıt yazılmadı, onarılmadı veya silinmedi; ağ isteği yapılmadı.")
    return "\n".join(lines)


def _official_catalog(code, year, fetcher):
    """Validated official season catalog payload; raises ParticipantSourceError/OSError/ValueError."""
    import live_analysis_ledger as lal
    from season_archive_inventory import archive_catalog
    from verified_analysis import _europe_catalog_url
    from verified_history import checked_fetch
    receipt = checked_fetch(fetcher, "EUROLEAGUE_LIVE", _europe_catalog_url(code, year))
    bundle = archive_catalog(receipt["document"], provider="EUROLEAGUE_LIVE", season_start_year=year,
                             competition_code=resolve_league(code).competition_code,
                             observed_at_utc=receipt["observed_at_utc"], ingested_at_utc=receipt["ingested_at_utc"])
    return lal.validate_catalog(bundle, trusted_sha256=bundle["sha256"])


def _verify_one(service, key, row, catalogs, fetcher):
    """(class, reason, names) for one listed exclusion; never writes.

    The forecast must pass the runtime reader's own acceptance chain
    (RuntimeLedgerReports._forecast_item: snapshot hash, commit receipt equal to the
    snapshot hash, archive-before-deadline, scope, generation time, scores, period
    shapes), and the reader must reject the stored result with exactly
    REPORT_NATIVE_FINAL_REQUIRED (the listed defect). Anything else -> KANIT_YETERSİZ.
    """
    from core.team_identity import digest
    from hybrid_engine.europe_result_writer import _replay_matches
    import json
    league, fixture, model, forecast_sha, result_sha = key
    if row is None:
        return "KANIT_YETERSİZ", "LISTED_RECORD_NOT_IN_ARCHIVE", None
    raw, outcome = row[3], row[7]
    if raw is None or outcome is None:
        return "KANIT_YETERSİZ", "RECORD_UNREADABLE", None
    if row[5] is None:
        return "KANIT_YETERSİZ", "NO_COMMIT_RECEIPT", None
    reader_row = tuple(row[:11])
    try:
        _item, p = service._forecast_item(reader_row[:7] + (None, None) + reader_row[9:])
    except ROW_ERRORS as exc:
        return "KANIT_YETERSİZ", "FORECAST_REJECTED:" + _reason(exc), None
    names = _names(p)
    try:
        service._forecast_item(reader_row)
    except ROW_ERRORS as exc:
        if _reason(exc) != report_exclusions.READER_CODE:
            return "KANIT_YETERSİZ", "RESULT_REJECTED:" + _reason(exc), names
    else:
        return "KANIT_YETERSİZ", "RESULT_ALREADY_ACCEPTED", names
    try:
        r = json.loads(outcome)
        ok = (digest(r) == result_sha and r.get("record_type") == "VERIFIED_FINAL_RESULT" and
              r.get("scope") == "REGULATION_ONLY" and (r.get("league"), r.get("fixture_id")) == (league, fixture))
    except ROW_ERRORS:
        ok = False
    if not ok:
        return "KANIT_YETERSİZ", "RESULT_UNVERIFIED", names
    if r.get("source_fixture") != []:
        return "KANIT_YETERSİZ", "RESULT_SOURCE_NOT_EMPTY", names
    try:
        year = int(p["season"].split("/")[0])
    except ROW_ERRORS:
        return "KANIT_YETERSİZ", "FORECAST_SEASON_UNREADABLE", names
    if year not in catalogs:
        from providers.season_participants import ParticipantSourceError
        try:
            catalogs[year] = _official_catalog(league, year, fetcher)
        except (ParticipantSourceError, OSError, ValueError, KeyError, TypeError) as exc:
            catalogs[year] = "SOURCE_" + _reason(exc)
    c = catalogs[year]
    if isinstance(c, str):
        return "KANIT_YETERSİZ", c, names
    g = next((v for v in c["fixtures"] if v["canonical_id"] == fixture), None)
    if g is None:
        return "KANIT_YETERSİZ", "FIXTURE_NOT_IN_OFFICIAL_CATALOG", names
    if not g["completed"] or g["periods"] is None:
        return "KANIT_YETERSİZ", "OFFICIAL_FINAL_NOT_AVAILABLE", names
    identity = [f for f, same in (
        ("provider_fixture_ids", bool(set(g["provider_fixture_ids"]) & set(p["provider_fixture_ids"]))),
        ("start_ts_utc", g["start_ts_utc"] == p["fixture_start_utc"]),
        ("home_team_id", g["home_team_id"] == p["home"]["provider_id"]),
        ("away_team_id", g["away_team_id"] == p["away"]["provider_id"])) if not same]
    if identity:
        return "ÇELİŞKİLİ", "IDENTITY_DIFFERS:" + ",".join(identity), names
    source = [v for v in c["raw"]["data"] if isinstance(v, dict) and v.get("identifier") in g["provider_fixture_ids"]]
    if not source:
        return "KANIT_YETERSİZ", "OFFICIAL_SOURCE_ROW_MISSING", names
    if not _replay_matches(source, p, g, c):
        return "ÇELİŞKİLİ", "OFFICIAL_REPLAY_DIFFERS", names
    actual = [sum(g["periods"][s][:4]) for s in ("home", "away")]
    scores = [f for f, same in (("actual", r.get("actual") == actual),
                                ("final_with_ot", r.get("final_with_ot") == g["final_scores"]),
                                ("periods", r.get("periods") == g["periods"])) if not same]
    if scores:
        return "ÇELİŞKİLİ", "SCORE_DIFFERS:" + ",".join(scores), names
    return "ONARIMA_UYGUN", "ALL_MATCH", names


def verify_exclusions(service, league, *, fetcher=None):
    """Read only: compare every pinned exclusion of ``league`` with the official season catalog.

    ONARIMA_UYGUN only when fixture id, provider id, tipoff, both team ids, a replay of
    the official source row and the stored regulation, final and period scores all match.
    ÇELİŞKİLİ when the official catalog contradicts the archive; KANIT_YETERSİZ when the
    record or the official final cannot be established. Nothing is written or repaired.
    """
    if not isinstance(service, RuntimeLedgerReports):
        raise ValueError("INVENTORY_READER_UNSUPPORTED")
    code = resolve_league(league).code
    if code not in ("EUROLEAGUE", "EUROCUP"):
        raise ValueError("VERIFY_LEAGUE_UNSUPPORTED")
    if fetcher is None:
        from season_archive_collect import fetch_document as fetcher
    path = service.path
    if path.resolve() != path:
        raise ValueError("REPORT_SYMLINK_REFUSED")
    if not path.is_file():
        return dict(status="ARCHIVE_UNAVAILABLE", league=code)
    listed = sorted(k for k in report_exclusions.entries() if k[0] == code)
    read = retry_read(lambda: _read_once(path, code, service.max_record_bytes))
    if read is None:
        return dict(status="NO_VERIFIED_LIVE_SCHEMA", league=code)
    rows = {(r[0], r[1], r[2], r[4], r[8]): r for r in read[0]}
    catalogs, items = {}, []
    for key in listed:
        cls, reason, names = _verify_one(service, key, rows.get(key), catalogs, fetcher)
        items.append(dict(fixture=key[1], model=key[2], cls=cls, reason=reason, names=names))
    observed = sorted({c["observed_at_utc"] for c in catalogs.values() if isinstance(c, dict)})
    return dict(status="READ_ONLY_EXCLUSION_VERIFICATION", league=code, items=items, observed=observed,
                query_read_only=True)


def render_verification(report):
    league = report.get("league")
    if report.get("status") != "READ_ONLY_EXCLUSION_VERIFICATION":
        return (f"{league} hariç tutma doğrulaması üretilemedi: {report.get('status')}. "
                "Arşiv doğrulanmadığı için karşılaştırma yapılmadı; hiçbir şey yazılmadı.")
    items = report["items"]
    total = len(items)
    width = max(2, len(str(total)))
    rows = [f"{i:0{width}d}/{total:0{width}d} {it['fixture']} {it['model'][:8]} {it['cls']} {it['reason']}"
            + (f" · {it['names']}" if it["names"] else "") for i, it in enumerate(items, 1)]
    summary = hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()
    counts = Counter(it["cls"] for it in items)
    when = ", ".join(datetime.fromtimestamp(t, IST).strftime("%d.%m.%Y %H:%M") for t in report["observed"]) or "kaynak okunamadı"
    return "\n".join([
        f"ZEYNAL | HARİÇ TUTULAN KAYIT DOĞRULAMASI | {league} | salt okunur",
        f"Açık listedeki {total} kayıt, resmî sezon listesiyle tek tek karşılaştırıldı "
        f"(Euroleague Basketball resmî kaynağı, api-live.euroleague.net; kaynak gözlem zamanı TSİ: {when}).",
        " | ".join(f"{c}: {counts[c]}" for c in VERIFY_CLASSES),
        "Sütunlar: sıra fixture_id sürüm sınıf neden · maç",
        *rows,
        f"TOPLAM: {total} satır | ÖZET SHA-256: {summary}",
        "ONARIMA_UYGUN: maç kimliği, sağlayıcı numarası, başlama saati, iki takım, resmî kaynak satırının yeniden "
        "doğrulanması, normal süre skoru, final skoru ve çeyreklerin hepsi arşivle birebir aynı. "
        "ÇELİŞKİLİ: resmî kaynak arşivle uyuşmuyor. KANIT_YETERSİZ: kayıt veya resmî final kesin kurulamadı.",
        "Bu yalnızca bir sınıflandırmadır: hiçbir kayıt yazılmadı, onarılmadı veya silinmedi; hariç tutma listesi ve "
        "raporlar aynı kaldı. Onarım ayrı bir tasarım ve onay gerektirir."])


def _run(reader, league, mode=None):
    try:
        return verify_exclusions(reader, league) if mode == "VERIFY" else inventory(reader, league)
    finally:
        _RUNNING.release()


async def telegram_command(update, context):
    from hybrid_engine.manual_result_settlement import USERS_ENV, authorised_user_ids
    message = update.effective_message
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    allowed = authorised_user_ids()          # same fail-closed list as /sonuclari_guncelle
    if not allowed:
        await message.reply_text(f"/{COMMAND} kapalı: yetkili kullanıcı yapılandırılmadı ({USERS_ENV}).")
        return
    if user_id not in allowed:
        await message.reply_text(f"/{COMMAND} için yetkiniz yok.")
        return
    args = [a.upper() for a in (getattr(context, "args", None) or [])]
    option = args[1] if len(args) == 2 else None
    if (len(args) not in (1, 2) or args[0] not in LEAGUES or option not in (None, "TAM", "DOGRULA", "DOĞRULA")
            or (option in ("DOGRULA", "DOĞRULA") and args[0] == "NBA")):
        await message.reply_text(f"Kullanım: /{COMMAND} NBA|EUROLEAGUE|EUROCUP [tam] | EUROLEAGUE|EUROCUP dogrula")
        return
    full = option == "TAM"
    verify = option in ("DOGRULA", "DOĞRULA")
    reader = context.application.bot_data.get("accuracy_reports")
    if reader is None:
        await message.reply_text(f"{args[0]} arşiv envanteri üretilemedi: PRODUCTION_LEDGER_NOT_CONFIGURED.")
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text("Arşiv envanteri zaten çalışıyor (önceki okuma henüz bitmedi); "
                                 "ikinci çalıştırma başlatılmadı.")
        return
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _run, reader, args[0], "VERIFY" if verify else None)
    except BaseException:
        _RUNNING.release()                   # the worker never started
        raise
    try:
        # shield: a timeout must not cancel a queued worker (it would never release).
        limit = VERIFY_TIMEOUT_SECONDS if verify else TIMEOUT_SECONDS
        report = await asyncio.wait_for(asyncio.shield(future), timeout=limit)
        from hybrid_engine.ledger_report_diagnostics import _running_model_digest
        if verify:
            text = render_verification(report)
        else:
            text = render_full_ids(report) if full else render(report, _running_model_digest())
    except asyncio.TimeoutError:
        LOG.warning("archive_inventory_timeout")
        text = (f"{args[0]} arşiv envanteri {limit} saniyede bitmedi: REPORT_TIMEOUT. Kısmi sayım "
                "gösterilmedi; hiçbir şey yazılmadı. Arka plandaki okuma bitene kadar yeni çalıştırma başlatılmaz.")
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error) as exc:
        LOG.warning("archive_inventory_failed", exc_info=True)
        text = (f"{args[0]} arşiv envanteri üretilemedi: {_reason(exc)}. "
                "Kısmi sayım gösterilmedi; hiçbir şey yazılmadı.")
    from hybrid_engine.predictions_command import split_plain
    for chunk in split_plain(text):
        await message.reply_text(chunk, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
