"""/simulasyon_dogrula NBA|EUROLEAGUE|EUROCUP <fixture_id> — replay a sealed forecast's two simulations.

Reads one archived snapshot of the RUNNING model version and runs, inside the production
process (same Python, same code), the two simulations again from the inputs stored in that
snapshot, then compares every stored output field:

  A · prematch_monte_carlo.PrematchMonteCarloEngine (P05–P95, win probabilities)
      inputs: prediction.home/away, history.{home,away}.points_for_std, and the recorded
      simulations/seed. score_correlation=0 and shared_pace_std=0 are this model version's
      code constants (verified_analysis.project_scores); the version check below guarantees
      they are the constants the record was made with.
  B · period_decision_layer.covariance_simulation (scenarios, sample means, cumulative margins)
      inputs: multilayer.injury_rotation.{home,away}.adjusted_quarters,
      multilayer.historical_profile.teams.{home,away}.game_vectors and the recorded
      simulations/seed/cross_team_pace_correlation. cross_team_pace_observations/method are
      recorded metadata about how the correlation was estimated; they are shown as recorded,
      not recomputed.

Result per simulation: BİREBİR UYUMLU (every stored field equal), FARKLI (fields listed), or
DOĞRULANAMADI (record missing, hash mismatch, other model version, input missing — no
default is ever substituted). project_scores itself cannot be replayed: the raw provider
documents are not in the snapshot. BİREBİR UYUMLU only shows the same stored inputs give the
same output; it is not evidence of forecast accuracy or calibration.

Read only: SQLite opened with mode=ro and PRAGMA query_only, the snapshot hash is checked with
LiveAnalysisLedger._decode (LiveAnalysisLedger.get is not used: it may confirm a commit
receipt), nothing is written, no network request is made. MODEL_DIGEST files are imported,
never changed.
"""
import asyncio
from contextlib import closing
from dataclasses import asdict
import json
import logging
import math
import platform
import re
import sqlite3
import threading

LOG = logging.getLogger(__name__)
COMMAND = "simulasyon_dogrula"
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")
TIMEOUT_SECONDS = 25
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_FIELDS_SHOWN = 10
USAGE = f"Kullanım: /{COMMAND} NBA|EUROLEAGUE|EUROCUP <maç kimliği (64 hex) veya en az 8 hanelik benzersiz başı>"
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error)
MATCH, DIFFERENT, UNVERIFIABLE = "BİREBİR UYUMLU", "FARKLI", "DOĞRULANAMADI"
B_METADATA = ("cross_team_pace_observations", "cross_team_pace_method")
_RUNNING = threading.Lock()


class Unverifiable(ValueError):
    """A replay that cannot be made honestly; the code says why."""


def _running_digest():
    from verified_analysis import MODEL_DIGEST
    return MODEL_DIGEST


def _canonical(value):
    """JSON round trip, as stored: tuples become lists, floats keep their exact repr."""
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))


def _differences(stored, replayed, prefix=""):
    """Dotted paths whose values differ (stored vs replayed), in a stable order."""
    if isinstance(stored, dict) and isinstance(replayed, dict):
        out = []
        for key in sorted(set(stored) | set(replayed), key=str):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in stored or key not in replayed:
                out.append(path)
            else:
                out.extend(_differences(stored[key], replayed[key], path))
        return out
    if isinstance(stored, list) and isinstance(replayed, list) and len(stored) == len(replayed):
        out = []
        for i, (s, r) in enumerate(zip(stored, replayed)):
            out.extend(_differences(s, r, f"{prefix}[{i}]"))
        return out
    return [] if stored == replayed and type(stored) is type(replayed) else [prefix or "(kök)"]


def _field(container, *path):
    value = container
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise Unverifiable("INPUT_MISSING:" + ".".join(path))
        value = value[key]
    return value


def _number(container, *path):
    value = _field(container, *path)
    if type(value) not in (int, float) or not math.isfinite(value):
        raise Unverifiable("INPUT_INVALID:" + ".".join(path))
    return value


def _count(container, *path):
    value = _field(container, *path)
    if type(value) is not int:
        raise Unverifiable("INPUT_INVALID:" + ".".join(path))
    return value


def replay_a(payload):
    from prematch_monte_carlo import PrematchMonteCarloEngine, PrematchSimulationInput
    prediction = _field(payload, "prediction")
    stored = _field(prediction, "simulation")
    if not isinstance(stored, dict):
        raise Unverifiable("SIMULATION_A_NOT_RECORDED")
    replayed = asdict(PrematchMonteCarloEngine().simulate(PrematchSimulationInput(
        home_mean=_number(prediction, "home"), away_mean=_number(prediction, "away"),
        home_std=_number(payload, "history", "home", "points_for_std"),
        away_std=_number(payload, "history", "away", "points_for_std"),
        score_correlation=0.0, shared_pace_std=0.0,
        simulations=_count(stored, "simulations"), seed=_count(stored, "seed"))))
    return _compare(stored, replayed, dict(seed=stored["seed"], simulations=stored["simulations"]))


