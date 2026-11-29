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


def first_projection_pin(folder, snapshot):
    folder = local_path(folder)/'minutes'
    if not folder.is_dir():
        return None
    if sum(1 for _ in folder.glob('minutes-*.json')) > 2048:
        raise ValueError('ROTATION_MINUTES_ARCHIVE_BUDGET')
    for pub in MinutesArchive(folder).first():
        p = pub['projection']
        if p['payload']['fixture_id'] == snapshot['fixture_id'] and p['payload']['league'] == 'NBA':
            return p['sha256']
    return None
