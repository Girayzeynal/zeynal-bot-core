"""Production evidence profile layered over the immutable research audit."""
from contextlib import closing
import sqlite3

from core.team_identity import digest
from hybrid_engine.archive_audit import audit_ledger as _research_audit
from hybrid_engine.data import local_path
from ledger_reports import LedgerReports
from live_analysis_ledger import LiveAnalysisLedger


def _production_profile(payload):
    return (payload.get('record_type') == 'LIVE_PREMATCH_PREDICTION' and
        payload.get('evaluation_class') == 'LIVE_RECORDED' and
        payload.get('model_version') == 'FAZ13_SCORE_MATCHUP_PERIODS_V1' and
        isinstance(payload.get('input_clocks'), list) and
        isinstance(payload.get('source_digest'), str))


def _receipt_metadata(payload, created):
    pins = payload.get('input_clocks')
    if type(pins) is not list or not pins or digest(pins) != payload.get('source_digest'):
        raise ValueError('PRODUCTION_SOURCE_DIGEST_MISMATCH')
    for pin in pins:
        if type(pin) is not dict:
            raise ValueError('PRODUCTION_SOURCE_RECEIPT_INVALID')
        url = pin.get('source_url', pin.get('url'))
        sha = pin.get('document_sha256')
        observed, ingested = pin.get('observed_at_utc'), pin.get('ingested_at_utc')
        if (type(url) is not str or not url.startswith('https://') or
            type(sha) is not str or len(sha) != 64 or
            any(ch not in '0123456789abcdef' for ch in sha.lower()) or
            type(observed) is not int or type(ingested) is not int or
            not 0 < observed <= ingested <= created):
            raise ValueError('PRODUCTION_SOURCE_RECEIPT_INVALID')
        if 'http_status' in pin and pin['http_status'] != 200:
            raise ValueError('PRODUCTION_SOURCE_HTTP_STATUS_INVALID')
        if 'provider' in pin and (type(pin['provider']) is not str or not pin['provider']):
            raise ValueError('PRODUCTION_SOURCE_PROVIDER_INVALID')
    return dict(status='METADATA_PINNED_RAW_DOCUMENT_NOT_REPLAY_VERIFIED',
        receipt_count=len(pins), source_digest=payload['source_digest'],
        source_receipt_metadata_verified=True, raw_document_replay_verified=False)


def audit_ledger(path, *, assets_directory=None):
    path = local_path(path)
    report = _research_audit(path, assets_directory=assets_directory)
    by_key = {(row['fixture_id'], row['model_digest']): row for row in report['rows']}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        for league, fixture_id, model_digest, created, raw, pin in db.execute(
            "SELECT league,fixture_id,model_digest,created_utc,payload,sha256 "
            "FROM live_analysis_snapshots WHERE league='NBA'"):
            row = by_key.get((fixture_id, model_digest))
            if row is None or raw is None:
                continue
            try:
                payload = LiveAnalysisLedger._decode(raw, pin, expected=(league, fixture_id, model_digest))
                if created != payload.get('created_at_utc') or not _production_profile(payload):
                    continue
                source = _receipt_metadata(payload, payload['created_at_utc'])
                row['findings'] = [item for item in row['findings']
                    if item != 'GENERATION_CLOCK_SEPARATELY_UNRECORDED']
                generated = payload.get('prediction_generated_at_utc')
                row['generation_clock_status'] = (
                    'LEGACY_GENERATION_CLOCK_UNRECORDED' if generated is None else
                    'RECORDED_AND_PRETIPOFF' if type(generated) is int and
                    0 < generated <= payload['created_at_utc'] < payload['fixture_start_utc'] else 'INVALID')
                if row['generation_clock_status'] == 'INVALID':
                    row['findings'].append('INVALID_OR_POSTTIPOFF_GENERATION')
                row['audit_profile'] = 'PRODUCTION_VERIFIED_ANALYSIS'
                row['source_audit'] = source
                row['source_audit_status'] = source['status']
            except (ValueError, KeyError, TypeError):
                row['audit_profile'] = 'PRODUCTION_VERIFIED_ANALYSIS'
                row['source_audit_status'] = 'BLOCKED_PRODUCTION_RECEIPT_VALIDATION'
    if report.get('performance') is None:
        try:
            LedgerReports(path).read('NBA')
        except Exception as exc:
            reason = str(exc)
            reason_code = reason if reason.isascii() and reason.replace('_', '').isalnum() else 'UNCLASSIFIED_VALIDATION_ERROR'
            found = False
            for item in report['issues']:
                if item.get('code') == 'LIVE_REPORT_REFUSED':
                    item['reason_code'] = reason_code
                    item['error_type'] = type(exc).__name__
                    found = True
            if not found:
                report['issues'].append(dict(code='LIVE_REPORT_REFUSED',
                    reason_code=reason_code, error_type=type(exc).__name__))
    return report
