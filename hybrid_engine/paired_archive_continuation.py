"""In-memory continuation for over-budget published-candidate audits.

No archive writes, fitting, promotion, source requests or partial comparison
claims. Each advance schedules at most sixteen protocols with four workers, below MAX_PROTOCOLS.
The original one-shot audit remains unchanged.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from itertools import islice
import json
import time

from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.paired_archive_audit import (
    MAX_PROTOCOLS, protocols, lookup_labels, report_protocol,
    common_fixture_comparisons, REPORT_ERRORS, failure, PairedReadCache, PAIRED_READ_CACHE,
)

PAGE_SIZE = 16
MAX_PARALLEL_READERS = 4
MAX_MEMBERS = 4 * MAX_PROTOCOLS  # separate bounded metadata inventory
MAX_RETAINED_PAIRS = 8192
MAX_LABELS = 32768
MAX_LABEL_BYTES = 16 * 1024 * 1024
MAX_COMPARISON_GROUP_PRODUCT = 32768
MAX_AGE_SECONDS = 12 * 3600  # descriptive cutoff only; 32 pages at 900s poll need >8h
MAX_REPORT_BYTES = 12 * 1024 * 1024


def membership(root):
    members = tuple(islice(protocols(root), MAX_MEMBERS + 1))
    if len(members) > MAX_MEMBERS:
        raise ValueError('PAIRED_CONTINUATION_INVENTORY_LIMIT')
    if len({folder for _, folder in members}) != len(members):
        raise ValueError('PAIRED_CONTINUATION_DUPLICATE_PATH')
    return members


def plan_metadata(members):
    """Read plan descriptors only, never more than two plan names per member."""
    pins = []
    for family, folder in members:
        paths = (tuple(sorted(islice(folder.glob('plan-*.json'), 2))) if family == 'adaptive-v2'
                 else (folder / ('plan.json' if family == 'nba-v3' else 'policy.json'),))
        descriptors = []
        for path in paths:
            try:
                s = path.lstat()
            except FileNotFoundError:
                descriptors.append((path.name, None))
            else:
                descriptors.append((path.name, s.st_dev, s.st_ino, s.st_mode,
                                    s.st_size, s.st_mtime_ns, s.st_ctime_ns))
        pins.append((family, str(folder), descriptors))
    return pins


class PairedArchiveContinuation:
    def __init__(self, root, reader, now):
        self.root = local_path(root)
        self.cutoff = now
        self.members = membership(self.root)
        self.membership_sha256 = digest([(family, str(folder.relative_to(self.root)))
                                        for family, folder in self.members])
        self.plan_pins = plan_metadata(self.members)
        labels, archives = lookup_labels(reader)
        if len(labels) > MAX_LABELS:
            raise ValueError('PAIRED_CONTINUATION_LABEL_LIMIT')
        canonical = sorted((list(key), row) for key, row in labels.items())
        if len(json.dumps(canonical, allow_nan=False).encode()) > MAX_LABEL_BYTES:
            raise ValueError('PAIRED_CONTINUATION_LABEL_BYTES_LIMIT')
        self.labels, self.archives = deepcopy(labels), deepcopy(archives)
        self.labels_sha256 = digest(canonical)
        self.position = 0
        self.reviews = []
        self.comparisons = []
        self.retained_pairs = 0
        self.read_cache = PairedReadCache()

    def check(self, now):
        if not 0 <= now - self.cutoff <= MAX_AGE_SECONDS:
            raise ValueError('PAIRED_CONTINUATION_EXPIRED')
        if membership(self.root) != self.members:
            raise ValueError('PAIRED_CONTINUATION_MEMBERSHIP_CHANGED')
        if plan_metadata(self.members) != self.plan_pins:
            raise ValueError('PAIRED_CONTINUATION_PLAN_METADATA_CHANGED')

    def _pending_coverage(self, page_scanned=0):
        return dict(format='PAIRED_PUBLISHED_CANDIDATE_AUDIT_V1', archives=self.archives,
                    protocols=[], common_fixtures=[],
                    coverage=dict(state='PENDING', scanned=self.position, total=len(self.members),
                                  page_scanned=page_scanned, cutoff_utc=self.cutoff,
                                  inventory_sha256=self.membership_sha256,
                                  labels_sha256=self.labels_sha256),
                    read_only=True, automatic_promotion=False, fit_performed=False)

    def advance(self, now, *, deadline=None, page_size=None, finalize=True):
        limit = PAGE_SIZE if page_size is None else page_size
        if type(limit) is not int or not 1 <= limit <= MAX_PROTOCOLS:
            raise ValueError('PAIRED_CONTINUATION_PAGE_LIMIT')
        # Immutable member snapshot and plan pins are verified at finalization;
        # do not rescan all members before and after every four-item page.
        if deadline is not None and time.monotonic() >= deadline:
            return self._pending_coverage()
        start = self.position
        end = min(start + min(limit, MAX_PROTOCOLS), len(self.members))
        # Independent protocol directories share only the frozen label map.
        # Workers never mutate the cursor; the main thread commits results in
        # the original inventory order, preserving first-publication semantics.
        if not hasattr(self, 'read_cache'):
            self.read_cache = PairedReadCache()

        def read_one(family, folder):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            token = PAIRED_READ_CACHE.set(self.read_cache)
            try:
                return report_protocol(family, folder, self.labels, self.cutoff)
            except REPORT_ERRORS as exc:
                return (dict(family=family, status='FAILED', reason=failure(exc)), None)
            finally:
                PAIRED_READ_CACHE.reset(token)

        if end > start:
            pool = ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_READERS, end-start),
                                      thread_name_prefix='paired-read')
            interrupted = True
            try:
                futures = [pool.submit(read_one, family, folder)
                           for family, folder in self.members[start:end]]
                for future in futures:
                    item = future.result()
                    if item is None:
                        break
                    result, pairs = item
                    if pairs is not None:
                        size = sum(len(rows) for rows in pairs.values())
                        if self.retained_pairs + size > MAX_RETAINED_PAIRS:
                            raise ValueError('PAIRED_CONTINUATION_PAIR_MEMORY_LIMIT')
                        self.retained_pairs += size
                        self.comparisons.append((result, pairs))
                    self.reviews.append(result)
                    self.position += 1
                interrupted = False
            except Exception:
                # Ordinary validation errors must join the current read-only
                # workers before the caller can retry. Only process-level
                # cancellation may bypass the join.
                interrupted = False
                raise
            finally:
                # Normal pages join all readers; interrupted pages never
                # admit a late result. The isolated CLI owns process teardown.
                pool.shutdown(wait=not interrupted, cancel_futures=True)
        complete = (finalize and self.position == len(self.members) and
                    (deadline is None or time.monotonic()<deadline))
        if complete:
            self.check(now)
        failed = (any(v['status'] == 'FAILED' for v in self.archives.values())
                  or any(v['status'] == 'FAILED' for v in self.reviews))
        coverage = dict(state=('COMPLETE_WITH_FAILURES' if failed else 'COMPLETE') if complete else 'PENDING',
                        scanned=self.position, total=len(self.members), page_scanned=self.position-start,
                        protocol_limit_per_advance=MAX_PROTOCOLS, cutoff_utc=self.cutoff,
                        inventory_sha256=self.membership_sha256, labels_sha256=self.labels_sha256)
        common = []
        if complete and not failed:
            old_groups = sum(len(pairs) for meta, pairs in self.comparisons if meta['family'] == 'adaptive-v2')
            new_groups = sum(len(pairs) for meta, pairs in self.comparisons if meta['family'] != 'adaptive-v2')
            if old_groups * new_groups > MAX_COMPARISON_GROUP_PRODUCT:
                raise ValueError('PAIRED_CONTINUATION_COMPARISON_BUDGET')
            common = common_fixture_comparisons(self.comparisons)
        if deadline is not None and time.monotonic() >= deadline:
            return self._pending_coverage(self.position-start)
        result = dict(format='PAIRED_PUBLISHED_CANDIDATE_AUDIT_V1', archives=self.archives,
                      protocols=list(self.reviews) if complete else [],
                      common_fixtures=common,
                      coverage=coverage, scope='REGULATION_ONLY', automatic_promotion=False,
                      fit_performed=False, read_only=True)
        if len(json.dumps(result, allow_nan=False).encode()) > MAX_REPORT_BYTES:
            raise ValueError('PAIRED_CONTINUATION_REPORT_SIZE')
        return result
