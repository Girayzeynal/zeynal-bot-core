"""Offline P0 segment storage primitive; not wired to a live collector.

Legacy bytes are never moved or rewritten. One append-only, self-verifying
envelope is committed per logical key. All cooperating writers share the
history-root lock. No network, model, or provider-budget dependencies.
"""
import base64
import ctypes
import errno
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
        _insert_bytes(self.store._path(key), encoded, self.store.active)
        return pin


# Native compatibility generation for existing P0 readers. The original
# SegmentStore is retained for envelope-only clients. Native readers require
# byte-identical JSON/PDF names; this adapter uses the same atomic no-replace
# publication and digest contract without re-encoding those files.
import threading

NATIVE_CAP = 256*1024*1024
NATIVE_FILE_CAP = 4096
NATIVE_REQUEST_RESERVE = 32*1024*1024
ROSTER_REQUEST_RESERVE = 100*1024*1024
_CONTROL = ".nba-p0-cycle.lock"


def _native_inventory(root):
    rows = {}
    def fail(error):
        raise error
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        for name in dirs:
            if not stat.S_ISDIR((Path(folder)/name).lstat().st_mode):
                raise StorageRefused("P0_STORAGE_NON_DIRECTORY")
        for name in files:
            path = Path(folder)/name
            s = path.lstat()
            if not stat.S_ISREG(s.st_mode):
                raise StorageRefused("P0_STORAGE_NON_REGULAR")
            key = _key(path.relative_to(root).as_posix())
            if key == _CONTROL:
                if s.st_size > 32:
                    raise StorageRefused("P0_STORAGE_CONTROL_INVALID")
                continue
            rows[key] = s.st_size
            if len(rows) > NATIVE_FILE_CAP:
                raise StorageRefused("P0_STORAGE_NATIVE_SCAN_LIMIT")
    return rows


def _stream_pin(path, output=None):
    if path.resolve() != path:
        raise StorageRefused("P0_STORAGE_SYMLINK")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    h = hashlib.sha256()
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise StorageRefused("P0_STORAGE_NON_REGULAR")
        size = 0
        while True:
            chunk = f.read(1024*1024)
            if not chunk:
                break
            size += len(chunk)
            if size > before.st_size:
                raise StorageRefused("P0_STORAGE_SNAPSHOT_CHANGED")
            h.update(chunk)
            if output is not None:
                output.write(chunk)
        after = os.fstat(f.fileno())
        if (size != before.st_size or
                (before.st_size,before.st_mtime_ns,before.st_ino) !=
                (after.st_size,after.st_mtime_ns,after.st_ino)):
            raise StorageRefused("P0_STORAGE_SNAPSHOT_CHANGED")
    return dict(size=size, sha256=h.hexdigest())


