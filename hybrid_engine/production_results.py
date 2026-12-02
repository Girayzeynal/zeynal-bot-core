"""Opt-in native result collector for the existing verified production ledger.

Code only: no deploy or environment change enables this worker. The existing
release/volume/legacy-schema factory remains the authority for write access.
"""
import asyncio
import time

from hybrid_engine.nba_ledger_settlement import settle
from season_archive_collect import fetch_document


def settle_europe(ledger, *, fetcher=fetch_document):
    """Native results only, one request per due league/season."""
    from core.team_identity import digest
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    from season_archive_inventory import archive_catalog
    # Preserve the service-owned ledger contract. A delegated NBA settlement
    # may support a ledger object without a local path; never substitute a
    # default database or let unavailable European reading abort NBA results.
    try:
        path=getattr(ledger,'path',None)
        if path is None:raise ValueError('EURO_RESULT_LEDGER_PATH_UNAVAILABLE')
        reader=RuntimeLedgerReports(path)
    except (ValueError,TypeError,OSError,AttributeError) as exc:
        return {league:dict(status='ARCHIVE_UNAVAILABLE',settled=0,
            reason='SERVICE_OWNED_LEDGER_PATH_UNAVAILABLE',error_type=type(exc).__name__)
            for league in ('EUROLEAGUE','EUROCUP')}
    now=int(time.time());reports={}
    for league,competition in (('EUROLEAGUE','E'),('EUROCUP','U')):
        try:
            report=reader.read(league,summarize=False)
            if report['status']!='VERIFIED_LIVE_REPORT':
                reports[league]=dict(status=report['status'],settled=0);continue
            due=[x for x in report['forecasts'] if x['actual'] is None and x['fixture_start_utc']<now]
            inserted=0;errors={}
            for season in sorted({x['season'] for x in due}):
                try:
                    year=int(season.split('/')[0])
                    if season!=f'{year}/{year+1}':raise ValueError('EURO_RESULT_SEASON')
                    url=f'https://api-live.euroleague.net/v2/competitions/{competition}/seasons/{competition}{year}/games'
                    x=fetcher('EUROLEAGUE_LIVE',url);at=int(time.time())
                    if x.get('status')!='DOCUMENT_RECEIVED':
                        errors[season]=x.get('status','SOURCE_UNAVAILABLE');continue
                    if (x.get('provider')!='EUROLEAGUE_LIVE' or x.get('source_url')!=url or x.get('http_status')!=200
                        or digest(x['document'])!=x.get('document_sha256')
                        or any(type(x.get(k)) is not int for k in ('observed_at_utc','ingested_at_utc'))
                        or not 0<x['observed_at_utc']<=x['ingested_at_utc']<=at
                        or at-x['observed_at_utc']>300):
                        raise ValueError('EURO_RESULT_RECEIPT_INVALID')
                    catalog=archive_catalog(x['document'],provider='EUROLEAGUE_LIVE',competition_code=competition,
                        season_start_year=year,observed_at_utc=x['observed_at_utc'],ingested_at_utc=x['ingested_at_utc'],
                        regular_season_filter=True)
                    inserted+=ledger.reconcile(catalog,trusted_sha256=catalog['sha256'])
                except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                    errors[season]=type(exc).__name__
            final=reader.read(league,summarize=False)
            reports[league]=dict(status='SOURCE_INCOMPLETE' if errors else 'CHECKED',
                due=len(due),settled=inserted,pending=final.get('pending'),errors=errors)
        except Exception as exc:
            reports[league]=dict(status='FAILED',error_type=type(exc).__name__,settled=0)
    return reports


def collect(service, *, fetcher=fetch_document):
    if service is None or getattr(service,'configuration_error',None):
        return dict(status='ABSTAIN',reason='VERIFIED_RELEASE_SERVICE_NOT_CONFIGURED')
    ledger=getattr(service,'ledger',None)
    if ledger is None:
        factory=getattr(service,'ledger_factory',None)
        ledger=factory() if factory is not None else None
    if ledger is None:return dict(status='ABSTAIN',reason='EXISTING_VERIFIED_LEDGER_NOT_AVAILABLE')
    # Does not call analyze, construct a forecast, or change a snapshot.
    try:nba=settle(ledger,fetcher=fetcher)
    except Exception as exc:nba=dict(status='FAILED',error_type=type(exc).__name__,settled=0)
    europe=settle_europe(ledger,fetcher=fetcher)
    return dict(nba,leagues=dict(NBA=nba,**europe),all_leagues_settled=nba.get('settled',0)+sum(x.get('settled',0) for x in europe.values()))


async def run(app):
    while True:
        try:
            agent=app.bot_data.get('live_data_agent')
            fetcher=agent.result_transport if agent is not None else fetch_document
            result=await asyncio.to_thread(collect,app.bot_data.get('verified_analysis_service'),fetcher=fetcher)
        except asyncio.CancelledError:raise
        except Exception as exc:
            result=dict(status='FAILED',error_type=type(exc).__name__)
        app.bot_data['last_verified_result_poll']=dict(result,completed_at_utc=int(time.time()))
        await asyncio.sleep(300)
