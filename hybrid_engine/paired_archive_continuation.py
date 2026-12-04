"""In-memory continuation for over-budget published-candidate audits.

No archive writes, fitting, promotion, source requests or partial comparison
claims. Each advance reads at most four protocols, below MAX_PROTOCOLS.
The original one-shot audit remains unchanged.
"""
from itertools import islice
import json

from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.paired_archive_audit import (
    MAX_PROTOCOLS, protocols, lookup_labels, report_protocol,
    common_fixture_comparisons, REPORT_ERRORS, failure,
)

PAGE_SIZE = 4
MAX_MEMBERS = 4 * MAX_PROTOCOLS  # separate bounded metadata inventory
MAX_RETAINED_PAIRS = 8192
MAX_LABELS = 32768
MAX_AGE_SECONDS = 7200
MAX_REPORT_BYTES = 12 * 1024 * 1024


def membership(root):
    members = tuple(islice(protocols(root), MAX_MEMBERS + 1))
    if len(members) > MAX_MEMBERS:
        raise ValueError('PAIRED_CONTINUATION_INVENTORY_LIMIT')
    if len({folder for _, folder in members}) != len(members):
        raise ValueError('PAIRED_CONTINUATION_DUPLICATE_PATH')
    return members


class PairedArchiveContinuation:
    def __init__(self, root, reader, now):
        self.root = local_path(root)
        self.cutoff = now
        self.members = membership(self.root)
        self.membership_sha256 = digest([(family, str(folder.relative_to(self.root)))
                                        for family, folder in self.members])
        self.labels, self.archives = lookup_labels(reader)
        if len(self.labels) > MAX_LABELS:
            raise ValueError('PAIRED_CONTINUATION_LABEL_LIMIT')
        self.labels_sha256 = digest(sorted((list(key), row) for key, row in self.labels.items()))
        self.position = 0
        self.reviews = []
        self.comparisons = []
        self.retained_pairs = 0

    def check(self, now):
        if not 0 <= now - self.cutoff <= MAX_AGE_SECONDS:
            raise ValueError('PAIRED_CONTINUATION_EXPIRED')
        if membership(self.root) != self.members:
            raise ValueError('PAIRED_CONTINUATION_MEMBERSHIP_CHANGED')

    def advance(self, now):
        self.check(now)
        start = self.position
        end = min(start + min(PAGE_SIZE, MAX_PROTOCOLS), len(self.members))
        for family, folder in self.members[start:end]:
            try:
                result, pairs = report_protocol(family, folder, self.labels, self.cutoff)
            except REPORT_ERRORS as exc:
                self.reviews.append(dict(family=family, status='FAILED', reason=failure(exc)))
            else:
                size = sum(len(rows) for rows in pairs.values())
                if self.retained_pairs + size > MAX_RETAINED_PAIRS:
                    raise ValueError('PAIRED_CONTINUATION_PAIR_MEMORY_LIMIT')
                self.retained_pairs += size
                self.reviews.append(result)
                self.comparisons.append((result, pairs))
            self.position += 1
        self.check(now)
        complete = self.position == len(self.members)
        failed = (any(v['status'] == 'FAILED' for v in self.archives.values())
                  or any(v['status'] == 'FAILED' for v in self.reviews))
        coverage = dict(state=('COMPLETE_WITH_FAILURES' if failed else 'COMPLETE') if complete else 'PENDING',
                        scanned=self.position, total=len(self.members), page_scanned=end-start,
                        protocol_limit_per_advance=MAX_PROTOCOLS, cutoff_utc=self.cutoff,
                        inventory_sha256=self.membership_sha256, labels_sha256=self.labels_sha256)
        result = dict(format='PAIRED_PUBLISHED_CANDIDATE_AUDIT_V1', archives=self.archives,
                      protocols=list(self.reviews) if complete else [],
                      common_fixtures=common_fixture_comparisons(self.comparisons) if complete and not failed else [],
                      coverage=coverage, scope='REGULATION_ONLY', automatic_promotion=False,
                      fit_performed=False, read_only=True)
        if len(json.dumps(result, allow_nan=False).encode()) > MAX_REPORT_BYTES:
            raise ValueError('PAIRED_CONTINUATION_REPORT_SIZE')
        return result
