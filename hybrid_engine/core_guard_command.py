"""/cekirdek_koruma: operator command for the option (b) guard on the immutable core tables.

  /cekirdek_koruma kontrol
      Read-only. Running release, SQLite version, journal mode, schema check, guard state
      and per-table row count + SHA-256 (one consistent read snapshot).

  /cekirdek_koruma butunluk
      Read-only PRAGMA integrity_check over the whole file (core_table_guard.integrity):
      result, first messages, duration, file size. Separate from kontrol on purpose: it
      reads every page and, in the rollback journal mode, archive writes (which wait 1 s) cannot
      commit while it runs, so run it when no analysis is being archived. It stops itself at
      INTEGRITY_MAX_SECONDS and then reports "not verified", never OK. Repairs nothing.

  /cekirdek_koruma uygula APPLY-CORE-GUARD <snapshot_token>
      Writes the schema only (three guard triggers; no stored row changes), through
      hybrid_engine.core_table_guard.apply in one IMMEDIATE transaction. The token is the full
      SHA-256 the check printed over the SQLite version, the running release, the schema
      verdict, the guard state, every table's row digest and the stored definitions of the
      core tables, their indexes and triggers; apply recomputes it inside the
      write transaction and proceeds only on an exact match. It is a snapshot confirmation,
      not a secret: who may run the command is decided by the operator user list alone.
      If any of those inputs changed since the check (a new forecast, a new index or trigger
      on a core table, another release, another library), the apply refuses and writes
      nothing; run the check again.

      Scope of the schema check (not an allowlist of every object): apply refuses only when
      a core table or one of the six existing immutability triggers is missing, a primary
      key differs, a key column is nullable or has a default, another UNIQUE index exists,
      or a guard trigger of the same name has a different body. Other objects already on a
      core table at check time (a non-unique index, another trigger) are not refused; the
      token only guarantees they did not change between check and apply. apply also
      compares row digests before/after inside the transaction. The post-commit
      verification is reported separately: if it fails after the commit, the output says so
      and never claims a rollback.

Same fail-closed authorisation list as /sonuclari_guncelle (ZEYNAL_RESULT_SETTLEMENT_USER_IDS),
one run at a time (held by the worker thread), a timeout never cancels a running worker.
"""
import asyncio
import logging
import os
import re
import sqlite3
import threading

from hybrid_engine import core_table_guard

LOG = logging.getLogger(__name__)
COMMAND = "cekirdek_koruma"
CONFIRM_TOKEN = "APPLY-CORE-GUARD"
TIMEOUT_SECONDS = 30
USAGE = (f"Kullanım: /{COMMAND} kontrol | /{COMMAND} butunluk | /{COMMAND} uygula {CONFIRM_TOKEN} <kontrol_belirteci>")
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error)
_RUNNING = threading.Lock()


def _release():
    value = os.getenv("ZEYNAL_RELEASE_SHA", "")
    return value if re.fullmatch(r"[0-9a-f]{40}", value) else None


def _reason(exc):
    text = str(exc)
    return text if text in core_table_guard.KNOWN_CODES else type(exc).__name__


def render_check(report, release):
    lines = [f"ZEYNAL | ÇEKİRDEK TABLO KORUMASI | kontrol | salt okunur",
             f"Kontrol belirteci: {report['token'] or 'YOK (şema doğrulanamadı)'}",
             f"Çalışan sürüm: {release or 'BİLİNMİYOR'}",
             f"SQLite: {report['sqlite_version']} | journal: {report['journal_mode']}",
             f"Şema: {report['schema']} | tanım özeti: {report['definitions']}",
             f"Koruma: {report['guard']['status']}"
             + (f" (eksik: {', '.join(report['guard']['missing'])})" if report['guard']['missing'] else "")
             + (f" (farklı gövde: {', '.join(report['guard']['mismatched'])})" if report['guard']['mismatched'] else "")]
    if report["tables"] is None:
        lines.append("Satır özetleri hesaplanmadı: şema doğrulanamadı; uygulama yapılamaz.")
    else:
        for table, item in report["tables"].items():
            lines.append(f"{table}: {item['rows']} satır | SHA-256 {item['sha256']}")
    if report["token"] and report["schema"] == "OK" and report["guard"]["status"] == "MISSING" and release:
        lines.append(f"Uygulamak için: /{COMMAND} uygula {CONFIRM_TOKEN} {report['token']}")
        lines.append("Belirteç bu kontrolün anlık görüntüsüne bağlı: arada yeni bir kayıt yazılırsa uygulama reddedilir.")
    lines.append("Salt okunur: hiçbir kayıt veya şema yazılmadı.")
    return "\n".join(lines)


def render_integrity(report, release):
    status = report["status"]
    verdict = {"OK": "ok", "FAILED": "HATALI",
               "INTERRUPTED_TIME_LIMIT": f"DOĞRULANAMADI (süre sınırı {report['max_seconds']:g} sn doldu)"}[status]
    size = report["size_bytes"]
    lines = [f"ZEYNAL | ÇEKİRDEK TABLO KORUMASI | bütünlük | salt okunur",
             f"Çalışan sürüm: {release or 'BİLİNMİYOR'}",
             f"SQLite: {report['sqlite_version']} | journal: {report['journal_mode']}",
             f"Dosya: {size / (1024 * 1024):.2f} MB ({size} bayt) | sayfa {report['page_count']} × {report['page_size']} bayt",
             f"integrity_check: {verdict}",
             f"Süre: {report['seconds']:.3f} sn"]
    if status == "FAILED":
        shown = report["messages"]
        lines.append(f"İlk {len(shown)} ileti (en fazla {core_table_guard.INTEGRITY_MAX_MESSAGES}):")
        lines.extend("· " + text for text in shown)
        lines.append("Hiçbir onarım yapılmadı. Bu sonuçla şema veya kayıt değişikliği yapmayın; önce birlikte inceleyin.")
    lines.append("Kontrol süresince arşiv yazımı bekler; maç analizi sürerken çalıştırmayın.")
    lines.append("Salt okunur: hiçbir kayıt veya şema yazılmadı.")
    return "\n".join(lines)


