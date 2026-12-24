"""/sonuclari_guncelle NBA|EUROLEAGUE|EUROCUP — user-triggered settlement of verified finals.

EUROLEAGUE / EUROCUP use hybrid_engine.europe_settlement, which writes only through
the existing Europe result writer (identifier-only selection, replay, per-fixture
refusal); see that module. The NBA description follows.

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
import re
import sqlite3

LOG = logging.getLogger(__name__)
COMMAND = "sonuclari_guncelle"
USERS_ENV = "ZEYNAL_RESULT_SETTLEMENT_USER_IDS"
# One run at a time inside this bot process (production runs one process on one
# machine). Across processes the database still refuses duplicates/conflicts.
_LOCK = asyncio.Lock()
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error)


_USER_ID = re.compile(r"[0-9]{1,20}")


def authorised_user_ids(raw=None):
    """Positive ASCII-digit Telegram user ids, comma separated (spaces around ids allowed).

    Fail closed: an empty part (``42,,99``, ``42,``), a non-ASCII digit, a sign, a
    separator other than a comma or any other malformed part disables the command.
    """
    raw = os.getenv(USERS_ENV, "") if raw is None else raw
    if not raw.strip():
        return frozenset()
    ids = set()
    for part in raw.split(","):
        part = part.strip(" ")
        if not _USER_ID.fullmatch(part) or int(part) <= 0:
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


class _RunCountingLedger:
    """Passes settle() the real ledger, counting only what this run's reconcile calls
    committed. reconcile() returns the rows it inserted; a reconcile that raises rolls
    its own transaction back (sqlite3 ``with db``), so it contributes nothing. Results
    written by any other process are never attributed to this run."""

    def __init__(self, ledger):
        self._ledger, self.written = ledger, 0

    @property
    def path(self):
        return self._ledger.path

    def reconcile(self, catalog, *, trusted_sha256):
        inserted = self._ledger.reconcile(catalog, trusted_sha256=trusted_sha256)
        self.written += inserted
        return inserted


class SettlementFailed(RuntimeError):
    """settle() stopped; ``written`` results were already committed before the error."""

    def __init__(self, cause, written):
        super().__init__(str(cause)[:120] or type(cause).__name__)
        self.cause, self.written = cause, written


def run_settlement(service, *, fetcher=None):
    """Each result is committed in its own transaction (per ESPN date), as in the
    existing writer: a later error never leaves a half-written result, but results
    committed before it stay. The count this run committed before an error is reported."""
    from hybrid_engine.nba_ledger_settlement import settle
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    ledger = _ledger(service)
    if ledger is None:
        return dict(status="ABSTAIN", reason="EXISTING_VERIFIED_LEDGER_NOT_AVAILABLE")
    kwargs = dict(reports=RuntimeLedgerReports)
    if fetcher is not None:
        kwargs["fetcher"] = fetcher
    counted = _RunCountingLedger(ledger)
    try:
        return settle(counted, **kwargs)
    except ERRORS as exc:
        raise SettlementFailed(exc, counted.written) from exc


def run_europe_settlement(service, league, *, fetcher=None):
    """Same contract as run_settlement for one Europe league; written count survives a later error."""
    from hybrid_engine.europe_settlement import settle_europe
    ledger = _ledger(service)
    if ledger is None:
        return dict(status="ABSTAIN", league=league, reason="EXISTING_VERIFIED_LEDGER_NOT_AVAILABLE")
    progress = {}
    kwargs = {} if fetcher is None else dict(fetcher=fetcher)
    try:
        return settle_europe(ledger, league, progress=progress, **kwargs)
    except ERRORS as exc:
        raise SettlementFailed(exc, progress.get("written", 0)) from exc


EUROPE_NAMES = {"EUROLEAGUE": "EuroLeague", "EUROCUP": "EuroCup"}
EUROPE_SOURCE = "Euroleague Basketball resmî kaynağı, api-live.euroleague.net"


def render_europe(result):
    league = result.get("league")
    name = EUROPE_NAMES.get(league, league)
    if result.get("status") == "ABSTAIN":
        return f"{league} sonuç güncellemesi yapılmadı: {result.get('reason')}. Arşive yazılmadı."
    lines = [f"{league} SONUÇ GÜNCELLEMESİ | yalnızca doğrulanmış {name} resmî final skorları ({EUROPE_SOURCE})",
             f"Kontrol edilen tahmin kaydı: {result['checked']} | maç saati geçmiş ve sonucu beklenen: {result['due']}",
             f"Yeni yazılan sonuç: {result['settled']} | hâlâ sonuç bekleyen: {result['pending']}"]
    if result["due"] == 0:
        lines.append("Doğrulanmış arşiv kontrol edildi; başlama saati geçmiş ve sonucu beklenen maç yok. "
                     "Resmî kaynağa istek yapılmadı.")
    refusals = result.get("refusals") or []
    lines.append(f"Reddedilen maç (yazılmadı): {len(refusals)}")
    for item in refusals:
        label = item.get("match") or ("maç kimliği " + str(item["fixture_id"])[:8])
        lines.append(f"  {label} · {item['reason']} · {item['records']} tahmin kaydı")
    for item in result.get("unavailable_seasons") or []:
        lines.append(f"Kaynağa ulaşılamayan sezon: {item['season']} ({item['reason']}); bu sezon için hiçbir şey yazılmadı.")
    if result.get("excluded_count"):
        lines.append(f"Açık hariç tutma listesindeki {result['excluded_count']} eski kayıt bu sayımlara girmez ve değiştirilmedi.")
    lines.append(f"Durum: {result['status']}")
    lines.append("Sonuçlar yalnızca mevcut Avrupa sonuç yazıcısıyla yazılır: maç kimliği, başlama saati, takımlar, final ve "
                 "çeyrekler resmî kaynaktan yeniden doğrulanır; kaynağı boş veya doğrulanamayan maç yazılmaz.")
    lines.append("Tahmin kayıtları ve mevcut sonuçlar değiştirilmedi. Aynı sonuç ikinci kez yazılmaz. Her sezon kataloğu "
                 "tek bir işlemde yazılır: bir sezonda çelişen sonuç varsa o sezonun hiçbir sonucu yazılmaz (yarım kayıt "
                 "oluşmaz), ancak aynı çalıştırmada daha önce işlenen sezonların sonuçları geri alınmaz. Bitmemiş veya "
                 "doğrulanamayan maçlar bekleyen olarak kalır.")
    return "\n".join(lines)


def render(result):
    if result.get("status") == "ABSTAIN":
        return f"NBA sonuç güncellemesi yapılmadı: {result.get('reason')}. Arşive yazılmadı."
    lines = ["NBA SONUÇ GÜNCELLEMESİ | yalnızca doğrulanmış resmî final skorları",
             f"Kontrol edilen tahmin kaydı: {result['checked']} | maç saati geçmiş ve sonucu beklenen: {result['due']}",
             f"Yeni yazılan sonuç: {result['settled']} | hâlâ sonuç bekleyen: {result['pending']}"]
    if result['due'] == 0:
        lines.append("Doğrulanmış arşiv kontrol edildi; başlama saati geçmiş ve sonucu beklenen maç yok. "
                     "ESPN'e istek yapılmadı.")
    if result.get("unavailable_dates"):
        lines.append("Kaynağa ulaşılamayan ESPN tarihleri: " + ", ".join(result["unavailable_dates"]))
    if result.get("invalid_dates"):
        lines.append("Geçersiz ESPN belgesi gelen tarihler: "
                     + ", ".join(f"{d['date']} ({d['error_type']})" for d in result["invalid_dates"]))
    lines.append(f"Durum: {result['status']}")
    lines.append("Her sonuç ayrı bir veritabanı işlemiyle tam olarak yazılır; bir ESPN tarihi hata verirse "
                 "diğer tarihlerin sonuçları geçerli kalır.")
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
    if len(args) != 1 or args[0] not in ("NBA", "EUROLEAGUE", "EUROCUP"):
        await message.reply_text(f"Kullanım: /{COMMAND} NBA|EUROLEAGUE|EUROCUP")
        return
    league = args[0]
    if _LOCK.locked():
        await message.reply_text(f"{league} sonuç güncellemesi zaten çalışıyor; ikinci çalıştırma başlatılmadı.")
        return
    if league != "NBA":
        async with _LOCK:
            await message.reply_text(f"{league} sonuç güncellemesi başladı; {EUROPE_NAMES[league]} resmî final skorları "
                                     f"kontrol ediliyor ({EUROPE_SOURCE})…")
            service = context.application.bot_data.get("verified_analysis_service")
            try:
                text = render_europe(await asyncio.to_thread(run_europe_settlement, service, league))
            except SettlementFailed as exc:
                LOG.warning("manual_result_settlement_failed", exc_info=True)
                text = (f"{league} sonuç güncellemesi tamamlanamadı: {exc} ({type(exc.cause).__name__}). "
                        f"Bu çalıştırmanın hata öncesi tam olarak yazdığı sonuç: {exc.written} (her sezon kataloğu tek "
                        "işlemde yazılır: hatalı sezondan hiçbir şey yazılmadı, daha önce tamamlanan sezonların sonuçları "
                        "geçerli kalır). Tahmin kayıtları değiştirilmedi.")
        await message.reply_text(text)
        return
    async with _LOCK:
        await message.reply_text("NBA sonuç güncellemesi başladı; ESPN resmî final skorları kontrol ediliyor…")
        service = context.application.bot_data.get("verified_analysis_service")
        try:
            result = await asyncio.to_thread(run_settlement, service)
            text = render(result)
        except SettlementFailed as exc:
            LOG.warning("manual_result_settlement_failed", exc_info=True)
            written = "belirlenemedi" if exc.written is None else str(exc.written)
            text = (f"NBA sonuç güncellemesi tamamlanamadı: {exc} ({type(exc.cause).__name__}). "
                    f"Bu çalıştırmanın hata öncesi tam olarak yazdığı sonuç: {written} (her sonuç ayrı işlemde yazılır; "
                    "yarım kayıt oluşmaz). Tahmin kayıtları değiştirilmedi.")
        except ERRORS as exc:
            LOG.warning("manual_result_settlement_failed", exc_info=True)
            text = (f"NBA sonuç güncellemesi tamamlanamadı: {str(exc)[:120] or type(exc).__name__} "
                    f"({type(exc).__name__}). Tahmin kayıtları değiştirilmedi.")
    await message.reply_text(text)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
