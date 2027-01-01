"""Faz 2.1: owner alerts and a polling watchdog (no external data calls, no model or archive access).

Alerts go only to the owner's private chat: an id present in both ZEYNAL_ALLOWED_USER_IDS and
ZEYNAL_ALLOWED_CHAT_IDS. Group chats never receive alerts. Every alert is also written as one
structured log line first, so a trace remains when Telegram itself is unreachable.
"""
import asyncio
from collections import deque
from datetime import datetime
import json
import logging
import os
import time
from zoneinfo import ZoneInfo

from hybrid_engine.access_guard import AccessPolicy

logger = logging.getLogger("zeynal-core.ops")
IST = ZoneInfo("Europe/Istanbul")
CHECK_SECONDS = 60
SEND_TIMEOUT_SECONDS = 10
THROTTLE_SECONDS = 3600            # one Telegram message per code per hour; logs are never throttled

MESSAGES = {
    "BOT_STARTED": "Zeynal başlatıldı · release {release}",
    "POLLING_STOPPED": "Zeynal uyarısı: Telegram dinleme döngüsü durdu (süreç ayakta). Komutlar yanıtlanmayabilir.",
    "POLLING_RECOVERED": "Zeynal: Telegram dinleme döngüsü yeniden çalışıyor.",
    "POLLING_CONFLICT": ("Zeynal uyarısı: aynı Telegram botunu dinleyen ikinci bir kopya var ({detail} çakışma / 5 dk). "
                         "Komutlara eski sürüm cevap verebilir; Fly'daki makineleri kontrol edin."),
    "RESULT_POLL_FAILED": "Zeynal uyarısı: doğrulanmış sonuç yoklaması başarısız ({detail}).",
    "RESULT_POLL_TASK_ENDED": "Zeynal uyarısı: doğrulanmış sonuç yoklama görevi beklenmedik biçimde sona erdi.",
}


# A second process on the same token makes Telegram end one of the two getUpdates calls with HTTP 409
# (telegram.error.Conflict); the updater keeps "running", so polling_alive cannot see it. A single
# conflict can happen while a release replaces the old one; CONFLICT_LIMIT within the window cannot.
CONFLICT_WINDOW_SECONDS = 300
CONFLICT_LIMIT = 3


class PollingErrors:
    """Updater error callback: class names only in the log (no URL, no token), conflicts counted."""

    def __init__(self, clock=time.monotonic):
        self._clock, self._conflicts = clock, deque(maxlen=100)

    def __call__(self, error):
        name = type(error).__name__
        if name == "Conflict":
            self._conflicts.append(self._clock())
        logger.error(json.dumps(dict(event="polling_error", error_type=name), sort_keys=True))

    def recent_conflicts(self):
        since = self._clock() - CONFLICT_WINDOW_SECONDS
        return sum(1 for at in self._conflicts if at >= since)


def owner_chats(environ=None):
    """Private owner chats: ids allowed both as a user and as a chat (positive ids only)."""
    policy = AccessPolicy.from_env(environ)
    if policy.users is None or policy.chats is None:
        return frozenset()
    return frozenset(i for i in policy.users & policy.chats if i > 0)


def _release(environ=None):
    env = os.environ if environ is None else environ
    sha = env.get("ZEYNAL_RELEASE_SHA") or "UNKNOWN"
    return sha[:8] if sha != "UNKNOWN" else sha


class OpsAlerts:
    def __init__(self, bot, chats, *, release="UNKNOWN", clock=time.monotonic, wall=time.time):
        self.bot, self.chats, self.release = bot, frozenset(chats), release
        self._clock, self._wall = clock, wall
        self._last_sent = {}
        self.sent, self.suppressed, self.failed = 0, 0, 0

    async def alert(self, code, **detail):
        text = MESSAGES[code].format(release=self.release, **detail)
        now = self._wall()
        logger.warning(json.dumps(dict(event="ops_alert", code=code, release=self.release, utc=int(now),
                                       recipients=len(self.chats)), sort_keys=True))
        if not self.chats:
            return "NO_OWNER_CHAT"
        last = self._last_sent.get(code)
        if last is not None and self._clock() - last < THROTTLE_SECONDS:
            self.suppressed += 1
            return "THROTTLED"
        self._last_sent[code] = self._clock()
        stamp = datetime.fromtimestamp(now, IST).strftime("%d.%m.%Y %H:%M TSİ")
        outcome = "SENT"
        for chat in sorted(self.chats):
            try:
                await asyncio.wait_for(self.bot.send_message(chat_id=chat, text=f"{text}\n{stamp}",
                                                             disable_web_page_preview=True),
                                       timeout=SEND_TIMEOUT_SECONDS)
                self.sent += 1
            except Exception as exc:               # an alert failure never raises into the bot
                self.failed += 1
                outcome = "SEND_FAILED"
                logger.error(json.dumps(dict(event="ops_alert_send_failed", code=code,
                                             error_type=type(exc).__name__), sort_keys=True))
        return outcome


def polling_alive(app):
    updater = getattr(app, "updater", None)
    return bool(getattr(app, "running", False) and updater is not None and getattr(updater, "running", False))


async def watchdog_step(app, alerts, state, result_task=None):
    """One check; ``state`` keeps the previous observation between calls."""
    alive = polling_alive(app)
    if state.get("alive", True) and not alive:
        await alerts.alert("POLLING_STOPPED")
    elif not state.get("alive", True) and alive:
        await alerts.alert("POLLING_RECOVERED")
    state["alive"] = alive
    errors = app.bot_data.get("polling_errors") if isinstance(getattr(app, "bot_data", None), dict) else None
    conflicts = errors.recent_conflicts() if isinstance(errors, PollingErrors) else 0
    if conflicts >= CONFLICT_LIMIT:
        await alerts.alert("POLLING_CONFLICT", detail=conflicts)          # at most one message per hour
    poll = app.bot_data.get("last_verified_result_poll") if isinstance(getattr(app, "bot_data", None), dict) else None
    if isinstance(poll, dict) and poll.get("status") == "FAILED" and poll.get("completed_at_utc") != state.get("poll_seen"):
        state["poll_seen"] = poll.get("completed_at_utc")
        await alerts.alert("RESULT_POLL_FAILED", detail=str(poll.get("error_type") or "UNKNOWN")[:160])
    if result_task is not None and result_task.done() and not result_task.cancelled() and not state.get("task_reported"):
        state["task_reported"] = True
        await alerts.alert("RESULT_POLL_TASK_ENDED")


async def watchdog(app, alerts, result_task=None, *, interval=CHECK_SECONDS):
    state = {}
    while True:
        await asyncio.sleep(interval)
        try:
            await watchdog_step(app, alerts, state, result_task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                   # the watchdog never stops the bot
            logger.error(json.dumps(dict(event="ops_watchdog_error", error_type=type(exc).__name__), sort_keys=True))


async def start(app, result_task=None, environ=None):
    """Startup notice, then the watchdog task (cancel it on shutdown)."""
    alerts = OpsAlerts(app.bot, owner_chats(environ), release=_release(environ))
    app.bot_data["ops_alerts"] = alerts
    await alerts.alert("BOT_STARTED")
    return asyncio.create_task(watchdog(app, alerts, result_task), name="ops-watchdog")
