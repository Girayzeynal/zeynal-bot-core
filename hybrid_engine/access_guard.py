"""Production access guard: every Telegram update must come from an allowed user in an allowed chat.

Installed only by the production entry point (main.main_async), never by build_app, so the
isolated test bot and the local runtime harnesses that reuse build_app keep their own guards.

Fail-closed: a missing, empty or malformed list rejects every update. Raw Telegram identifiers
are never logged; rejections are logged at most once per reason per interval, as a short hash.
"""
import hashlib
import logging
import os
import re
import threading
import time
from collections import Counter

USERS_ENV = "ZEYNAL_ALLOWED_USER_IDS"
CHATS_ENV = "ZEYNAL_ALLOWED_CHAT_IDS"
GROUP = -100                       # before every production handler (UI callbacks run at -40)
LOG_INTERVAL_SECONDS = 60
STATUS_ACTIVE = "ACTIVE"
STATUS_FAIL_CLOSED = "FAIL_CLOSED_MISSING_OR_INVALID_LIST"

_ID = re.compile(r"-?[1-9][0-9]{0,19}")
logger = logging.getLogger("zeynal-core.access")


def parse_ids(raw):
    """Comma-separated Telegram ids -> frozenset of ints; None when missing, empty or malformed.

    One malformed entry invalidates the whole list: a partly parsed list is never used.
    """
    if type(raw) is not str:
        return None
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not _ID.fullmatch(part) for part in parts):
        return None
    return frozenset(int(part) for part in parts)


class AccessPolicy:
    def __init__(self, users, chats):
        self.users = users if users else None
        self.chats = chats if chats else None
        self.status = STATUS_ACTIVE if self.users and self.chats else STATUS_FAIL_CLOSED

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        return cls(parse_ids(env.get(USERS_ENV)), parse_ids(env.get(CHATS_ENV)))

    def decide(self, update):
        """None when allowed, otherwise the rejection reason. Both user and chat must be allowed."""
        if self.users is None or self.chats is None:
            return "ACCESS_LIST_UNAVAILABLE"
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        user_id = getattr(user, "id", None)
        chat_id = getattr(chat, "id", None)
        # Updates without a sender or a chat (channel posts, inline queries, polls...) cannot be
        # attributed to an allowed person in an allowed chat, so they are always rejected.
        if type(user_id) is not int or type(chat_id) is not int:
            return "ACCESS_IDENTITY_MISSING"
        if user_id not in self.users:
            return "ACCESS_USER_NOT_ALLOWED"
        if chat_id not in self.chats:
            return "ACCESS_CHAT_NOT_ALLOWED"
        return None

    def summary(self):
        return dict(status=self.status,
                    allowed_user_count=len(self.users or ()),
                    allowed_chat_count=len(self.chats or ()))


def _fingerprint(update):
    user = getattr(getattr(update, "effective_user", None), "id", None)
    chat = getattr(getattr(update, "effective_chat", None), "id", None)
    return hashlib.sha256(f"{user}:{chat}".encode()).hexdigest()[:10]


class AccessGuard:
    """PTB TypeHandler callback: returns for allowed updates, raises the stop exception otherwise."""

    def __init__(self, policy, stop_exception, *, clock=time.monotonic):
        self.policy = policy
        self.stop_exception = stop_exception
        self.clock = clock
        self.rejected = Counter()
        self._logged_at = {}
        self._suppressed = Counter()
        self._lock = threading.Lock()

    def check(self, update):
        reason = self.policy.decide(update)
        if reason is None:
            return None
        with self._lock:
            self.rejected[reason] += 1
            now = self.clock()
            last = self._logged_at.get(reason)
            if last is None or now - last >= LOG_INTERVAL_SECONDS:
                suppressed = self._suppressed.pop(reason, 0)
                self._logged_at[reason] = now
                log = True
            else:
                self._suppressed[reason] += 1
                log = False
        if log:
            logger.warning("Access rejected: %s (id hash %s, %d similar suppressed)",
                           reason, _fingerprint(update), suppressed)
        return reason

    async def __call__(self, update, context):
        if self.check(update) is not None:
            raise self.stop_exception

    def allowed(self, update):
        return self.policy.decide(update) is None

    def summary(self):
        with self._lock:
            rejected = dict(self.rejected)
        return dict(self.policy.summary(), rejected_since_start=rejected,
                    scope="PROCESS_MEMORY_RESETS_ON_RESTART")


def install(app, environ=None):
    """Register the guard before every production handler; returns it for the error handler."""
    from telegram import Update
    from telegram.ext import ApplicationHandlerStop, TypeHandler
    guard = AccessGuard(AccessPolicy.from_env(environ), ApplicationHandlerStop)
    app.add_handler(TypeHandler(Update, guard.__call__), group=GROUP)   # bound coroutine function
    app.bot_data["access_guard"] = guard
    if guard.policy.status != STATUS_ACTIVE:
        logger.warning("ACCESS_GUARD_FAIL_CLOSED: %s or %s missing or invalid; every update is rejected",
                       USERS_ENV, CHATS_ENV)
    return guard
