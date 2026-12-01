"""Verify prospective NBA minutes for the existing factor and period models."""
import json
import re

from core.team_identity import digest
from hybrid_engine.data import Abstain, local_path
from hybrid_engine.player_inputs import validate_witness
from hybrid_engine.player_minutes import MinutesArchive, validate_minutes
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

SOURCE = 'CORROBORATED_PREMATCH_MINUTES'


def current_rotation(folder, snapshot, projection_pin, *, asof_utc):
    if not isinstance(projection_pin, str) or not re.fullmatch('[0-9a-f]{64}', projection_pin):
        raise ValueError('ROTATION_MINUTES_PIN_FORMAT')
    folder = local_path(folder)
    archive = MinutesArchive(folder/'minutes')
    pub = archive.read(archive.root/('minutes-'+projection_pin+'.json'))
    fixture = {k: snapshot[k] for k in ('fixture_id','league','season','fixture_start_utc')}
    fixture.update({side+'_team_id': snapshot[side]['provider_id'] for side in ('home','away')})
    p = validate_minutes(pub['projection'], asof_utc=asof_utc, fixture=fixture)
    if p['original_snapshot_sha256'] != digest(snapshot):
        raise ValueError('ROTATION_MINUTES_ORIGINAL_SNAPSHOT_CONFLICT')
    if not (snapshot['prediction_generated_at_utc'] <= p['generated_at_utc']
            <= pub['first_archived_at_utc'] <= asof_utc
            < fixture['fixture_start_utc'] - PREMATCH_MINIMUM_LEAD_SECONDS):
        raise Abstain('ROTATION_MINUTES_ARCHIVE_CLOCK')
    validate_witness(pub, folder)
    review_file = local_path(folder/('inputs-'+projection_pin+'.json'))
    if review_file.stat().st_size > 16*1024*1024:
        raise ValueError('ROTATION_MINUTES_REVIEW_SIZE')
    review = json.loads(review_file.read_text())['payload']['review']
    if digest(review) != p['source_review_sha256']:
        raise ValueError('ROTATION_MINUTES_REVIEW_PIN')
    valid_until = min(review['valid_until_utc'], fixture['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS)
    if not p['generated_at_utc'] <= asof_utc < valid_until:
        raise Abstain('ROTATION_MINUTES_REVIEW_EXPIRED')
    return ([{row['player_id']: row['expected_minutes'] for row in p[side]}
             for side in ('home','away')], valid_until)


def first_projection_pins(folder, originals):
    """Select the first preserved minute package for each exact original."""
    folder = local_path(folder)/'minutes'
    if not folder.is_dir():
        return {}
    archive=MinutesArchive(folder)
    selected={}
    conflicts=set()
    for count,path in enumerate(folder.glob('minutes-*.json'),1):
        if count>2048:
            raise ValueError('ROTATION_MINUTES_ARCHIVE_BUDGET')
        try:
            pub=archive.read(path)
        except (ValueError,TypeError,KeyError,OSError):
            continue
        p = pub['projection']
        payload=p['payload']
        key=(payload['fixture_id'],payload['original_snapshot_sha256'])
        if key not in originals or payload['league']!='NBA':
            continue
        stamp=pub['first_archived_at_utc']
        prior=selected.get(key)
        if prior is None or stamp<prior[1]:
            selected[key]=(p['sha256'],stamp)
            conflicts.discard(key)
        elif stamp==prior[1] and p['sha256']!=prior[0]:
            conflicts.add(key)
    return {key:item for key,item in selected.items() if key not in conflicts}


def first_projection_pin(folder, snapshot):
    key=(snapshot['fixture_id'],digest(snapshot))
    item=first_projection_pins(folder,{key}).get(key)
    return item[0] if item else None


def latest_projection_pins(folder, originals, *, asof_utc):
    """Select a currently valid source package without replacing the first training record.

    This is a bounded locator scan. current_rotation still independently replays
    the entire minute witness before using it as a score input.
    """
    root=local_path(folder)
    if not (root/'minutes').is_dir():return {}
    archive=MinutesArchive(root/'minutes')
    selected={}
    conflicts=set()
    for count,path in enumerate(archive.root.glob('minutes-*.json'),1):
        if count>2048:raise ValueError('ROTATION_MINUTES_ARCHIVE_BUDGET')
        try:
            pub=archive.read(path)
            wrapped=pub['projection'];p=wrapped['payload'];pin=wrapped['sha256']
            key=(p['fixture_id'],p['original_snapshot_sha256'])
            stamp=pub['first_archived_at_utc']
            if key not in originals or not stamp<=asof_utc<p['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:
                continue
            witness=root/('inputs-'+pin+'.json')
            if witness.stat().st_size>16*1024*1024:continue
            w=json.loads(witness.read_text());b=w['payload'];review=b['review']
            if (digest(b)!=w['sha256'] or b['projection_sha256']!=pin or
                    digest(review)!=p['source_review_sha256'] or
                    not p['generated_at_utc']<=stamp<=asof_utc<review['valid_until_utc']):
                continue
            old=selected.get(key)
            if old is None or stamp>old[1]:
                selected[key]=(pin,stamp);conflicts.discard(key)
            elif stamp==old[1] and old[0]!=pin:conflicts.add(key)
        except (ValueError,KeyError,TypeError,OSError):continue
    return {k:v for k,v in selected.items() if k not in conflicts}
