"""Private derived A3 index. Never writes into a source archive.

Metadata reuse is not a fresh content audit. A cold scan remains available.
Only the trusted local UID may write the cache; its checksum detects accidental
damage, not a malicious writer with the same UID. All misses use the original
canonical SHA and validation functions.
"""
import errno
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat

SCHEMA = "A3_INCREMENTAL_INDEX_V1"
MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 16384
MAX_CACHED_PAYLOAD = 1024 * 1024
INACCESSIBLE_ERRNOS = {errno.EPERM, errno.EACCES, errno.ENOENT}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_stamp(info):
    return dict(size=info.st_size, mtime_ns=info.st_mtime_ns,
                ctime_ns=info.st_ctime_ns, dev=info.st_dev, ino=info.st_ino,
                mode=info.st_mode, uid=info.st_uid, gid=info.st_gid)


def private_directory(directory, root):
    root = Path(root).absolute()
    directory = Path(directory).absolute()
    if directory == root or root in directory.parents or directory in root.parents:
        raise ValueError("A3_INDEX_MUST_BE_OUTSIDE_ARCHIVE")
    if directory.resolve() != directory:
        raise ValueError("A3_INDEX_SYMLINK_REFUSED")
    directory.mkdir(mode=0o700, parents=False, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("A3_INDEX_PRIVATE_DIRECTORY_REQUIRED")
    return directory


def validator_pin():
    # A changed validator invalidates the derived proof, not the source data.
    base = Path(__file__).resolve().parent.parent
    files = ("hybrid_engine/paired_incremental_index.py",
             "hybrid_engine/paired_archive_audit.py",
             "hybrid_engine/current_assessment.py",
             "hybrid_engine/assessment_storage.py",
             "hybrid_engine/adaptive_research.py",
             "hybrid_engine/europe_premium_ui.py",
             "hybrid_engine/forward_validation.py",
             "hybrid_engine/data.py", "core/team_identity.py")
    return digest([(name, hashlib.sha256((base / name).read_bytes()).hexdigest())
                   for name in files])


class ProtocolIndex:
    """One independently replaceable shard per protocol directory."""
    def __init__(self, directory, root, folder, validator):
        self.root = Path(root).absolute()
        self.folder = Path(folder).absolute()
        self.directory = private_directory(directory, self.root)
        if self.folder.resolve() != self.folder or self.root not in self.folder.parents:
            raise ValueError("A3_INDEX_PROTOCOL_PATH")
        self.identity = dict(root=str(self.root), protocol=str(self.folder.relative_to(self.root)),
                             schema=SCHEMA, validator=validator)
        self.path = self.directory / (digest([str(self.root), self.identity["protocol"]]) + ".json")
        self.entries = {}
        self.stats = dict(hits=0, verified=0, new=0, changed=0, uncached=0,
                          inaccessible=0, invalidated=0, saved=False, limit=None)
        self.dirty = False
        self._load()

    def _load(self):
        try:
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > MAX_INDEX_BYTES):
                raise ValueError("A3_INDEX_SHARD_REFUSED")
            with self.path.open("rb") as stream:
                raw = stream.read(MAX_INDEX_BYTES + 1)
            if len(raw) > MAX_INDEX_BYTES:
                raise ValueError("A3_INDEX_BYTES_LIMIT")
            wrapper = json.loads(raw)
            body = wrapper["payload"]
            if (digest(body) != wrapper["sha256"] or body["identity"] != self.identity
                    or not isinstance(body["entries"], dict) or len(body["entries"]) > MAX_ENTRIES):
                raise ValueError("A3_INDEX_INVALIDATED")
            self.entries = body["entries"]
        except FileNotFoundError:
            return
        except (ValueError, TypeError, KeyError, OSError):
            self.stats["invalidated"] += 1
            self.entries = {}
            self.dirty = True

    def read(self, path, *, purpose, maximum, expected, validate, retain=True):
        """validate(raw) returns (canonical SHA, decoded value).

        Reuse requires matching path, validator, purpose, expected pin and
        all file metadata. Open/fstat on hits still checks access and identity.
        A verification-only proof carries no large payload.
        """
        path = Path(path).absolute()
        if self.folder not in path.parents or path.resolve() != path:
            raise ValueError("A3_INDEX_SOURCE_PATH_REFUSED")
        relative = str(path.relative_to(self.folder))
        key = relative + "|" + purpose
        old = self.entries.get(key)
        try:
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
                raise ValueError("A3_INDEX_SOURCE_SIZE_OR_TYPE")
            stamp = file_stamp(before)
            with path.open("rb") as stream:
                if file_stamp(os.fstat(stream.fileno())) != stamp:
                    raise ValueError("A3_INDEX_SOURCE_CHANGED")
                hit = (isinstance(old, dict) and old.get("path") == relative
                       and old.get("stamp") == stamp and old.get("expected") == expected
                       and (not retain or "value" in old))
                if hit:
                    value = old.get("value")
                    self.stats["hits"] += 1
                else:
                    raw = stream.read(before.st_size + 1)
                    if len(raw) != before.st_size:
                        raise ValueError("A3_INDEX_SOURCE_CHANGED")
                    sha, value = validate(raw)
                    self.stats["verified"] += 1
                    self.stats["new" if old is None else "changed"] += 1
                    record = dict(path=relative, stamp=stamp, expected=expected,
                                  sha256=sha, raw_sha256=hashlib.sha256(raw).hexdigest())
                    if retain and len(raw) <= MAX_CACHED_PAYLOAD:
                        record["value"] = value
                    if (not retain or "value" in record) and (old is not None or len(self.entries) < MAX_ENTRIES):
                        self.entries[key] = record
                        self.dirty = True
                    else:
                        self.stats["uncached"] += 1
                        self.stats["limit"] = "A3_INDEX_ENTRY_OR_PAYLOAD_LIMIT"
                        if key in self.entries:
                            del self.entries[key]
                            self.dirty = True
                if file_stamp(os.fstat(stream.fileno())) != stamp or file_stamp(path.lstat()) != stamp:
                    raise ValueError("A3_INDEX_SOURCE_CHANGED")
            return value if retain else None
        except OSError as exc:
            if exc.errno in INACCESSIBLE_ERRNOS:
                self.stats["inaccessible"] += 1
            if key in self.entries:
                del self.entries[key]
                self.dirty = True
            raise
        except (ValueError, TypeError, KeyError):
            if key in self.entries:
                del self.entries[key]
                self.dirty = True
            raise

    def save(self):
        if not self.dirty:
            return
        body = dict(identity=self.identity, entries=self.entries)
        raw = canonical(dict(payload=body, sha256=digest(body)))
        if len(raw) > MAX_INDEX_BYTES:
            self.stats["limit"] = "A3_INDEX_BYTES_LIMIT"
            return
        # Only this derived private directory is writable. A failed replace
        # leaves the previous shard intact. No source path is ever replaced.
        temporary = self.directory / (".a3-" + secrets.token_hex(16) + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            dirfd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
            self.stats["saved"] = True
            self.dirty = False
        finally:
            temporary.unlink(missing_ok=True)


def fixture_key(row):
    return (row["league"], row["season"], row["fixture_id"])


def select_window(labels, cutoff, size=100):
    clocks = {}
    for row in labels.values():
        available = row.get("label_available_utc")
        tip = row.get("fixture_start_utc")
        if type(available) is int and type(tip) is int and tip < available <= cutoff:
            key = fixture_key(row)
            clocks[key] = max(clocks.get(key, 0), tip)
    return set(sorted(clocks, key=lambda key: (clocks[key], key), reverse=True)[:size])


def window_summary(window, comparisons, *, scanned, total, state, limit_reasons=()):
    matched = set()
    groups = 0
    occurrences = 0
    for _, protocol_groups in comparisons:
        for rows in protocol_groups.values():
            fixtures = {fixture_key(base) for _, base in rows if fixture_key(base) in window}
            if fixtures:
                groups += 1
                occurrences += sum(fixture_key(base) in window for _, base in rows)
                matched.update(fixtures)
    return dict(mode="ROLLING_100_DESCRIPTIVE_ONLY", window_size=100,
                eligible_fixtures=len(window), matched_unique_fixtures=len(matched),
                paired_groups=groups, paired_group_fixtures=occurrences,
                scanned=scanned, total=total, coverage_state=state,
                limit_reasons=sorted(set(limit_reasons)), full_archive_acceptance=False,
                calibration_status="NOT_CALIBRATED")