def _rename_noreplace(source, target):
    """Atomic Linux rename with destination exclusion enforced by the kernel.

    Absolute paths avoid dirfd-relative path traversal in PRoot. Never fall
    back to os.replace, a check-then-rename race, hard-link emulation, or a
    copy that exposes a partially written target. Unsupported platforms,
    including a PRoot runtime that cannot relay renameat2, fail closed.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise StorageRefused("P0_STORAGE_NOREPLACE_UNSUPPORTED")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise StorageRefused("P0_STORAGE_CONCURRENT_PUBLISH")
        if code in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EXDEV):
            raise StorageRefused("P0_STORAGE_NOREPLACE_UNSUPPORTED") from OSError(code, os.strerror(code))
        raise OSError(code, os.strerror(code), str(target))


def _insert_bytes(path, body, staging):
    """Publish new bytes atomically without creating hard-link aliases.

    Failure preserves the staging evidence; no unlink, chmod or cleanup of
    existing archives is ever performed by the runtime publisher.
    """
    tmp = staging/(".pending-"+uuid.uuid4().hex)
    fd = os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as f:
        f.write(body); f.flush(); os.fsync(f.fileno())
    _rename_noreplace(tmp,path)
    _sync_dir(path.parent)
    _sync_dir(staging)
    # A virtual filesystem must actually consume the source directory entry
    # and publish the exact bytes. Refuse questionable emulation results.
    try:
        tmp.lstat()
    except FileNotFoundError:
        pass
    else:
        raise StorageRefused("P0_STORAGE_RENAME_SOURCE_REMAINS")
    if _read(path,max(len(body),1)) != body:
        raise StorageRefused("P0_STORAGE_PUBLICATION_PIN")


def _json_bytes(value):
    return (json.dumps(value,sort_keys=True,allow_nan=False,separators=(",",":"))+"\n").encode()


class NativeP0Archive:
    """Explicit isolated research workspace, NOT an in-place migration.

    Provision only from a quiescent snapshot, never a concurrent staging writer.
    A sealed native copy preserves the old readers' layout. The baseline is
    outside the incremental 256 MiB allowance. All native writers must use
    cycle(); other runtime writers are not admitted to this research workspace.
    A crash with an unsealed file fails closed on reopen; bytes remain intact.
    """
    @classmethod
    def create(cls, legacy, workspace, *, active_cap=NATIVE_CAP,
               history_cap=NATIVE_CAP, physical_floor=64*1024*1024):
        legacy=_root(legacy)
        workspace=Path(workspace).absolute()
        if (workspace.resolve()!=workspace or workspace==legacy or
                workspace in legacy.parents or legacy in workspace.parents or
                workspace==Path("/data") or Path("/data") in workspace.parents):
            raise StorageRefused("P0_STORAGE_ROOT_OVERLAP")
        if any(type(v) is not int or not 0<v<=NATIVE_CAP for v in (active_cap,history_cap)):
            raise StorageRefused("P0_STORAGE_POLICY_INVALID")
        if type(physical_floor) is not int or physical_floor<0:
            raise StorageRefused("P0_STORAGE_POLICY_INVALID")
        sizes=_native_inventory(legacy)
        control=legacy/_CONTROL
        try:control_before=_read(control,32)
        except FileNotFoundError:control_before=None
        if sum(sizes.values())>1024*1024*1024:
            raise StorageRefused("P0_STORAGE_LEGACY_COPY_LIMIT")
        if not workspace.parent.is_dir():
            raise StorageRefused("P0_STORAGE_WORKSPACE_PARENT")
        fs=os.statvfs(workspace.parent)
        if fs.f_bavail*fs.f_frsize < sum(sizes.values())+physical_floor+1024*1024 or fs.f_favail < len(sizes)+12:
            raise StorageRefused("P0_STORAGE_SNAPSHOT_PHYSICAL_RESERVE")
        # Existing directories are never repurposed or cleaned.
        workspace.mkdir(mode=0o700,exist_ok=False)
        native=workspace/"native"; native.mkdir(mode=0o700)
        active=workspace/"active"; active.mkdir(mode=0o700)
        segments=workspace/"segments"; segments.mkdir(mode=0o700)
        (native/"receipts").mkdir(mode=0o700)
        (native/"roster").mkdir(mode=0o700)
        rows={}
        for key,size in sorted(sizes.items()):
            dst=native/key
            dst.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with dst.open("xb") as f:
                row=_stream_pin(legacy/key,f)
                f.flush(); os.fsync(f.fileno())
            if row["size"]!=size or _stream_pin(dst)!=row:
                raise StorageRefused("P0_STORAGE_COPY_PIN")
            dst.chmod(0o400)
            rows[key]=row
        if _native_inventory(legacy)!=sizes or any(_stream_pin(legacy/k)!=v for k,v in rows.items()):
            raise StorageRefused("P0_STORAGE_SNAPSHOT_CHANGED")
        try:value=_read(control,32)
        except FileNotFoundError:value=None
        if value!=control_before:raise StorageRefused('P0_STORAGE_SNAPSHOT_CHANGED')
        if value is not None:
            if value.strip() and not value.strip().isdigit():
                raise StorageRefused("P0_STORAGE_CONTROL_INVALID")
            _insert_bytes(native/_CONTROL,value,active)
        # The legacy cooldown is copied unchanged, not reset or extended.
        manifest=dict(format="P0_NATIVE_BASELINE_V1",files=rows,active_cap=active_cap,
                      history_cap=history_cap,physical_floor=physical_floor,
                      legacy_root=str(legacy),legacy_control_sha256=None if value is None else sha256(value))
        body=_json_bytes(manifest)
        _insert_bytes(workspace/"baseline.json",body,active)
        return cls(workspace,sha256(body))

    def __init__(self, workspace, baseline_sha256):
        self.workspace=_root(workspace)
        self.root=_root(self.workspace/"native")
        self.active=_root(self.workspace/"active")
        self.segments=_root(self.workspace/"segments")
        if len({p.stat().st_dev for p in (self.root,self.active,self.segments)})!=1:
            raise StorageRefused("P0_STORAGE_ATOMIC_LINK_DEVICE")
        body=_read(self.workspace/"baseline.json",2*1024*1024)
        if sha256(body)!=baseline_sha256:
            raise StorageRefused("P0_STORAGE_BASELINE_PIN")
        row=json.loads(body)
        if row["format"]!="P0_NATIVE_BASELINE_V1":
            raise StorageRefused("P0_STORAGE_BASELINE_FORMAT")
        self.baseline_sha256=baseline_sha256
        self.baseline=row["files"]
        self.legacy_root=row.get("legacy_root")
        self.legacy_control_sha256=row.get("legacy_control_sha256")
        self.active_cap=row["active_cap"]; self.history_cap=row["history_cap"]
        self.physical_floor=row["physical_floor"]
        if (any(type(v) is not int or not 0<v<=NATIVE_CAP for v in (self.active_cap,self.history_cap))
                or type(self.physical_floor) is not int or self.physical_floor<0
                or not isinstance(self.baseline,dict) or len(self.baseline)>NATIVE_FILE_CAP):
            raise StorageRefused('P0_STORAGE_POLICY_INVALID')
        self._owner=None
        self._sealed=None
        self._published=None

    def verify_legacy(self, legacy):
        """Admission only: original path, file bytes and original cooldown pin."""
        legacy=_root(legacy)
        if str(legacy)!=self.legacy_root:
            raise StorageRefused("P0_SEGMENT_LEGACY_BINDING")
        sizes=_native_inventory(legacy)
        if set(sizes)!=set(self.baseline) or any(sizes[k]!=v["size"] for k,v in self.baseline.items()):
            raise StorageRefused("P0_SEGMENT_LEGACY_CHANGED")
        if any(_stream_pin(legacy/k)!=v for k,v in self.baseline.items()):
            raise StorageRefused("P0_SEGMENT_LEGACY_CHANGED")
        try:control=_read(legacy/_CONTROL,32)
        except FileNotFoundError:control=None
        if (None if control is None else sha256(control))!=self.legacy_control_sha256:
            raise StorageRefused("P0_SEGMENT_LEGACY_COOLDOWN_CHANGED")
        if _native_inventory(legacy)!=sizes:
            raise StorageRefused("P0_SEGMENT_LEGACY_CHANGED")

    def _assert_owner(self):
        if self._owner!=(os.getpid(),threading.get_ident()):
            raise StorageRefused("P0_STORAGE_CYCLE_RESERVATION_REQUIRED")

    def _load_sealed(self):
        rows=dict(self.baseline); by_generation={}
        for index,path in enumerate(self.segments.iterdir()):
            if index>=NATIVE_FILE_CAP:raise StorageRefused('P0_STORAGE_SEGMENT_SCAN_LIMIT')
            body=_read(path,2*1024*1024)
            pin=sha256(body); r=json.loads(body)
            if (path.name!="segment-"+pin+".json" or r["format"]!="P0_NATIVE_SEGMENT_V1"
                    or r["baseline"]!=self.baseline_sha256 or type(r["generation"]) is not int
                    or r["generation"] in by_generation):
                raise StorageRefused("P0_STORAGE_SEGMENT_PIN")
            by_generation[r["generation"]]=(pin,r)
        previous=self.baseline_sha256
        for generation in range(1,len(by_generation)+1):
            if generation not in by_generation:
                raise StorageRefused("P0_STORAGE_SEGMENT_CHAIN")
            pin,r=by_generation[generation]
            if r["previous"]!=previous or set(rows)&set(r["files"]):
                raise StorageRefused("P0_STORAGE_SEGMENT_CHAIN")
            rows.update(r["files"]);previous=pin
        return rows,previous,len(by_generation)

    def _verify(self, rows, *, exact):
        sizes=_native_inventory(self.root)
        if not set(rows)<=set(sizes) or (exact and set(rows)!=set(sizes)):
            raise StorageRefused("P0_STORAGE_UNSEALED_OR_MISSING_NATIVE")
        for key,row in rows.items():
            if _key(key)!=key or sizes[key]!=row["size"] or _stream_pin(self.root/key)!=row:
                raise StorageRefused("P0_STORAGE_NATIVE_PIN")
        return sizes

    @contextmanager
    def cycle(self):
        fd=os.open(self.workspace/".storage-cycle.lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        with os.fdopen(fd,"r+b") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise StorageRefused("P0_STORAGE_LOCK_INVALID")
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StorageRefused("P0_STORAGE_RESERVATION_BUSY") from exc
            rows,previous,generation=self._load_sealed()
            self._verify(rows,exact=True)
            self._owner=(os.getpid(),threading.get_ident());self._sealed=rows;self._published={}
            try:
                yield self
                sizes=self._verify(rows,exact=False)
                additions={k:_stream_pin(self.root/k) for k in sorted(set(sizes)-set(rows))}
                if additions!=self._published:
                    raise StorageRefused('P0_STORAGE_UNTRACKED_NATIVE_WRITE')
                if additions:
                    segment=dict(format="P0_NATIVE_SEGMENT_V1",baseline=self.baseline_sha256,
                                 previous=previous,generation=generation+1,files=additions)
                    body=_json_bytes(segment)
                    self.check_room(len(body),files=0,metadata=True)
                    _insert_bytes(self.segments/("segment-"+sha256(body)+".json"),body,self.active)
            finally:
                self._owner=None;self._sealed=None;self._published=None

    def usage(self):
        self._assert_owner()
        sizes=_native_inventory(self.root)
        if not set(self._sealed)<=set(sizes) or any(sizes[k]!=v["size"] for k,v in self._sealed.items()):
            raise StorageRefused("P0_STORAGE_NATIVE_SIZE")
        # Only the verified legacy baseline is exempt from incremental quota.
        new=sum(v for k,v in sizes.items() if k not in self.baseline)
        metadata,segments=_usage(self.segments,self.history_cap,NATIVE_FILE_CAP)
        active,af=_usage(self.active,self.active_cap,NATIVE_FILE_CAP)
        return new+metadata,len(sizes),active,af,segments

    def check_room(self, incoming, *, files=1, metadata=False):
        self._assert_owner()
        if type(incoming) is not int or incoming<0 or type(files) is not int or files<0:
            raise StorageRefused("P0_STORAGE_RESERVATION_INVALID")
        new,n,active,af,segments=self.usage()
        # Reserve manifest space for at most a bounded native scan.
        overhead=0 if metadata else 1024*1024
        fs=os.statvfs(self.active)
        if (new+incoming+overhead>self.history_cap or active+incoming+overhead>self.active_cap
                or n+files>NATIVE_FILE_CAP-1 or af+1>NATIVE_FILE_CAP
                or segments+1>NATIVE_FILE_CAP
                or fs.f_bavail*fs.f_frsize<self.physical_floor+incoming+overhead
                or fs.f_favail<files+3):
            raise StorageRefused("NBA_P0_STORAGE_RESERVE_NO_REQUEST")

    def publish_native(self,path,body):
        self._assert_owner()
        path=Path(path).absolute()
        if self.root not in path.parents or path.resolve()!=path or path==self.root/_CONTROL:
            raise StorageRefused("P0_STORAGE_NATIVE_PATH")
        try:
            old=_read(path,max(len(body),1))
        except FileNotFoundError:
            old=None
        if old is not None:
            if old!=body:raise StorageRefused("P0_STORAGE_CONTENT_CONFLICT")
            return
        self.check_room(len(body))
        _insert_bytes(path,body,self.active)
        self._published[path.relative_to(self.root).as_posix()]=dict(size=len(body),sha256=sha256(body))

    def publish_json(self,path,value):
        self.publish_native(path,(json.dumps(value,sort_keys=True,allow_nan=False)+'\n').encode())
