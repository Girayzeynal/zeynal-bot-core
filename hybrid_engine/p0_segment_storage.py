"""Offline P0 segment storage primitive; not wired to a live collector.

Legacy bytes are never moved or rewritten. One append-only, self-verifying
envelope is committed per logical key. All cooperating writers share the
history-root lock. No network, model, or provider-budget dependencies.
"""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import uuid


class StorageRefused(ValueError):
    pass


def sha256(body):
    return hashlib.sha256(body).hexdigest()


def _root(path, create=False):
    p = Path(path).absolute()
    if p.resolve() != p:
        raise StorageRefused("P0_STORAGE_ROOT_SYMLINK")
    if create:
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not p.is_dir() or p.resolve() != p:
        raise StorageRefused("P0_STORAGE_ROOT_INVALID")
    return p


def _key(key):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.\-/]{1,512}", key):
        raise StorageRefused("P0_STORAGE_KEY_INVALID")
    p = PurePosixPath(key)
    if p.is_absolute() or str(p) != key or any(x in (".", "..") for x in p.parts) or not p.parts:
        raise StorageRefused("P0_STORAGE_KEY_INVALID")
    return key


def _read(path, limit):
    # Parents are trusted isolated directories, but reject observed symlinks.
    if path.resolve() != path:
        raise StorageRefused("P0_STORAGE_SYMLINK")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_size > limit:
            raise StorageRefused("P0_STORAGE_READ_LIMIT")
        body = f.read(limit + 1)
        if len(body) > limit:
            raise StorageRefused("P0_STORAGE_READ_LIMIT")
        return body


