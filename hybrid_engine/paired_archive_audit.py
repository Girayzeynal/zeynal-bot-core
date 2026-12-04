"""Read-only paired error audit of original and published candidate forecasts."""
import argparse
import errno
import os
from contextvars import ContextVar
import hashlib
from threading import RLock
from collections import Counter, defaultdict, OrderedDict
import json
from pathlib import Path
import time

from core.league_identity import resolve_league
from core.team_identity import digest
from hybrid_engine.adaptive_research import FORMAT as V2_FORMAT, read_wrapper as original_read_wrapper
from hybrid_engine.current_assessment import AssessmentRegistry, VERSION as CURRENT_VERSION, POLICY as CURRENT_POLICY
from hybrid_engine.data import local_path, Abstain
from hybrid_engine.assessment_storage import restore_native
from hybrid_engine.paired_incremental_index import INACCESSIBLE_ERRNOS
from hybrid_engine.paired_detail_policy import collect_fixture_details
from hybrid_engine.europe_premium_ui import publication as verify_publication
from hybrid_engine.forward_validation import ForwardRegistry
from hybrid_engine.live_metrics import metrics
from hybrid_engine.paired_error_axes import summarize
from hybrid_engine.runtime_reports import REPORT_ERRORS, RuntimeLedgerReports, failure
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
from hybrid_engine.unified_results_view import LEAGUES, normalized_rows, unwrap
from projection_integrity import assert_projection

FOLDERS = {'adaptive-v2': ('adaptive-v2',), 'nba-v3': ('nba-research-v3-integrity-v2',),
           'current-assessment': ('current-assessments-v1',)}
MAX_PROTOCOLS = 32
MAX_SLOTS = 1024
MAX_ASSET_BYTES = 32 * 1024 * 1024


class PairedReadCache:
    """Bounded scan-local reuse: every distinct file still has its bytes read.

    Cross-directory reuse requires BOTH the hash of the bytes actually read
    and the expected canonical payload SHA. No trust in a filename or an
    unverified reference alone. Callers in the paired audit inspect only.
    """
    def __init__(self):
        self.lock = RLock()
        self.assets = OrderedDict()
        self.asset_bytes = 0
        self.original_metrics = OrderedDict()

    def payload(self, raw, pin):
        key = (hashlib.sha256(raw).digest(), pin)
        with self.lock:
            if key in self.assets:
                self.assets.move_to_end(key)
                return self.assets[key][1]
        value = json.loads(raw)
        if digest(value) != pin:
            raise ValueError('FORWARD_ASSET_PIN')
        if len(raw) <= 4 * 1024 * 1024:
            with self.lock:
                if key not in self.assets:
                    while self.assets and (len(self.assets) >= 128 or self.asset_bytes + len(raw) > 16 * 1024 * 1024):
                        _, (size, _) = self.assets.popitem(last=False)
                        self.asset_bytes -= size
                    self.assets[key] = (len(raw), value)
                    self.asset_bytes += len(raw)
        return value

    def original(self, rows):
        # The continuation retains all label objects for its entire lifetime.
        # Exact ordered identity, not a league/model-only cache key.
        key = tuple(id(row) for row in rows)
        with self.lock:
            if key in self.original_metrics:
                self.original_metrics.move_to_end(key)
                return self.original_metrics[key]
        value = metrics(rows)
        with self.lock:
            self.original_metrics[key] = value
            if len(self.original_metrics) > 64:
                self.original_metrics.popitem(last=False)
        return value


PAIRED_READ_CACHE = ContextVar('paired_read_cache', default=None)


PERSISTENT_INDEX = ContextVar('paired_persistent_index', default=None)


def archive_failure(exc):
    if isinstance(exc, OSError) and exc.errno in INACCESSIBLE_ERRNOS:
        return 'INACCESSIBLE_' + errno.errorcode[exc.errno]
    return failure(exc)


