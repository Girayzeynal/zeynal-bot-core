"""Isolated successor for an intact, previously registered challenger study.

Never modify, copy, retime or admit old forecasts under a different protocol.
Only explicitly approved read-only SQL reader source changes are eligible.
The original strict load_plan(), model, admission and statistical policy stay intact.
"""
import json
import re
import time
from pathlib import Path

from core.team_identity import digest
from hybrid_engine.challenger_forward import FORMAT, POLICY, load_plan, register
from hybrid_engine.challenger_review import source_pins
from hybrid_engine.data import local_path
from hybrid_engine.europe_prematch import publication_lock
from hybrid_engine.research_protocol_namespace import namespace


class ProtocolTransitionError(ValueError):
    pass


def resolve_protocol(legacy, root):
    """Return (path, transition metadata), or abstain without changing old data."""
    legacy=local_path(legacy)
    try:
        plan=load_plan(legacy)
        return legacy,dict(status='ORIGINAL_PROTOCOL_VALID',protocol_sha256=plan['sha256'])
    except ValueError:
        pass
    paths=list(legacy.glob('plan-*.json'))
    if len(paths)!=1:
        raise ProtocolTransitionError('CHALLENGER_EXISTING_REGISTRATION_REQUIRED')
    path=paths[0]
    if path.is_symlink() or not path.is_file() or path.stat().st_size>128*1024:
        raise ProtocolTransitionError('CHALLENGER_LEGACY_PLAN_INVALID')
    w=json.loads(path.read_text());p=w['payload']
    now=int(time.time());pins=source_pins();old=p.get('source_pins')
    if (w['sha256']!=digest(p) or path.stem!='plan-'+w['sha256']
            or p.get('format')!=FORMAT or p.get('policy')!=POLICY
            or p.get('production_enabled') is not False
            or type(p.get('registered_at_utc')) is not int
            or not 0<p['registered_at_utc']<=now
            or not isinstance(old,dict) or set(old)!=set(pins)
            or any(not isinstance(v,str) or not re.fullmatch('[0-9a-f]{64}',v) for v in old.values())):
        raise ProtocolTransitionError('CHALLENGER_LEGACY_PLAN_INVALID')
    changed=sorted(k for k in pins if pins[k]!=old[k])
    if not changed or not set(changed)<= {'../ledger_reports.py','forward_nba_results.py'}:
        raise ProtocolTransitionError('CHALLENGER_UNAPPROVED_PROTOCOL_CHANGE')
    target=namespace(root,'nba-challenger',policy=POLICY,source_pins=pins)
    target.mkdir(parents=True,exist_ok=True)
    with publication_lock(target):
        successor,created=register(target)
        if successor['payload']['registered_at_utc']<p['registered_at_utc']:
            raise ProtocolTransitionError('CHALLENGER_SUCCESSOR_CLOCK_CONFLICT')
        if successor['sha256']==w['sha256'] or successor['payload']['source_pins']!=pins:
            raise ProtocolTransitionError('CHALLENGER_SUCCESSOR_PIN_CONFLICT')
    return target,dict(status='NEW_PROTOCOL_SEPARATE_COHORT',
        previous_protocol_sha256=w['sha256'],protocol_sha256=successor['sha256'],
        registered_at_utc=successor['payload']['registered_at_utc'],
        changed_sources=changed,created=created,legacy_records_reclassified=False,
        original_forecasts_changed=False)
