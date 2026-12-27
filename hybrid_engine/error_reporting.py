"""Production error handling: coded user messages, throttled class-only logs, seal vs delivery.

Raw exception text is never logged or sent, because it can carry URLs, keys or user data. The
only text taken from an exception is a code that matches a strict UPPER_SNAKE pattern; anything
else is reported by its class name.
"""
import logging
import re
import threading
import time
from collections import Counter

ERROR_WINDOW_SECONDS = 60
_CODE = re.compile(r"[A-Z][A-Z0-9_]{2,79}")
_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,59}")
logger = logging.getLogger("zeynal-core.errors")

SEAL_TEXT = {
    "NEW": "Tahmin mühürlendi ve arşivde.",
    "EXISTING": "Tahmin arşivde zaten mevcut.",
    "ARCHIVE_REPLAY": "Arşiv kaydı okundu.",
    "NONE": "Tahmin kaydedilmedi.",
    "UNVERIFIED": "Arşiv durumu doğrulanamadı.",
    "NOT_ATTEMPTED": "Analiz başlatılmadı.",
}


def error_code(exc, prefix="HANDLER"):
    """Safe code for an exception: its own UPPER_SNAKE message, else PREFIX_ClassName."""
    if isinstance(exc, (ValueError, RuntimeError)) and exc.args and type(exc.args[0]) is str \
            and _CODE.fullmatch(exc.args[0]):
        return exc.args[0]
    name = type(exc).__name__
    return prefix + "_" + (name if _CLASS.fullmatch(name) else "UNKNOWN")


def seal_result(report):
    """What happened to the forecast record, independent of Telegram delivery."""
    status = report.get("status") if isinstance(report, dict) else None
    if status == "ANALYSIS_OK":
        if report.get("new_record") is True:
            return "NEW"
        if report.get("new_record") is False:
            return "EXISTING"
        return "UNVERIFIED"
    if status == "NBA_ARCHIVE_REPLAY_OK":
        return "ARCHIVE_REPLAY"
    if status == "ABSTAIN":
        return "NONE"
    return "UNVERIFIED"


class ErrorThrottle:
    """At most one event per key per window; counts what was suppressed."""

    def __init__(self, window=ERROR_WINDOW_SECONDS, clock=time.monotonic):
        self.window = window
        self.clock = clock
        self._last = {}
        self._suppressed = Counter()
        self._lock = threading.Lock()

    def allow(self, key):
        """(allowed, suppressed_since_last_allowed)."""
        with self._lock:
            now = self.clock()
            last = self._last.get(key)
            if last is None or now - last >= self.window:
                self._last[key] = now
                return True, self._suppressed.pop(key, 0)
            self._suppressed[key] += 1
            return False, 0


def record_outcome(bot_data, league, *, seal, delivery, code=None, secondary=None):
    """Last analysis outcome per league: the seal and the Telegram delivery are kept apart."""
    entry = dict(seal_result=seal, delivery_result=delivery, observed_at_utc=int(time.time()),
                 scope="PROCESS_MEMORY_RESETS_ON_RESTART")
    if code:
        entry["delivery_code"] = code
    if secondary:
        entry["secondary_code"] = secondary
    bot_data.setdefault("last_analysis_outcome", {})[str(league).upper()] = entry
    return entry


async def report_delivery_failure(update, bot_data, league, report, exc, throttle):
    """After a failed reply: record both results, tell the user once per window, never re-raise."""
    code = error_code(exc, "TELEGRAM_DELIVERY")
    seal = seal_result(report)
    allowed, suppressed = throttle.allow(("log", code))
    if allowed:
        logger.error("Telegram delivery failed: %s (seal %s, %d similar suppressed)", code, seal, suppressed)
    secondary = None
    message = getattr(update, "effective_message", None)
    chat = getattr(getattr(update, "effective_chat", None), "id", None)
    if message is not None and throttle.allow(("reply", chat, code))[0]:
        try:
            await message.reply_text(SEAL_TEXT.get(seal, SEAL_TEXT["UNVERIFIED"]) +
                                     " Telegram yanıtı tamamlanamadı. Kod: " + code,
                                     disable_web_page_preview=True)
        except Exception as second:  # the notice itself failed: record it, never loop
            secondary = error_code(second, "TELEGRAM_ERROR_REPLY")
            logger.error("Telegram error notice failed: %s", secondary)
    return record_outcome(bot_data, league, seal=seal, delivery="FAILED", code=code, secondary=secondary)


class ProductionErrorHandler:
    """PTB error handler for uncaught handler errors (callbacks, other commands)."""

    def __init__(self, guard=None, throttle=None):
        self.guard = guard
        self.throttle = throttle or ErrorThrottle()

    async def __call__(self, update, context):
        code = error_code(getattr(context, "error", None))
        bot_data = getattr(getattr(context, "application", None), "bot_data", None)
        allowed, suppressed = self.throttle.allow(("log", code))
        if allowed:
            logger.error("Handler error: %s (%d similar suppressed)", code, suppressed)
        entry = dict(code=code, observed_at_utc=int(time.time()), scope="PROCESS_MEMORY_RESETS_ON_RESTART")
        message = getattr(update, "effective_message", None)
        chat = getattr(getattr(update, "effective_chat", None), "id", None)
        # Only an update the access guard admits may receive a reply.
        authorized = self.guard is not None and self.guard.allowed(update)
        if message is not None and authorized and self.throttle.allow(("reply", chat, code))[0]:
            try:
                await message.reply_text("İşlem tamamlanamadı. Kod: " + code, disable_web_page_preview=True)
            except Exception as second:
                entry["secondary_code"] = error_code(second, "TELEGRAM_ERROR_REPLY")
                logger.error("Telegram error notice failed: %s", entry["secondary_code"])
        if isinstance(bot_data, dict):
            bot_data["last_handler_error"] = entry
        return entry


def install(app, guard):
    handler = ProductionErrorHandler(guard)
    app.add_error_handler(handler.__call__)   # bound coroutine function
    app.bot_data["error_throttle"] = handler.throttle
    return handler