def replay_b(payload):
    from hybrid_engine.period_decision_layer import covariance_simulation
    layer = _field(payload, "prediction", "multilayer")
    stored = _field(layer, "covariance_simulation")
    if not isinstance(stored, dict):
        raise Unverifiable("SIMULATION_B_NOT_RECORDED")
    quarters = [_field(layer, "injury_rotation", side, "adjusted_quarters") for side in ("home", "away")]
    vectors = [_field(layer, "historical_profile", "teams", side, "game_vectors") for side in ("home", "away")]
    replayed = covariance_simulation(
        quarters[0], quarters[1], vectors[0], vectors[1],
        simulations=_count(stored, "simulations"), seed=_count(stored, "seed"),
        cross_team_pace_correlation=_number(stored, "cross_team_pace_correlation"))
    for key in B_METADATA:                       # how rho was estimated: recorded metadata, not an output
        if key in stored:
            replayed[key] = stored[key]
    return _compare(stored, replayed, dict(seed=stored["seed"], simulations=stored["simulations"]))


def _attribute(result, recorded_python, running_python):
    """A difference counts as FARKLI only when the Python version is known to be the same: with a
    different or unrecorded version the cause (code or interpreter) cannot be told apart. Equal
    outputs stay BİREBİR UYUMLU whatever the version: the same output was reproduced."""
    if result["status"] != DIFFERENT or recorded_python == running_python:
        return result
    reason = "PYTHON_VERSION_UNRECORDED" if recorded_python is None else "PYTHON_VERSION_MISMATCH"
    return dict(result, status=UNVERIFIABLE, reason=reason)


def _compare(stored, replayed, info):
    diffs = _differences(_canonical(stored), _canonical(replayed))
    return dict(status=MATCH if not diffs else DIFFERENT, differences=diffs, **info)


def _open_read_only(path):
    """The only connection this command opens: read-only file mode plus query_only."""
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    return db


def _read(path, league, fixture, running):
    """(payload, sha256, fixture_id, other model digests) from a read-only connection."""
    from live_analysis_ledger import LiveAnalysisLedger
    with closing(_open_read_only(path)) as db:
        db.execute("BEGIN")
        if len(fixture) == 64:
            ids = [fixture]
        else:
            ids = [r[0] for r in db.execute(
                "SELECT DISTINCT fixture_id FROM live_analysis_snapshots WHERE league=? AND substr(fixture_id,1,?)=?",
                (league, len(fixture), fixture))]
            if len(ids) > 1:
                raise Unverifiable("FIXTURE_PREFIX_AMBIGUOUS")
        if not ids:
            raise Unverifiable("FIXTURE_NOT_FOUND")
        fid = ids[0]
        versions = [r[0] for r in db.execute(
            "SELECT model_digest FROM live_analysis_snapshots WHERE league=? AND fixture_id=? ORDER BY model_digest",
            (league, fid))]
        row = db.execute(
            "SELECT CASE WHEN length(CAST(payload AS BLOB))<=? THEN payload END, sha256, length(CAST(payload AS BLOB))"
            " FROM live_analysis_snapshots WHERE league=? AND fixture_id=? AND model_digest=?",
            (MAX_SNAPSHOT_BYTES, league, fid, running)).fetchone()
        db.rollback()
    if not versions:
        raise Unverifiable("FIXTURE_NOT_FOUND")
    if row is None:
        return None, None, fid, versions
    raw, pin, size = row
    if raw is None or size > MAX_SNAPSHOT_BYTES:
        raise Unverifiable("SNAPSHOT_SIZE_LIMIT")
    try:
        payload = LiveAnalysisLedger._decode(raw, pin, expected=(league, fid, running))
    except (ValueError, KeyError, TypeError) as exc:
        raise Unverifiable("SNAPSHOT_HASH_OR_RECORD_INVALID:" + type(exc).__name__) from None
    return payload, pin, fid, versions


def run(path, league, fixture):
    """Report dict; never writes. A worker-thread entry point (releases the run lock)."""
    try:
        running = _running_digest()
        payload, pin, fid, versions = _read(path, league, fixture, running)
        report = dict(league=league, fixture_id=fid, running=running, versions=versions,
                      python=platform.python_version(), snapshot_sha256=pin)
        if payload is None:
            report.update(record=UNVERIFIABLE, reason="RUNNING_MODEL_VERSION_NOT_RECORDED")
            return report
        recorded = payload.get("runtime_python")
        report.update(record="VERIFIED_HASH", home=_name(payload, "home"), away=_name(payload, "away"),
                      recorded_python=recorded if isinstance(recorded, str) and recorded else None)
        for key, replay in (("a", replay_a), ("b", replay_b)):
            try:
                report[key] = _attribute(replay(payload), report["recorded_python"], report["python"])
            except Unverifiable as exc:
                report[key] = dict(status=UNVERIFIABLE, reason=str(exc))
            except ERRORS as exc:
                report[key] = dict(status=UNVERIFIABLE, reason="REPLAY_FAILED:" + type(exc).__name__)
        return report
    finally:
        _RUNNING.release()


