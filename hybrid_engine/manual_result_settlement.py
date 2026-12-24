"""/sonuclari_guncelle NBA — user-triggered settlement of verified NBA finals.

Runs only when an authorised user sends the command: no loop, no background task.
It reuses the existing writer chain (nba_ledger_settlement.settle →
LiveAnalysisLedger.reconcile), which inserts verified final results into their own
table, skips an identical existing result, refuses a conflicting one and never
touches a forecast. Only the validating reader differs from the default: the
runtime reader with its 1 MB per-record limit, so the immutable oversized NBA
records do not block settlement. Unconfigured authorisation keeps it disabled.
"""
import asyncio
import logging
import os
import sqlite3

LOG = logging.getLogger(__name__)
COMMAND = "sonuclari_guncelle"
USERS_ENV = "ZEYNAL_RESULT_SETTLEMENT_USER_IDS"
_LOCK = asyncio.Lock()
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error)


def authorised_user_ids(raw=None):
    """Positive integer Telegram user ids from the env; anything malformed disables the command."""
    raw = os.getenv(USERS_ENV, "") if raw is None else raw
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0:
            return frozenset()
        ids.add(int(part))
    return frozenset(ids)


def _ledger(service):
    if service is None or getattr(service, "configuration_error", None):
        return None
    ledger = getattr(service, "ledger", None)
    if ledger is None:
        factory = getattr(service, "ledger_factory", None)
        ledger = factory() if factory is not None else None
    return ledger


def run_settlement(service, *, fetcher=None):
    from hybrid_engine.nba_ledger_settlement import settle
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    ledger = _ledger(service)
    if ledger is None:
        return dict(status="ABSTAIN", reason="EXISTING_VERIFIED_LEDGER_NOT_AVAILABLE")
    kwargs = dict(reports=RuntimeLedgerReports)
    if fetcher is not None:
        kwargs["fetcher"] = fetcher
    return settle(ledger, **kwargs)


def render(result):
    if result.get("status") == "ABSTAIN":
        return f"NBA sonuç güncellemesi yapılmadı: {result.get('reason')}. Arşive yazılmadı."
    lines = ["NBA SONUÇ GÜNCELLEMESİ | yalnızca doğrulanmış resmî final skorları",
             f"Kontrol edilen tahmin kaydı: {result['checked']} | maç saati geçmiş ve sonucu beklenen: {result['due']}",
             f"Yeni yazılan sonuç: {result['settled']} | hâlâ sonuç bekleyen: {result['pending']}"]
    if result.get("unavailable_dates"):
        lines.append("Kaynağa ulaşılamayan ESPN tarihleri: " + ", ".join(result["unavailable_dates"]))
    if result.get("invalid_dates"):
        lines.append("Geçersiz ESPN belgesi gelen tarihler: "
                     + ", ".join(f"{d['date']} ({d['error_type']})" for d in result["invalid_dates"]))
    lines.append(f"Durum: {result['status']}")
    lines.append("Tahmin kayıtları değiştirilmedi. Aynı sonuç ikinci kez yazılmaz; çelişen sonuç reddedilir. "
                 "Bitmemiş, ertelenmiş veya normal sezon dışı maçlar (ör. NBA Cup finali) bekleyen olarak kalır; "
                 "bu bir normal sezon sonucu eksikliği değildir.")
    return "\n".join(lines)


async def telegram_command(update, context):
    message = update.effective_message
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    allowed = authorised_user_ids()
    if not allowed:
        await message.reply_text(
            f"/{COMMAND} kapalı: yetkili kullanıcı yapılandırılmadı ({USERS_ENV}). Arşive yazılmadı. "
            f"Telegram kullanıcı kimliğiniz: {user_id}")
        return
    if user_id not in allowed:
        await message.reply_text(f"/{COMMAND} için yetkiniz yok. Arşive yazılmadı.")
        return
    args = [a.upper() for a in (getattr(context, "args", None) or [])]
    if args != ["NBA"]:
        await message.reply_text(f"Kullanım: /{COMMAND} NBA (şimdilik yalnızca NBA).")
        return
    if _LOCK.locked():
        await message.reply_text("NBA sonuç güncellemesi zaten çalışıyor; ikinci çalıştırma başlatılmadı.")
        return
    async with _LOCK:
        await message.reply_text("NBA sonuç güncellemesi başladı; ESPN resmî final skorları kontrol ediliyor…")
        service = context.application.bot_data.get("verified_analysis_service")
        try:
            result = await asyncio.to_thread(run_settlement, service)
            text = render(result)
        except ERRORS as exc:
            LOG.warning("manual_result_settlement_failed", exc_info=True)
            text = (f"NBA sonuç güncellemesi tamamlanamadı: {str(exc)[:120] or type(exc).__name__} "
                    f"({type(exc).__name__}). Tahmin kayıtları değiştirilmedi.")
    await message.reply_text(text)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
