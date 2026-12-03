"""Read-only operational challenger visibility when the pinned reader times out.

This is NOT the preregistered statistical result or a substitute for it.
No source pins, forecast publications, model parameters or experiment files
are altered. Native final and original proof use the existing runtime reader.
"""
from collections import Counter,defaultdict
from datetime import datetime,timezone
import time

from hybrid_engine.challenger_forward import load_plan,POLICY
from hybrid_engine.forward_validation import ForwardRegistry
from hybrid_engine.runtime_reports import RuntimeLedgerReports


def progress_view(ledger,directory):
    plan=load_plan(directory)
    records=ForwardRegistry(directory/'forecasts').records()
    report=dict(status='ABSTAIN',reason='PINNED_PROGRESS_SQLITE_INTERRUPT',
        operational_status='RUNTIME_DESCRIPTIVE_ONLY',protocol_sha256=plan['sha256'],
        official_statistical_gate='NOT_EVALUATED',settled=0,pending=0,groups=[],
        automatic_promotion=False,production_changed=False)
    if not records:
        report['label_status']='NOT_REQUIRED_EMPTY_REGISTERED_COHORT'
        return report
    rows=RuntimeLedgerReports(ledger).read('NBA',summarize=False)
    if rows['status']!='VERIFIED_LIVE_REPORT':
        raise ValueError('CHALLENGER_RUNTIME_NATIVE_ARCHIVE_UNVERIFIED')
    by_pin={r['snapshot_sha256']:r for r in rows['forecasts']}
    exclusions=Counter();groups=defaultdict(list);now=int(time.time())
    for item in records:
        p=item['payload'];pub=item['publication'];key=p['original_snapshot_sha256']
        if p['version']!=plan['sha256']:raise ValueError('CHALLENGER_RECORD_PROTOCOL_CONFLICT')
        r=by_pin.get(key)
        if r is None or p['fixture']['canonical_id']!=r['fixture_id'] or p['fixture']['start_ts_utc']!=r['fixture_start_utc']:
            raise ValueError('CHALLENGER_RESULT_ORIGINAL_IDENTITY')
        e=p['experiment']
        if (e['snapshot_sha256']!=key or p['original_input_cutoff_utc']!=e['prediction_cutoff_utc']
            or e['history_available_max_utc']>p['original_input_cutoff_utc']
            or not plan['payload']['registered_at_utc']<=p['original_input_cutoff_utc']<=p['prediction_generated_at_utc']<=pub['first_archived_at_utc']<r['fixture_start_utc']
            or not pub['eligible_for_prospective_audit']):
            exclusions['PROTOCOL_OR_PREMATCH_CLOCK_FAILED']+=1
            continue
        if r['actual'] is None or r['label_available_utc']>now:
            report['pending']+=1
            continue
        report['settled']+=1
        if all(e['components'][name]['status']=='AVAILABLE' for name in (POLICY['baseline'],POLICY['primary'])):
            group=(r['league'],r['season'],r['model_digest'],r['model_version'])
            groups[group].append(r['fixture_start_utc'])
    for (league,season,model,version),values in sorted(groups.items()):
        report['groups'].append(dict(cohort=dict(league=league,season=season,
            original_model_digest=model,original_model_version=version),matched=len(values),
            day_clusters=len({datetime.fromtimestamp(v,timezone.utc).date() for v in values}),
            gate='NOT_EVALUATED_RUNTIME_DESCRIPTIVE_ONLY'))
    report.update(label_status='NATIVE_FINALS_VALIDATED',exclusions=dict(exclusions))
    return report
