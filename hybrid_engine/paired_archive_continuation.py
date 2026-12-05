"""In-memory continuation for over-budget published-candidate audits.

No archive writes, fitting, promotion, source requests or partial comparison
claims. Each advance schedules at most sixteen protocols with four workers, below MAX_PROTOCOLS.
The original one-shot audit remains unchanged.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from itertools import islice
import json
import os
import time

from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.paired_archive_audit import (
    MAX_PROTOCOLS, protocols, lookup_labels, report_protocol,
    common_fixture_comparisons, REPORT_ERRORS, archive_failure, PairedReadCache, PAIRED_READ_CACHE,
    PERSISTENT_INDEX, report_protocol_steps,
)

from hybrid_engine.paired_incremental_index import ProtocolIndex, validator_pin, select_window, window_summary
from hybrid_engine.paired_detail_policy import merge_fixture_details, summarize_details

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
    def __init__(self, root, reader, now, *, index_dir=None, window_only=False):
        self.root = local_path(root)
        self.cutoff = now
        self.members = membership(self.root)
        self.membership_sha256 = digest([(family, str(folder.relative_to(self.root)))
                                        for family, folder in self.members])
        self.plan_pins = plan_metadata(self.members)
        labels, archives = lookup_labels(reader)
        # Keep original admission limits on the complete current label read,
        # not just the smaller recovered frozen cohort.
        if len(labels)>MAX_LABELS:
            raise ValueError('PAIRED_CONTINUATION_LABEL_LIMIT')
        if len(json.dumps(sorted((list(k),r) for k,r in labels.items()),allow_nan=False).encode())>MAX_LABEL_BYTES:
            raise ValueError('PAIRED_CONTINUATION_LABEL_BYTES_LIMIT')
        self.index_dir = index_dir or os.environ.get('ZEYNAL_A3_INDEX_DIR')
        self.index_validator = validator_pin() if self.index_dir else None
        self.window_only = bool(window_only)
        self.checkpoint = None
        self.checkpoint_warning = None
        if self.index_dir and os.environ.get('ZEYNAL_A3_DURABLE_CURSOR')=='1':
            from hybrid_engine.paired_checkpoint import DurablePrefix, ERRORS
            try:
                self.checkpoint=DurablePrefix(self.index_dir,self.root,self.index_validator,self.window_only)
                labels,archives=self.checkpoint.restore_context(self,labels,archives,now,MAX_AGE_SECONDS)
            except ERRORS:
                self.checkpoint=None
                self.checkpoint_warning='CHECKPOINT_UNAVAILABLE'
        self.checkpoint_label_keys=sorted(labels)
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
        self.window = select_window(self.labels, self.cutoff)
        if self.window_only:
            self.labels = {key: row for key, row in self.labels.items() if key[:3] in self.window}
        self.limit_reasons = set()
        self.window_matches = set()
        self.window_groups = 0
        self.window_occurrences = 0
        self.detail_tasks = {}
        self.fixture_details = {}
        self.detail_checkpoints = 0
        self.detail_budget_events = set()
        self.detail_timings = []
        self.detail_hard_blocked = False

    def _indexed_detail_step(self, index, deadline):
        """Resume one generator on exactly one worker; never admit a partial pair."""
        family, folder = self.members[index]
        task = self.detail_tasks.get(index)
        if task is None:
            task = dict(index=None, warning=None, steps=0, seconds=0.0, result=None)
            checkpoint=getattr(self,'checkpoint',None)
            try:
                if checkpoint is not None:
                    from hybrid_engine.paired_checkpoint import WitnessIndex
                    task['index']=WitnessIndex(self.index_dir,self.root,folder,self.index_validator)
                else:
                    task['index']=ProtocolIndex(self.index_dir,self.root,folder,self.index_validator)
            except REPORT_ERRORS as exc:
                task['warning']=archive_failure(exc)
            def generator():
                if checkpoint is not None:
                    cached=yield from checkpoint.restore_steps(self,index,family,folder)
                    if cached is not None:return cached
                return (yield from report_protocol_steps(family,folder,self.labels,self.cutoff,
                                                         collect_details=True))
            task['generator']=generator()
            self.detail_tasks[index]=task
        if task['result'] is not None:
            return task['result']
        token = PAIRED_READ_CACHE.set(self.read_cache)
        index_token = PERSISTENT_INDEX.set(task['index'])
        started = time.monotonic()
        try:
            # Reserve a small margin for shard persistence and coordinator work.
            # One already-started native read/hash cannot be preempted safely.
            while deadline is None or time.monotonic() < deadline - 1.0:
                try:
                    next(task['generator'])
                    task['steps'] += 1
                except StopIteration as done:
                    task['result'] = done.value
                    break
                except REPORT_ERRORS as exc:
                    reason = archive_failure(exc)
                    row = dict(family=family,status='FAILED',reason=reason)
                    if reason.startswith('INACCESSIBLE_'):
                        row['access_state'] = 'INACCESSIBLE'
                    task['result'] = (row,None)
                    break
            if task['index'] is not None:
                try:
                    task['index'].save()
                except REPORT_ERRORS as exc:
                    task['warning'] = archive_failure(exc)
            task['seconds'] += time.monotonic() - started
            if task['result'] is None:
                return None
            row,pairs = task['result']
            if task['index'] is not None and not row.get('restart_checkpoint_revalidated'):
                row['incremental_index'] = dict(task['index'].stats)
                checkpoint=getattr(self,'checkpoint',None)
                if checkpoint is not None:
                    checkpoint.save_page(self,folder,row,pairs,task['index'])
            if task['warning']:
                row.setdefault('incremental_index',{})['warning'] = task['warning']
            return row,pairs
        finally:
            PERSISTENT_INDEX.reset(index_token)
            PAIRED_READ_CACHE.reset(token)

    def _detail_summary(self, state):
        reasons = set(getattr(self,'detail_budget_events',()))
        pairs = getattr(self,'retained_pairs',0)
        # Only presentation is narrowed. Mandatory evidence and existing
        # full/window admission rules never use this example limit.
        limit = 100
        if pairs >= MAX_RETAINED_PAIRS * .75 or len(getattr(self,'labels',{})) >= 750:
            limit = 40
            reasons.add('A3_DETAIL_REPORT_PRESSURE')
        if pairs >= MAX_RETAINED_PAIRS * .9 or 'A3_DETAIL_TIME_BUDGET' in reasons:
            limit = 20
        summary = summarize_details(getattr(self,'fixture_details',{}),example_limit=limit,
                                    coverage_state=state,limit_reasons=reasons)
        tasks = tuple(getattr(self,'detail_tasks',{}).values())
        summary.update(checkpoints=getattr(self,'detail_checkpoints',0) +
                       sum(v['steps'] for v in tasks),
                       pending_protocols=sum(v['result'] is None for v in tasks),
                       hard_blocked=getattr(self,'detail_hard_blocked',False),
                       retained_pairs=pairs,retained_pairs_limit=MAX_RETAINED_PAIRS,
                       labels_in_memory=len(getattr(self,'labels',{})))
        return summary

    def _details(self, state):
        reasons = set(getattr(self, 'limit_reasons', ()))
        for record in list(self.archives.values()) + self.reviews:
            reason = record.get('reason') or ''
            if 'LIMIT' in reason or 'BUDGET' in reason or 'TIMEOUT' in reason or 'INTERRUPT' in reason:
                reasons.add(reason)
        index_stats = [r['incremental_index'] for r in self.reviews if 'incremental_index' in r]
        for item in index_stats:
            if item.get('limit'):
                reasons.add(item['limit'])
        details = dict(limit_reasons=sorted(reasons),
                       incremental_index=dict(enabled=bool(getattr(self, 'index_dir', None)),
                           integrity_mode='METADATA_REUSE_NOT_COLD_AUDIT' if getattr(self, 'index_dir', None) else 'COLD_SOURCE_VALIDATION',
                           **{key:sum(item.get(key,0) for item in index_stats)
                              for key in ('hits','verified','new','changed','uncached','inaccessible','invalidated')},
                           saved_shards=sum(bool(item.get('saved')) for item in index_stats),
                           warnings=sorted({item['warning'] for item in index_stats if item.get('warning')})),
                       rolling_window=window_summary(getattr(self,'window',set()), self.comparisons,
                           scanned=self.position,total=len(self.members),state=state,limit_reasons=reasons))
        if getattr(self,'window_only',False):
            details['rolling_window'].update(matched_unique_fixtures=len(self.window_matches),
                paired_groups=self.window_groups,paired_group_fixtures=self.window_occurrences)
        checkpoint=getattr(self,'checkpoint',None)
        if checkpoint is not None:details['restart_checkpoint']=checkpoint.status()
        elif getattr(self,'checkpoint_warning',None):details['restart_checkpoint']=dict(state=self.checkpoint_warning,cold_content_audit=False)
        details['detail_density'] = self._detail_summary(state)
        details['limit_reasons'] = sorted(set(details['limit_reasons']) | set(details['detail_density']['limit_reasons']))
        details['rolling_window']['archive_failures'] = {k:v.get('reason') for k,v in self.archives.items() if v.get('status')=='FAILED'}
        return details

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
                    read_only=True, automatic_promotion=False, fit_performed=False,
                    **self._details('PENDING'))

    def advance(self, now, *, deadline=None, page_size=None, finalize=True):
        limit = PAGE_SIZE if page_size is None else page_size
        if type(limit) is not int or not 1 <= limit <= MAX_PROTOCOLS:
            raise ValueError('PAIRED_CONTINUATION_PAGE_LIMIT')
        # Immutable member snapshot and plan pins are verified at finalization;
        # do not rescan all members before and after every four-item page.
        if deadline is not None and time.monotonic() >= deadline:
            if hasattr(self,'limit_reasons'):self.limit_reasons.add('A3_TIME_BUDGET')
            return self._pending_coverage()
        start = self.position
        balanced = bool(getattr(self,'index_dir',None))
        if balanced:
            if getattr(self,'detail_hard_blocked',False):
                return self._pending_coverage()
            # Keep only one bounded four-reader working set across slices.
            # Near the pair limit stop admitting new large pages.
            limit = min(limit, MAX_PARALLEL_READERS)
            if self.retained_pairs >= MAX_RETAINED_PAIRS * .75:
                limit = 1
                self.detail_budget_events.add('A3_DETAIL_PAIR_PRESSURE')
            if deadline is not None and deadline-time.monotonic() < 5.0:
                self.detail_budget_events.add('A3_DETAIL_TIME_BUDGET')
                return self._pending_coverage()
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
            index = None
            warning = None
            index_token = None
            if getattr(self, 'index_dir', None):
                try:
                    index = ProtocolIndex(self.index_dir, self.root, folder, self.index_validator)
                    index_token = PERSISTENT_INDEX.set(index)
                except REPORT_ERRORS as exc:
                    warning = archive_failure(exc)
            try:
                try:
                    result, pairs = report_protocol(family, folder, self.labels, self.cutoff)
                except REPORT_ERRORS as exc:
                    reason = archive_failure(exc)
                    result, pairs = dict(family=family, status='FAILED', reason=reason), None
                    if reason.startswith('INACCESSIBLE_'):
                        result['access_state'] = 'INACCESSIBLE'
                if index is not None:
                    try:
                        index.save()
                    except REPORT_ERRORS as exc:
                        warning = archive_failure(exc)
                    result['incremental_index'] = dict(index.stats)
                if warning:
                    result.setdefault('incremental_index', {})['warning'] = warning
                return result, pairs
            finally:
                if index_token is not None:
                    PERSISTENT_INDEX.reset(index_token)
                PAIRED_READ_CACHE.reset(token)

        if end > start:
            pool = ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_READERS, end-start),
                                      thread_name_prefix='paired-read')
            interrupted = True
            try:
                futures = ([pool.submit(self._indexed_detail_step, i, deadline) for i in range(start,end)]
                           if balanced else [pool.submit(read_one, family, folder)
                           for family, folder in self.members[start:end]])
                for i,future in enumerate(futures,start):
                    item = future.result()
                    if item is None:
                        if balanced:
                            self.detail_budget_events.add('A3_DETAIL_TIME_BUDGET')
                        break
                    result, pairs = item
                    if pairs is not None:
                        size = sum(len(rows) for rows in pairs.values())
                        if getattr(self,'window_only',False):
                            # Counts are sufficient for this descriptive view.
                            # Do not retain thousands of duplicate model rows.
                            for rows in pairs.values():
                                fixtures = {(base['league'],base['season'],base['fixture_id'])
                                            for _,base in rows} & self.window
                                if fixtures:
                                    self.window_matches.update(fixtures)
                                    self.window_groups += 1
                                    self.window_occurrences += sum(
                                        (base['league'],base['season'],base['fixture_id']) in self.window
                                        for _,base in rows)
                        else:
                            if self.retained_pairs + size > MAX_RETAINED_PAIRS:
                                if balanced:
                                    self.limit_reasons.add('PAIRED_CONTINUATION_PAIR_MEMORY_LIMIT')
                                    self.detail_budget_events.add('A3_DETAIL_PAIR_LIMIT')
                                    self.detail_hard_blocked = True
                                    break
                                raise ValueError('PAIRED_CONTINUATION_PAIR_MEMORY_LIMIT')
                            self.retained_pairs += size
                            self.comparisons.append((result, pairs))
                    if balanced:
                        merge_fixture_details(self.fixture_details,result.pop('_fixture_details',{}))
                        task = self.detail_tasks.pop(i)
                        self.detail_checkpoints += task['steps']
                        self.detail_timings.append(dict(family=self.members[i][0],
                            path=str(self.members[i][1].relative_to(self.root)),seconds=round(task['seconds'],3)))
                    self.reviews.append(result)
                    if result.get('restart_checkpoint_revalidated') and getattr(self,'checkpoint',None) is not None:
                        self.checkpoint.restored+=1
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
            if balanced and self.detail_hard_blocked:
                # A hard pair limit is not a resumable time pause. Discard only
                # uncommitted transient results; the validated index is retained.
                self.detail_checkpoints += sum(v['steps'] for v in self.detail_tasks.values())
                self.detail_tasks.clear()
                return self._pending_coverage(self.position-start)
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
        if complete and not failed and not getattr(self,'window_only',False):
            old_groups = sum(len(pairs) for meta, pairs in self.comparisons if meta['family'] == 'adaptive-v2')
            new_groups = sum(len(pairs) for meta, pairs in self.comparisons if meta['family'] != 'adaptive-v2')
            if old_groups * new_groups > MAX_COMPARISON_GROUP_PRODUCT:
                raise ValueError('PAIRED_CONTINUATION_COMPARISON_BUDGET')
            common = common_fixture_comparisons(self.comparisons)
        if deadline is not None and time.monotonic() >= deadline:
            if hasattr(self,'limit_reasons'):self.limit_reasons.add('A3_TIME_BUDGET')
            return self._pending_coverage(self.position-start)
        if getattr(self,'window_only',False) and complete:
            coverage['state'] = 'WINDOW_COMPLETE_WITH_FAILURES' if failed else 'WINDOW_COMPLETE'
        result = dict(format='PAIRED_PUBLISHED_CANDIDATE_AUDIT_V1', archives=self.archives,
                      protocols=list(self.reviews) if complete else [],
                      common_fixtures=common,
                      coverage=coverage, scope='REGULATION_ONLY', automatic_promotion=False,
                      fit_performed=False, read_only=True,
                      **self._details(coverage['state']))
        if len(json.dumps(result, allow_nan=False).encode()) > MAX_REPORT_BYTES:
            raise ValueError('PAIRED_CONTINUATION_REPORT_SIZE')
        return result