def render_apply(result, release):
    lines = [f"ZEYNAL | ÇEKİRDEK TABLO KORUMASI | uygulandı",
             f"Çalışan sürüm: {release}",
             f"Oluşturulan tetikleyici: {', '.join(result['created']) or 'yok'}",
             f"Zaten var olan: {', '.join(result['already']) or 'yok'}"]
    for table in core_table_guard.TABLE_KEYS:
        b, a = result["before"][table], result["after"][table]
        same = "AYNI" if a == b else "FARKLI"
        lines.append(f"{table}: önce {b['rows']} satır {b['sha256']} | sonra {a['rows']} satır {a['sha256']} | {same}")
    verify = result["verify"]
    if verify.get("status") == "GUARDED":
        lines.append("Commit sonrası doğrulama: GUARDED")
    else:
        lines.append(f"İşlem commit edildi. Commit sonrası doğrulama başarısız veya belirsiz: "
                     f"{verify.get('status')}{' (' + verify['error'] + ')' if verify.get('error') else ''}. "
                     f"Geri alındığı iddia edilmiyor; /{COMMAND} kontrol ile durumu yeniden görün.")
    lines.append("Yalnızca şema yazıldı; satır özetleri işlem içinde önce ve sonra aynı.")
    return "\n".join(lines)


def _run(path, apply, release, token=None, mode=None):
    try:
        if mode == "butunluk":
            return core_table_guard.integrity(path)
        if not apply:
            return core_table_guard.inspect(path, release=release)
        result = core_table_guard.apply(path, expected_token=token, release=release)   # committed past here
        try:
            result["verify"] = core_table_guard.verify(path)
        except ERRORS as exc:                     # after the commit: report, never as a rollback
            result["verify"] = dict(status="UNKNOWN", error=_reason(exc))
        return result
    finally:
        _RUNNING.release()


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
    mode = args[0].lower() if args else None
    if not ((mode in ("kontrol", "butunluk") and len(args) == 1) or (mode == "uygula" and len(args) == 3)):
        await message.reply_text(USAGE)
        return
    apply = mode == "uygula"
    release = _release()
    token = None
    if apply:
        confirm, token = args[1], args[2].lower()
        if confirm != CONFIRM_TOKEN:
            await message.reply_text(f"Onay metni hatalı; hiçbir şey yazılmadı. {USAGE}")
            return
        if release is None:
            await message.reply_text("Çalışan sürüm bilinmiyor; hiçbir şey yazılmadı.")
            return
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            await message.reply_text(f"Kontrol belirteci geçersiz; hiçbir şey yazılmadı. Önce /{COMMAND} kontrol çalıştırın.")
            return
    reader = context.application.bot_data.get("accuracy_reports")
    path = getattr(reader, "path", None)
    if path is None:
        await message.reply_text(f"/{COMMAND}: PRODUCTION_LEDGER_NOT_CONFIGURED; hiçbir şey yazılmadı.")
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text(f"/{COMMAND} zaten çalışıyor; ikinci çalıştırma başlatılmadı.")
        return
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _run, path, apply, release, token, mode)
    except BaseException:
        _RUNNING.release()
        raise
    try:
        result = await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS)
        text = (render_apply(result, release) if apply else
                render_integrity(result, release) if mode == "butunluk" else render_check(result, release))
    except asyncio.TimeoutError:
        LOG.warning("core_guard_timeout")
        text = (f"/{COMMAND} {TIMEOUT_SECONDS} saniyede bitmedi: REPORT_TIMEOUT. Sonuç bilinmiyor; "
                f"bitince /{COMMAND} kontrol ile durumu görün. Bitene kadar yeni çalıştırma başlatılmaz.")
    except ERRORS as exc:                          # raised by inspect, or by apply before/at its commit
        LOG.warning("core_guard_failed", exc_info=True)
        if not apply:
            what = "bütünlük kontrolü yapılamadı" if mode == "butunluk" else "kontrol edilemedi"
            text = f"/{COMMAND} {what}: {_reason(exc)}. Hiçbir şey yazılmadı."
        elif _reason(exc) == "CORE_GUARD_SNAPSHOT_CHANGED":
            text = (f"/{COMMAND} uygulanmadı: CORE_GUARD_SNAPSHOT_CHANGED. Kontrolden bu yana veritabanı, sürüm veya "
                    f"SQLite değişti (örneğin yeni bir tahmin yazıldı). Hiçbir şey yazılmadı; /{COMMAND} kontrol ile "
                    "yeni belirteç alın.")
        else:
            text = (f"/{COMMAND} uygulanmadı: {_reason(exc)}. Yazma işlemi tamamlanmadı ve geri alındı; "
                    "hiçbir kayıt değiştirilmedi.")
    await message.reply_text(text, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