def _name(payload, side):
    team = payload.get(side) if isinstance(payload.get(side), dict) else {}
    return str(team.get("official_name") or team.get("provider_id") or "?")


def _line(label, result):
    status = result["status"]
    if status == UNVERIFIABLE:
        text = f"{label}: {UNVERIFIABLE} · {result['reason']}"
        if result.get("differences"):
            text += f" · çıktı farkı {len(result['differences'])} alan (neden kod mu Python mı ayırt edilemez)"
        return text
    head = f"{label} (tohum {result['seed']}, {result['simulations']:,} senaryo): {status}"
    if status == DIFFERENT:
        shown = result["differences"][:MAX_FIELDS_SHOWN]
        more = len(result["differences"]) - len(shown)
        head += " · farklı alan " + str(len(result["differences"])) + ": " + ", ".join(shown) + (f" +{more}" if more > 0 else "")
    return head


def _python_line(report):
    recorded, running = report.get("recorded_python"), report["python"]
    if recorded is None:
        return f"Python: kayıtta sürüm yok · şimdi {running}"
    if recorded == running:
        return f"Python: kayıt {recorded} · şimdi {running} · aynı"
    return (f"Python: kayıt {recorded} · şimdi {running} · sürüm farklı — çıktı farkı çıkarsa FARKLI değil "
            "DOĞRULANAMADI yazılır (Python dağılım yöntemleri için sürümler arası aynılık garantisi vermez).")


def render(report):
    lines = [f"ZEYNAL | SİMÜLASYON TEKRAR ÜRETİMİ | {report['league']} | salt okunur",
             f"Maç kimliği: {report['fixture_id']}"]
    if report.get("record") == UNVERIFIABLE:
        others = ", ".join(v[:8] for v in report["versions"])
        lines += [f"Sonuç: {UNVERIFIABLE} · çalışan sürümün ({report['running'][:8]}) bu maç için kaydı yok.",
                  f"Kayıtlı sürümler: {others}. Simülasyon kodu MODEL_DIGEST kapsamında olduğundan farklı sürümün "
                  "kaydı yeniden çalıştırılmadı."]
    else:
        lines += [f"Maç: {report['home']} – {report['away']}",
                  f"Kayıt: snapshot SHA-256 {report['snapshot_sha256']} · özet doğrulandı · sürüm "
                  f"{report['running'][:8]} = çalışan sürüm",
                  _python_line(report),
                  _line("Simülasyon A · P05–P95", report["a"]),
                  _line("Simülasyon B · senaryolar", report["b"]),
                  "project_scores: yeniden hesaplanamaz — ham sağlayıcı girdileri kayıtta yok.",
                  f"{MATCH} yalnızca aynı kayıtlı girdilerle aynı çıktının üretildiğini gösterir; "
                  "tahmin isabeti veya kalibrasyon kanıtı değildir."]
    lines.append(f"Python {report['python']} · Salt okunur: hiçbir kayıt yazılmadı, ağ isteği yapılmadı.")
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
    if len(args) != 2 or args[0].upper() not in LEAGUES or not re.fullmatch(r"[0-9a-f]{8,64}", args[1].lower()):
        await message.reply_text(USAGE)
        return
    league, fixture = args[0].upper(), args[1].lower()
    reader = context.application.bot_data.get("accuracy_reports")
    path = getattr(reader, "path", None)
    if path is None:
        await message.reply_text(f"/{COMMAND}: PRODUCTION_LEDGER_NOT_CONFIGURED; hiçbir şey yazılmadı.")
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text(f"/{COMMAND} zaten çalışıyor; ikinci çalıştırma başlatılmadı.")
        return
    try:
        future = asyncio.get_running_loop().run_in_executor(None, run, path, league, fixture)
    except BaseException:
        _RUNNING.release()
        raise
    try:
        text = render(await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS))
    except asyncio.TimeoutError:
        LOG.warning("simulation_replay_timeout")
        text = (f"/{COMMAND} {TIMEOUT_SECONDS} saniyede bitmedi: REPORT_TIMEOUT. Sonuç bilinmiyor; "
                "hiçbir şey yazılmadı. Bitene kadar yeni çalıştırma başlatılmaz.")
    except Unverifiable as exc:
        text = f"/{COMMAND}: {UNVERIFIABLE} · {exc}. Hiçbir şey yazılmadı."
    except ERRORS as exc:
        LOG.warning("simulation_replay_failed", exc_info=True)
        text = f"/{COMMAND} çalıştırılamadı: {type(exc).__name__}. Hiçbir şey yazılmadı."
    await message.reply_text(text, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