def _usage(root, cap, file_cap):
    size = count = 0
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        for name in dirs:
            if not stat.S_ISDIR((Path(folder) / name).lstat().st_mode):
                raise StorageRefused("P0_STORAGE_NON_DIRECTORY")
        for name in files:
            s = (Path(folder) / name).lstat()
            if not stat.S_ISREG(s.st_mode):
                raise StorageRefused("P0_STORAGE_NON_REGULAR")
            count += 1
            size += s.st_size
            if size > cap or count > file_cap:
                raise StorageRefused("P0_STORAGE_CAPACITY")
    return size, count


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class SegmentStore:
    def __init__(self, legacy, active, history, *, active_cap, history_cap,
                 active_files=4096, history_files=4096, physical_floor=64*1024*1024,
                 max_record=8*1024*1024):
        roots = [Path(p).absolute() for p in (legacy, active, history)]
        for i, a in enumerate(roots):
            for b in roots[i+1:]:
                if a == b or a in b.parents or b in a.parents:
                    raise StorageRefused("P0_STORAGE_ROOT_OVERLAP")
        for n in (active_cap, history_cap, active_files, history_files, max_record):
            if type(n) is not int or n <= 0:
                raise StorageRefused("P0_STORAGE_POLICY_INVALID")
        if type(physical_floor) is not int or physical_floor < 0:
            raise StorageRefused("P0_STORAGE_POLICY_INVALID")
        self.legacy = _root(roots[0])
        self.active = _root(roots[1], create=True)
        self.history = _root(roots[2], create=True)
        if self.active.stat().st_dev != self.history.stat().st_dev:
            raise StorageRefused("P0_STORAGE_ATOMIC_LINK_DEVICE")
        self.active_cap, self.history_cap = active_cap, history_cap
        self.active_files, self.history_files = active_files, history_files
        self.physical_floor, self.max_record = physical_floor, max_record

    def _path(self, key):
        return self.history / (sha256(_key(key).encode()) + ".json")

    def _legacy(self, key):
        try:
            return _read(self.legacy / _key(key), self.max_record)
        except FileNotFoundError:
            return None

    def read_verified(self, key, expected_sha256):
        if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise StorageRefused("P0_STORAGE_EXPECTED_PIN_REQUIRED")
        key = _key(key)
        old = self._legacy(key)
        try:
            raw = _read(self._path(key), 2*self.max_record + 2048)
        except FileNotFoundError:
            raw = None
        if raw is None:
            body = old
        else:
            try:
                row = json.loads(raw)
                body = base64.b64decode(row["body"], validate=True)
                if (row["format"] != "P0_SEGMENT_V1" or row["key"] != key
                        or row["size"] != len(body) or row["sha256"] != sha256(body)
                        or len(body) > self.max_record):
                    raise ValueError("pin")
            except (ValueError, KeyError, TypeError) as exc:
                raise StorageRefused("P0_STORAGE_MANIFEST_INVALID") from exc
            if old is not None and old != body:
                raise StorageRefused("P0_STORAGE_LEGACY_CONFLICT")
        if body is not None and sha256(body) != expected_sha256:
            raise StorageRefused("P0_STORAGE_CONTENT_CONFLICT")
        return body

    @contextmanager
    def reserve(self, max_incoming):
        """Reserve one encoded record before I/O; hold through publication.

        Callers must separately reserve the existing native request budget.
        A cache hit must be checked first with read_verified().
        """
        if type(max_incoming) is not int or not 0 < max_incoming <= self.max_record:
            raise StorageRefused("P0_STORAGE_RESERVATION_INVALID")
        # Base64 payload plus bounded key and manifest overhead.
        reserved = 4*((max_incoming+2)//3) + 2048
        fd = os.open(self.history / ".writer.lock",
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise StorageRefused("P0_STORAGE_LOCK_INVALID")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StorageRefused("P0_STORAGE_RESERVATION_BUSY") from exc
            a, af = _usage(self.active, self.active_cap, self.active_files)
            h, hf = _usage(self.history, self.history_cap, self.history_files)
            fs = os.statvfs(self.active)
            if (a+reserved > self.active_cap or af+1 > self.active_files
                    or h+reserved > self.history_cap or hf+1 > self.history_files
                    or fs.f_bavail*fs.f_frsize < self.physical_floor+reserved
                    or fs.f_favail < 2):
                raise StorageRefused("NBA_P0_STORAGE_RESERVE_NO_REQUEST")
            ticket = _Reservation(self, max_incoming, reserved)
            try:
                yield ticket
            finally:
                ticket.closed = True


class _Reservation:
    def __init__(self, store, maximum, reserved):
        self.store, self.maximum, self.reserved = store, maximum, reserved
        self.closed = self.used = False

    def publish(self, key, body):
        if self.closed or self.used:
            raise StorageRefused("P0_STORAGE_RESERVATION_SPENT")
        self.used = True
        key = _key(key)
        if not isinstance(body, bytes) or len(body) > self.maximum:
            raise StorageRefused("P0_STORAGE_RESPONSE_TOO_LARGE")
        pin = sha256(body)
        existing = self.store.read_verified(key, pin)
        if existing is not None:
            return pin
        row = dict(format="P0_SEGMENT_V1", key=key, size=len(body),
                   sha256=pin, body=base64.b64encode(body).decode("ascii"))
        encoded = (json.dumps(row, sort_keys=True, separators=(",", ":"))+"\n").encode()
        if len(encoded) > self.reserved:
            raise StorageRefused("P0_STORAGE_RESERVATION_EXCEEDED")
        tmp = self.store.active / (".pending-" + uuid.uuid4().hex)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        # On any failure leave the new temporary file in place, counted on
        # the next scan. Never delete existing or uncommitted evidence.
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, self.store._path(key), follow_symlinks=False)
        except FileExistsError as exc:
            raise StorageRefused("P0_STORAGE_CONCURRENT_PUBLISH") from exc
        _sync_dir(self.store.history)
        # Only the private temporary alias created by this operation is
        # removed; the exact inode remains in the immutable segment.
        tmp.unlink()
        _sync_dir(self.store.active)
        return pin