def read_wrapper(path, *, maximum=32*1024*1024):
    index = PERSISTENT_INDEX.get()
    if index is None:
        return original_read_wrapper(path, maximum=maximum)

    def validate(raw):
        value = json.loads(raw)
        if digest(value['payload']) != value['sha256']:
            raise ValueError('ADAPTIVE_ARCHIVE_PIN')
        return value['sha256'], value

    return index.read(local_path(path), purpose='wrapper', maximum=maximum,
                      expected=None, validate=validate)


def strict_glob(directory, prefix, suffix):
    # Do not let Path.glob silently suppress a permission failure.
    try:
        with os.scandir(directory) as entries:
            return sorted(Path(entry.path) for entry in entries
                          if entry.name.startswith(prefix) and entry.name.endswith(suffix))
    except FileNotFoundError:
        # Optional legacy registry directories are legitimately absent.
        if not directory.exists():
            return []
        raise


class ReadOnlyRegistry(ForwardRegistry):
    def __init__(self, directory):
        self.root = local_path(directory)
        self._asset_cache = OrderedDict()
        self._asset_cache_bytes = 0
        self._publication_cache = OrderedDict()

    def publication(self, path):
        # A publication can be requested twice during the same paired read.
        # Reuse only a verified object under the same resolved path and metadata.
        path = local_path(path)
        index = PERSISTENT_INDEX.get()
        if index is not None:
            def validate(raw):
                wrapper = json.loads(raw)
                payload = wrapper['payload']
                if digest(payload) != wrapper['sha256']:
                    raise ValueError('FORWARD_PUBLICATION_PIN')
                return wrapper['sha256'], payload
            return index.read(path, purpose='publication', maximum=65536,
                              expected=None, validate=validate)
        info = path.stat()
        key = (path, info.st_dev, info.st_ino, info.st_mode, info.st_size,
               info.st_mtime_ns, info.st_ctime_ns)
        cache = self._publication_cache
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        payload = super().publication(path)
        if info.st_size <= 65536:
            if len(cache) >= 32:
                cache.popitem(last=False)
            cache[key] = payload
        return payload

    def read_asset(self, ref):
        # Resolve once rather than resolving the same path again in ForwardRegistry.
        if Path(ref['file']).name != ref['file']:
            raise ValueError('FORWARD_ASSET_PATH')
        path = local_path(self.root/ref['file'])
        if path.parent != self.root:
            raise ValueError('PAIRED_AUDIT_ASSET_PATH_OR_SIZE')
        index = PERSISTENT_INDEX.get()
        if index is not None:
            return self._indexed_asset(path, ref, retain=True)
        info = path.stat()
        if info.st_size > MAX_ASSET_BYTES:
            raise ValueError('PAIRED_AUDIT_ASSET_PATH_OR_SIZE')
        # Per-registry, bounded cache of already authenticated bytes/objects.
        # Never reuse across paths, pins, or changed filesystem metadata.
        key = (path, ref['sha256'], info.st_dev, info.st_ino, info.st_mode,
               info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        cache = self._asset_cache
        if key in cache:
            size, payload = cache.pop(key)
            cache[key] = (size, payload)
            return payload
        # Read only the admitted file size, not a 32 MiB allocation for
        # every small forecast/receipt. Reject truncation or growth on read.
        with path.open('rb') as stream:
            raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size:
            raise ValueError('PAIRED_AUDIT_ASSET_CHANGED_DURING_READ')
        shared = PAIRED_READ_CACHE.get()
        if shared is not None and len(raw) <= 4 * 1024 * 1024:
            payload = shared.payload(raw, ref['sha256'])
        else:
            payload = json.loads(raw)
            if digest(payload) != ref['sha256']:
                raise ValueError('FORWARD_ASSET_PIN')
        # The paired reader only inspects payloads; nothing is written.
        if len(raw) <= 8 * 1024 * 1024:
            while cache and (len(cache) >= 32 or self._asset_cache_bytes + len(raw) > 8 * 1024 * 1024):
                _, (size, _) = cache.popitem(last=False)
                self._asset_cache_bytes -= size
            cache[key] = (len(raw), payload)
            self._asset_cache_bytes += len(raw)
        return payload


    def _indexed_asset(self, path, ref, *, retain, native=False):
        index = PERSISTENT_INDEX.get()
        def validate(raw):
            value = json.loads(raw)
            if digest(value) != ref['sha256']:
                raise ValueError('FORWARD_ASSET_PIN')
            if native:
                restore_native(value)
            return ref['sha256'], value
        return index.read(path, purpose='native-proof' if native else ('asset' if retain else 'asset-proof'),
                          maximum=16*1024*1024 if native else MAX_ASSET_BYTES,
                          expected=ref['sha256'], validate=validate, retain=retain)

    def verify_asset(self, ref, *, native=False):
        if PERSISTENT_INDEX.get() is None:
            value = self.read_asset(ref)
            if native:
                restore_native(value)
            return
        if Path(ref['file']).name != ref['file']:
            raise ValueError('FORWARD_ASSET_PATH')
        path = local_path(self.root/ref['file'])
        if path.parent != self.root:
            raise ValueError('PAIRED_AUDIT_ASSET_PATH_OR_SIZE')
        self._indexed_asset(path, ref, retain=False, native=native)


class ReadOnlyAssessments(AssessmentRegistry, ReadOnlyRegistry):
    def __init__(self, directory):
        ReadOnlyRegistry.__init__(self, directory)

    def validate_assets(self, p):
        if PERSISTENT_INDEX.get() is None:
            return super().validate_assets(p)
        for ref in p['assets']:
            self.verify_asset(ref, native=True)


def verify_forward_steps(registry, ref, p, pub):
    # Mirrors the existing forward verifier without reloading its two
    # already authenticated objects. The underlying research code is untouched.
    if PERSISTENT_INDEX.get() is None:
        return verify_publication(registry, ref['sha256'])
    clocks = [p['source_available_max_utc'],p['prediction_generated_at_utc'],
              p['snapshot_created_at_utc'],pub['first_archived_at_utc'],p['fixture']['start_ts_utc']]
    if (len(ref['sha256']) != 64 or any(c not in '0123456789abcdef' for c in ref['sha256'])
            or any(type(v) is not int for v in clocks) or p.get('actual') is not None
            or not 0<clocks[0]<=clocks[1]<=clocks[2]<=clocks[3]<=int(time.time())
            or clocks[2]>=clocks[4] or type(pub['eligible_for_prospective_audit']) is not bool
            or pub['eligible_for_prospective_audit']!=(clocks[3]<clocks[4])
            or pub['classification']!=('PREMATCH' if clocks[3]<clocks[4] else 'LATE_COMMIT_EXCLUDED')):
        raise ValueError('EUROPE_UI_PUBLICATION_CLOCK')
    for asset in p['assets']:
        yield
        registry.verify_asset(asset)


def verify_forward_indexed(registry, ref, p, pub):
    for _ in verify_forward_steps(registry, ref, p, pub):
        pass


def verify_current_indexed(registry, slot, ref, p, pub):
    if PERSISTENT_INDEX.get() is None:
        return registry._verified_slot(slot)
    if (registry.root/ref['file']).stat().st_size > 256*1024:
        raise ValueError('CURRENT_FORECAST_PATH_OR_SIZE')
    key = digest(dict(fixture=p['fixture']['canonical_id'],version=p['version']))
    if slot.stem != 'first-'+key or ref['file'] != 'forecast-'+ref['sha256']+'.json':
        raise ValueError('CURRENT_PUBLICATION_PIN')
    clocks = [p['source_available_max_utc'],p['prediction_generated_at_utc'],
              p['snapshot_created_at_utc'],pub['first_archived_at_utc'],p['fixture']['start_ts_utc']]
    if (any(type(v) is not int for v in clocks) or p.get('actual') is not None
            or not 0<clocks[0]<=clocks[1]<=clocks[2]<=clocks[3]<=int(time.time())
            or clocks[3]>=clocks[4] or pub['classification']!='PREMATCH'
            or pub['eligible_for_prospective_audit'] is not True):
        raise ValueError('CURRENT_PUBLICATION_CLOCK')
    receipt = read_wrapper(registry.root/('assessment-commit-'+key+'.json'),maximum=65536)['payload']
    if (receipt['forecast_sha256']!=ref['sha256'] or receipt['publication_sha256']!=digest(pub)
            or type(receipt['completed_at_utc']) is not int
            or not clocks[3]<=receipt['completed_at_utc']<=int(time.time())
            or receipt['eligible']!=(receipt['completed_at_utc']<clocks[4]-CURRENT_POLICY['minimum_lead_seconds'])):
        raise ValueError('CURRENT_ASSESSMENT_COMMIT_BINDING')
    return dict(payload=p,publication=pub) if receipt['eligible'] else None


def protocols(root):
    for family, legacy_dirs in FOLDERS.items():
        paths = strict_glob(root/'research-protocols'/family, 'protocol-', '')
        for folder in [*paths, *(root/name for name in legacy_dirs)]:
            if folder.is_dir():
                folder = local_path(folder)
                if (folder/'plan.json').is_file() or (folder/'policy.json').is_file() or any(folder.glob('plan-*.json')):
                    yield family, folder


def plan_for(family, folder, now):
    if family == 'adaptive-v2':
        files = strict_glob(folder, 'plan-', '.json')
    else:
        files = [folder/('plan.json' if family=='nba-v3' else 'policy.json')]
    if len(files) != 1:
        raise ValueError('PAIRED_AUDIT_ONE_PLAN_REQUIRED')
    plan = read_wrapper(files[0],maximum=256*1024)
    p = plan['payload']
    if (type(p.get('registered_at_utc')) is not int or not 0 < p['registered_at_utc'] <= now
            or not isinstance(p.get('source_pins'), dict) or not p['source_pins']
            or not isinstance(p.get('policy'), dict)):
        raise ValueError('PAIRED_AUDIT_PLAN_CLOCK_OR_PINS')
    if family=='adaptive-v2' and (p.get('format')!=V2_FORMAT or files[0].stem!='plan-'+plan['sha256']):
        raise ValueError('PAIRED_AUDIT_V2_PLAN_BINDING')
    if family=='current-assessment' and p['policy'].get('version')!=CURRENT_VERSION:
        raise ValueError('PAIRED_AUDIT_CURRENT_PLAN_BINDING')
    if p.get('production_enabled') is True or p['policy'].get('automatic_promotion') is True:
        raise ValueError('PAIRED_AUDIT_RESEARCH_SCOPE_REQUIRED')
    return plan


def lookup_labels(reader):
    labels, archives = {}, {}
    for league in LEAGUES:
        try:
            report = unwrap(reader.read(league,None))
            fixtures = normalized_rows(report,league)
            league_rows = {}
            for rows in fixtures:
                for r in rows:
                    if (r.get('actual') is None or r.get('legacy_publication_clock_unrecorded')
                            or r.get('eligible_for_live_performance') is False):
                        continue
                    # The European serving route displays only BAYES_QMC for
                    # snapshots that also bind other model components.
                    if league != 'NBA' and r['model_version'] != 'BAYES_QMC':
                        continue
                    key = (league,r['season'],r['fixture_id'],r['snapshot_sha256'])
                    if key in league_rows and league_rows[key] != r:
                        raise ValueError('PAIRED_AUDIT_CONFLICTING_LABEL')
                    league_rows[key] = r
            labels.update(league_rows)
            archives[league] = dict(status='READ',eligible_fixtures=len({k[2] for k in league_rows}))
        except REPORT_ERRORS as exc:
            archives[league] = dict(status='FAILED',reason=archive_failure(exc))
    return labels,archives


def check_admission(family, folder, plan, p):
    target = p['fixture']
    if family == 'adaptive-v2':
        identity = dict(protocol=plan['sha256'], fixture=target['canonical_id'], league=target['league'])
    else:
        identity = dict(plan=plan['sha256'], fixture=target['canonical_id'])
    admission = read_wrapper(folder/('admit-'+digest(identity)+'.json'),maximum=256*1024)['payload']
    expected = {k: v for k, v in target.items() if k not in ('canonical_id', 'start_ts_utc')}
    if (admission['protocol_sha256'] != plan['sha256']
            or admission['original_snapshot_sha256'] != p['original_snapshot_sha256']
            or admission['target'] != expected
            or type(admission['admitted_at_utc']) is not int
            or not plan['payload']['registered_at_utc'] <= admission['admitted_at_utc'] <= p['prediction_generated_at_utc']):
        raise ValueError('PAIRED_AUDIT_ADMISSION_BINDING')


def components(family,p):
    if family=='adaptive-v2':
        return [(name,c['prediction'],c.get('intervals')) for name,c in p['components'].items()
                if c['status']=='FORECAST_CREATED' and name!='FROZEN_ORIGINAL']
    q = p['candidate']
    return [(q['model'],q,p.get('intervals'))]


def report_protocol_steps(family, folder, labels, now, *, collect_details=False):
    # Each yield is before an atomic validation unit. The caller may suspend
    # without dropping a publication, proof or first-candidate decision.
    yield
    plan = plan_for(family, folder, now)
    pin = plan['sha256']
    if family=='current-assessment':
        registries = (ReadOnlyAssessments(folder/'records'),)
    elif family=='adaptive-v2':
        registries = (ReadOnlyRegistry(folder/'forecasts'), ReadOnlyRegistry(folder/'player-forecasts'))
    else:
        registries = (ReadOnlyRegistry(folder/'forecasts'),)
    first, excluded = {}, Counter()
    density = defaultdict(Counter)
    scanned = 0
    for registry in registries:
        for slot in strict_glob(registry.root, 'first-', '.json'):
            yield
            scanned += 1
            if scanned > MAX_SLOTS or slot.stat().st_size > 65536:
                raise ValueError('PAIRED_AUDIT_PUBLICATION_BUDGET')
            pub = registry.publication(slot)
            ref = pub['forecast']
            if ref['file']!='forecast-'+ref['sha256']+'.json':
                raise ValueError('PAIRED_AUDIT_FORECAST_REFERENCE')
            p = registry.read_asset(ref)
            g = p['fixture']
            league = resolve_league(g['league']).code
            snapshot_sha = p['original_snapshot_sha256']
            label = labels.get((league,g['season'],g['canonical_id'],snapshot_sha))
            if label is None:
                excluded['ORIGINAL_FINAL_NOT_PAIRED'] += 1
                continue
            if collect_details:
                item = density[(league,g['season'],g['canonical_id'])]
                item['publications'] += 1
                item['evidence_refs'] += len(p['assets'])
            if slot.stem!='first-'+digest(dict(fixture=g['canonical_id'],version=p['version'])):
                raise ValueError('PAIRED_AUDIT_PUBLICATION_IDENTITY')
            if family=='current-assessment':
                if p.get('record_type')!=CURRENT_VERSION or p['protocol_sha256']!=pin or not p['version'].startswith(pin+':'):
                    raise ValueError('PAIRED_AUDIT_CURRENT_PROTOCOL_CONFLICT')
                if verify_current_indexed(registry, slot, ref, p, pub) is None:
                    excluded['LATE_CANDIDATE_COMMIT'] += 1
                    continue
            else:
                if ((family=='adaptive-v2' and (p['version']!=pin or p.get('record_type')!='ADAPTIVE_V2_SEPARATE_RESEARCH_NOT_ACTIVE_MODEL'))
                        or (family=='nba-v3' and (p['protocol_sha256']!=pin or p['version']!=plan['payload']['policy']['version']))):
                    raise ValueError('PAIRED_AUDIT_PROTOCOL_CONFLICT')
                check_admission(family,folder,plan,p)
                yield from verify_forward_steps(registry,ref,p,pub)
            tip, generated = g['start_ts_utc'], p['prediction_generated_at_utc']
            archived = pub['first_archived_at_utc']
            if (p['actual'] is not None or p.get('production_enabled') is not False or not p['assets'] or
                    label['fixture_start_utc']!=tip or
                    set(label['provider_fixture_ids'])!=set(g['provider_fixture_ids'])):
                raise ValueError('PAIRED_AUDIT_NATIVE_FIXTURE_CONFLICT')
            if p.get('original_model_digest') and p['original_model_digest']!=label['model_digest']:
                raise ValueError('PAIRED_AUDIT_ORIGINAL_MODEL_CONFLICT')
            issued, durable, final = (label.get(k) for k in
                ('prediction_generated_at_utc','first_archived_at_utc','label_available_utc'))
            if (any(type(v) is not int for v in (issued,durable,generated,archived,tip,final))
                    or not 0<issued<=durable<=generated<=archived<tip-PREMATCH_MINIMUM_LEAD_SECONDS<tip<final<=now
                    or not plan['payload']['registered_at_utc']<=generated):
                excluded['UNPROVEN_TIMELINE_OR_LABEL_AVAILABILITY'] += 1
                continue
            for name, q, bands in components(family,p):
                if q.get('scope')!='REGULATION_ONLY':
                    raise ValueError('PAIRED_AUDIT_CANDIDATE_SCOPE')
                assert_projection(q)
                key = (league,g['season'],label['model_version'],label['model_digest'],name,g['canonical_id'])
                rank = (archived,generated)
                old = first.get(key)
                if old is not None and rank==old[0] and old[1]!=ref['sha256']:
                    raise ValueError('PAIRED_AUDIT_AMBIGUOUS_FIRST_CANDIDATE')
                if old is None or rank<old[0]:
                    first[key] = (rank,ref['sha256'],p,q,bands,label,registry)
    pairs = defaultdict(list)
    fits = {}
    for key,(_,candidate_sha,p,q,bands,label,registry) in first.items():
        yield
        metadata = q.get('metadata', {})
        if candidate_sha not in fits:
            fit = p.get('parameter_fit_cutoff_utc', metadata.get('fit_cutoff_utc'))
            if family == 'current-assessment':
                if PERSISTENT_INDEX.get() is None:
                    registry.validate_assets(p)
                else:
                    for ref in p['assets']:
                        yield
                        registry.verify_asset(ref, native=True)
            if family == 'adaptive-v2' and p.get('model_artifact_sha256'):
                model_refs = [ref for ref in p['assets'] if ref['file'].startswith('model-')]
                if len(model_refs) != 1:
                    raise ValueError('PAIRED_AUDIT_V2_MODEL_REFERENCE')
                model = registry.read_asset(model_refs[0])
                if model['sha256'] != p['model_artifact_sha256'] or digest(model['payload']) != model['sha256']:
                    raise ValueError('PAIRED_AUDIT_V2_MODEL_PIN')
                fit = model['payload']['cutoff_utc']
            if fit is not None and (type(fit) is not int or not 0 < fit <= p['prediction_generated_at_utc']):
                raise ValueError('PAIRED_AUDIT_MODEL_FIT_CLOCK')
            fits[candidate_sha] = fit
        fit = fits[candidate_sha]
        candidate = dict(label,model_version=key[-2],model_digest=pin,prediction=[q['home'],q['away']],
                         predicted_quarters=q.get('quarters'),predicted_halves=q.get('halves'),
                         winner=q.get('winner'),intervals=bands,
                         prediction_generated_at_utc=p['prediction_generated_at_utc'],
                         estimated_possessions=metadata.get('box_pace', metadata.get('pace_mean')),
                         parameter_age_seconds=p['prediction_generated_at_utc']-fit if type(fit) is int else None)
        pairs[key[:-1]].append((candidate,label))
    groups = []
    for (league,season,original,model,name), rows in sorted(pairs.items()):
        yield
        shared = PAIRED_READ_CACHE.get()
        original_rows = [v[1] for v in rows]
        left = shared.original(original_rows) if shared is not None else metrics(original_rows)
        right = metrics([v[0] for v in rows])
        axes = summarize(rows)
        groups.append(dict(league=league,season=season,original=original,original_model_digest=model,
                           candidate=name,n=len(rows),original_total=left['total'],candidate_total=right['total'],
                           original_winner=left.get('winner'),candidate_winner=right.get('winner'),
                           original_period_totals=left.get('period_totals'),candidate_period_totals=right.get('period_totals'),
                           original_half_totals=left.get('half_totals'),candidate_half_totals=right.get('half_totals'),
                           original_total_coverage=left['coverage']['markets'].get('TOTAL'),
                           candidate_total_coverage=right['coverage']['markets'].get('TOTAL'),diagnostics=axes))
    result = dict(family=family,protocol_sha256=pin,publications=scanned,groups=groups,
                  exclusions=dict(excluded),status='PAIRED' if groups else 'NO_MATCHED_PUBLICATIONS')
    if collect_details:
        result['_fixture_details'] = collect_fixture_details(pairs, density)
    return result,pairs


def report_protocol(family, folder, labels, now):
    # Preserve the original synchronous entry point and its complete result.
    steps = report_protocol_steps(family, folder, labels, now)
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


def common_fixture_comparisons(protocols):
    output = []
    # All rows are retained and immutable for this calculation. Repeated
    # intersections often contain the identical original or V2 cohort.
    # Reuse the full validated metrics for exactly the same ordered rows.
    cohort_cache = OrderedDict()

    def cohort_metrics(rows):
        key = tuple(id(row) for row in rows)
        if key in cohort_cache:
            cohort_cache.move_to_end(key)
            return cohort_cache[key]
        result = metrics(rows)
        if len(cohort_cache) >= 128:
            cohort_cache.popitem(last=False)
        cohort_cache[key] = result
        return result

    for meta, v2 in protocols:
        if meta['family']!='adaptive-v2':
            continue
        # Build each V2 fixture index once per protocol, not once for
        # every newer protocol. Keep the original comparison ordering.
        indexes = {identity: {(base['fixture_id'],base['snapshot_sha256']):(score,base)
                              for score,base in rows}
                   for identity,rows in v2.items() if identity[-1]=='PACE_EFFICIENCY'}
        for other, newer in protocols:
            if other['family']=='adaptive-v2':
                continue
            for identity, by_id in indexes.items():
                for key, candidates in newer.items():
                    if key[:-1]!=identity[:-1]:
                        continue
                    shared=[(score,*by_id[(base['fixture_id'],base['snapshot_sha256'])])
                            for score,base in candidates if (base['fixture_id'],base['snapshot_sha256']) in by_id]
                    if not shared:
                        continue
                    original=cohort_metrics([r[2] for r in shared])
                    component=cohort_metrics([r[1] for r in shared])
                    updated=cohort_metrics([r[0] for r in shared])
                    league,season,_,model,_=key
                    output.append(dict(league=league,season=season,original_model_digest=model,n=len(shared),
                        v2_protocol_sha256=meta['protocol_sha256'],candidate_protocol_sha256=other['protocol_sha256'],
                        candidate_family=other['family'],candidate=key[-1],original_total_mae=original['total']['mae'],
                        v2_total_mae=component['total']['mae'],candidate_total_mae=updated['total']['mae'],
                        total_rmse=[m['total']['rmse'] for m in (original,component,updated)],
                        raw_winner_brier=[m.get('winner',{}).get('brier') for m in (original,component,updated)]))
    return output


def audit(root, reader, *, now=None):
    root = local_path(root)
    current = int(time.time()) if now is None else now
    labels,archives = lookup_labels(reader)
    folders = list(protocols(root))
    if len(folders) > MAX_PROTOCOLS:
        raise ValueError('PAIRED_AUDIT_PROTOCOL_SCAN_BUDGET')
    reviews, comparisons = [], []
    for family,folder in folders:
        try:
            result,pairs=report_protocol(family,folder,labels,current)
            reviews.append(result)
            comparisons.append((result,pairs))
        except REPORT_ERRORS as exc:
            reviews.append(dict(family=family,status='FAILED',reason=failure(exc)))
    return dict(format='PAIRED_PUBLISHED_CANDIDATE_AUDIT_V1',archives=archives,protocols=reviews,
                common_fixtures=common_fixture_comparisons(comparisons),scope='REGULATION_ONLY',automatic_promotion=False,fit_performed=False,read_only=True)


def render(report):
    lines = ['ZEYNAL | YAYIMLANMIŞ ADAYLARIN EŞLEŞTİRİLMİŞ HATA DENETİMİ']
    for league, item in report['archives'].items():
        lines.append(f"{league} · uygun sonuçlu maç {item['eligible_fixtures']}" if item['status']=='READ'
                     else f"{league} · Arşiv okunamadı · {item['reason']}")
    for protocol in report['protocols']:
        key = protocol.get('protocol_sha256','')[:12]
        lines.append(f"\n{protocol['family']} {key} · {protocol['status']}")
        if protocol.get('exclusions'):
            lines.append('Ölçüm dışı yayınlar · ' + ' · '.join(
                f'{reason} {count}' for reason, count in sorted(protocol['exclusions'].items())))
        if protocol.get('reason'):
            lines.append(protocol['reason'])
        for row in protocol.get('groups',[]):
            lines.append(f"{row['league']} · {row['candidate']} · {row['n']} maç · "
                         f"Toplam MAE {row['original_total']['mae']:.2f} → {row['candidate_total']['mae']:.2f}")
            q = row['diagnostics']
            lines.append(f"Toplam sapma {q['original_total_bias']:+.2f} → {q['candidate_total_bias']:+.2f} · "
                         f"RMSE {row['original_total']['rmse']:.2f} → {row['candidate_total']['rmse']:.2f}")
    if not report['protocols']:
        lines.append('Yayımlanmış araştırma protokolü bulunamadı.')
    lines.append('\nİlk tahmin · V2 tempo · Diğer aday | Ortak maçlar')
    for row in report['common_fixtures']:
        lines.append(f"{row['league']} · {row['n']} maç · {row['v2_protocol_sha256'][:8]} / "
            f"{row['candidate_protocol_sha256'][:8]} · Toplam MAE {row['original_total_mae']:.2f} / "
            f"{row['v2_total_mae']:.2f} / {row['candidate_total_mae']:.2f}")
    if not report['common_fixtures']:
        lines.append('Üç tahminin de doğrulandığı ortak maç henüz yok.')
    lines.append('Betimsel ölçüm · Normal süre · Her protokol ve ilk tahmin sürümü ayrı')
    return '\n'.join(lines)


def main():
    from hybrid_engine.europe_live import EuropeanRegistry, EuropeanService
    from hybrid_engine.europe_reports import EuropeanReports

    class ReadOnlyEuropeRegistry(EuropeanRegistry):
        def __init__(self,league,path):
            self.root = local_path(path)
            self.league = league

    class ReadOnlyEurope(EuropeanService):
        def __init__(self,league,path):
            self.league=league
            self.registry=ReadOnlyEuropeRegistry(league,path)

    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-directory',type=Path, required=True)
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args()
    root=local_path(args.data_directory)

    class Reader:
        def read(self,league,fixture):
            if league=='NBA':
                return RuntimeLedgerReports(root/'live-nba/nba-hybrid.sqlite').read(league,fixture,summarize=False)
            folder=root/'europe'/league.lower()
            if not folder.is_dir():
                raise ValueError('PAIRED_AUDIT_ARCHIVE_UNAVAILABLE')
            return EuropeanReports(ReadOnlyEurope(league,folder)).read(league,fixture)

    result=audit(root,Reader())
    print(json.dumps(result,ensure_ascii=False,allow_nan=False) if args.json else render(result))


if __name__=='__main__':
    main()
