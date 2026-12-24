"""Settle isolated NBA forecasts from fresh native finals; never edit forecasts."""
from datetime import datetime, timedelta
import time
from zoneinfo import ZoneInfo

from core.team_identity import digest
from hybrid_engine.confirmed_nba import read_confirmed_nba as read_confirmed
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog


def settle(ledger, *, fetcher=fetch_document, reports=None):
    """``reports`` builds the validating reader (default: the pinned LedgerReports).

    Default (isolated research/test ledgers): pinned reader plus read_confirmed_nba,
    which by design refuses the production /data archive (local_path guard).
    The manual /sonuclari_guncelle command passes the runtime reader: it is the
    operational reader of the production archive (snapshot hash, commit receipt and
    archive-before-tipoff checks, 1 MB per-record limit), so the due list is taken
    from its verified forecasts instead of the research scan. Writes always go
    through ledger.reconcile, which re-checks every fixture identity.

    Only two readers are accepted: None (research path) or exactly
    RuntimeLedgerReports (production path); anything else is refused, so a future
    caller can never silently select the production path with another reader.
    Known, intended difference: the runtime reader accepts a forecast whose optional
    prediction_generated_at_utc is missing (older records) and checks it only when
    present, while read_confirmed_nba requires it. The due list only selects which
    ESPN dates to fetch; reconcile() decides every write.
    """
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    if reports is not None and reports is not RuntimeLedgerReports:
        raise ValueError('SETTLEMENT_READER_UNSUPPORTED')
    runtime=reports is not None
    if not runtime:
        from ledger_reports import LedgerReports as reports
    initial=reports(ledger.path).read('NBA')  # Validate native outcomes/snapshot indices before any writes.
    if runtime and initial.get('status')!='VERIFIED_LIVE_REPORT':
        # An unavailable archive or missing schema is not "nothing to settle":
        # fail closed before any fetch or write, keeping the reader's own status.
        raise ValueError('SETTLEMENT_ARCHIVE_NOT_VERIFIED:'+str(initial.get('status')))
    if runtime:
        records=[dict(snapshot=dict(fixture_id=r['fixture_id'],fixture_start_utc=r['fixture_start_utc'],season=r['season']),
                      snapshot_sha256=r['snapshot_sha256'])
                 for r in initial.get('forecasts',[]) if r.get('league')=='NBA']
    else:
        records=read_confirmed(ledger.path)
    now=int(time.time())
    pending={(r['fixture_id'],r['snapshot_sha256']) for r in initial.get('forecasts',[]) if r['actual'] is None}
    due=[r for r in records if r['snapshot']['fixture_start_utc']<now and
         (r['snapshot']['fixture_id'],r['snapshot_sha256']) in pending]
    days=set()
    for record in due:
        local=datetime.fromtimestamp(record['snapshot']['fixture_start_utc'],ZoneInfo('America/New_York')).date()
        days.update((local-timedelta(days=1),local,local+timedelta(days=1)))
    inserted=0; unavailable=[];invalid=[];valid_days=0
    for day in sorted(days):
        url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+day.strftime('%Y%m%d')+'&limit=1000'
        try:
            receipt=fetcher('ESPN',url)
            if receipt.get('status')!='DOCUMENT_RECEIVED':
                unavailable.append(day.isoformat());continue
            clock=int(time.time())
            if (receipt.get('provider')!='ESPN' or receipt.get('source_url')!=url or receipt.get('http_status')!=200 or
                digest(receipt['document'])!=receipt.get('document_sha256') or
                any(type(receipt.get(k)) is not int for k in ('observed_at_utc','ingested_at_utc')) or
                not 0<receipt['observed_at_utc']<=receipt['ingested_at_utc']<=clock or clock-receipt['observed_at_utc']>300):
                raise ValueError('SETTLEMENT_NATIVE_RECEIPT_REQUIRED')
            # Parse every season separately; regular-season/native identity checks
            # remain authoritative. A malformed source is not an empty success.
            events=receipt['document']['events']
            if any(type(e.get('season',{}).get('year')) is not int or type(e.get('season',{}).get('type')) is not int for e in events):
                raise ValueError('SETTLEMENT_NATIVE_SEASON_METADATA_REQUIRED')
            for year in sorted({int(r['snapshot']['season'].split('/')[0]) for r in due}):
                # One ledger may retain previous seasons. Never parse a valid
                # 2027 native event as 2026, or let that mismatch starve all finals.
                native=dict(receipt['document'],events=[e for e in events if e['season']['year']==year+1])
                if not native['events']:continue
                bundle=archive_catalog(native,provider='ESPN',season_start_year=year,
                    observed_at_utc=receipt['observed_at_utc'],ingested_at_utc=receipt['ingested_at_utc'],regular_season_filter=True)
                for g in bundle['payload']['fixtures']:
                    if g['completed'] and g['start_ts_utc']>=receipt['observed_at_utc']:
                        raise ValueError('SETTLEMENT_FINAL_BEFORE_TIPOFF')
                inserted+=ledger.reconcile(bundle,trusted_sha256=bundle['sha256'])
            valid_days+=1
        except OSError:
            unavailable.append(day.isoformat())
        except (ValueError,KeyError,TypeError) as exc:
            # A bad day's native document remains rejected, while another day
            # can settle independently. Database errors still stop the worker.
            invalid.append(dict(date=day.isoformat(),error_type=type(exc).__name__))
    if invalid and not valid_days:
        raise ValueError('SETTLEMENT_ALL_NATIVE_DATES_INVALID')
    report=reports(ledger.path).read('NBA')
    return dict(checked=len(records),due=len(due),settled=inserted,pending=report.get('pending'),
                unavailable_dates=unavailable,invalid_dates=invalid,
                status='SOURCE_INCOMPLETE' if unavailable or invalid else 'CHECKED')
