"""Opt-in native result collector for the existing verified production ledger.

Enabled only by ZEYNAL_VERIFIED_RESULT_POLL=1 (main.py). Each round runs the same two
settlement paths as /sonuclari_guncelle, NBA and both Europe leagues, through the
operational archive reader: the research reader refuses /data by design, so it can
never settle the production archive. One league's failure never stops the others.
The existing release/volume/legacy-schema factory remains the authority for write
access; no forecast is constructed, and no snapshot or existing result is changed.
"""
import asyncio
import logging
import time

from hybrid_engine.manual_result_settlement import (
    EUROPE_NAMES, SettlementFailed, _LOCK, run_europe_settlement, run_settlement)
from season_archive_collect import fetch_document

LOG=logging.getLogger(__name__)
# Finals are final: half an hour is soon enough, and a postponed game that stays due
# must not make the official sources answer the same question every few minutes.
POLL_SECONDS=1800


def _failure(exc):
    cause=exc.cause if isinstance(exc,SettlementFailed) else exc
    text=str(cause)
    code=text if text.isascii() and text.isupper() and len(text)<80 and text.replace('_','').replace(':','').isalnum() else None
    return dict(status='FAILED',error_type=code or type(cause).__name__,settled=getattr(exc,'written',0))


def collect(service, *, fetcher=fetch_document):
    """One round: totals over the leagues, plus each league's own result under ``leagues``."""
    if service is None or getattr(service,'configuration_error',None):
        return dict(status='ABSTAIN',reason='VERIFIED_RELEASE_SERVICE_NOT_CONFIGURED')
    leagues={}
    for league in ('NBA',*EUROPE_NAMES):
        try:
            result=(run_settlement(service,fetcher=fetcher) if league=='NBA'
                    else run_europe_settlement(service,league,fetcher=fetcher))
        except Exception as exc:
            result=_failure(exc)
            LOG.warning('verified result poll failed league=%s reason=%s',league,result['error_type'])
        if result.get('status')=='ABSTAIN':return result      # the shared ledger is unavailable for every league
        leagues[league]=result
    failed=[f"{league}:{r['error_type']}" for league,r in leagues.items() if r['status']=='FAILED']
    statuses={r['status'] for r in leagues.values()}
    out=dict(status='FAILED' if failed else 'SOURCE_INCOMPLETE' if 'SOURCE_INCOMPLETE' in statuses else 'CHECKED',
             settled=sum(r.get('settled') or 0 for r in leagues.values()),
             pending=sum(r.get('pending') or 0 for r in leagues.values()),leagues=leagues)
    if failed:out['error_type']=' '.join(failed)
    return out


async def run(app):
    while True:
        try:
            # Never at the same time as a user's /sonuclari_guncelle in this process.
            async with _LOCK:
                result=await asyncio.to_thread(collect,app.bot_data.get('verified_analysis_service'))
        except asyncio.CancelledError:raise
        except Exception as exc:
            result=dict(status='FAILED',error_type=type(exc).__name__)
        app.bot_data['last_verified_result_poll']=dict(result,completed_at_utc=int(time.time()))
        await asyncio.sleep(POLL_SECONDS)
