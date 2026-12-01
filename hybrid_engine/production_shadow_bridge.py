"""Optional NBA research after production delivery; no promotion or ledger edits."""
import asyncio
import time
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS


async def run_shadow(service, production, league, day, home, away, *, clock=time.time):
    """Return separate research parts only for the same prospective fixture."""
    if service is None or league.upper() != 'NBA':
        return {'status': 'NOT_ENABLED'}
    p = production.get('snapshot') or {}
    fixture, start = p.get('fixture_id'), p.get('fixture_start_utc')
    if (production.get('status') != 'ANALYSIS_OK' or p.get('league') != 'NBA'
            or not fixture or type(start) is not int or p.get('scope') != 'REGULATION_ONLY'):
        return {'status': 'PRODUCTION_FIXTURE_UNAVAILABLE'}
    # Reserve the entire research service budget plus the publication boundary.
    if start - clock() <= PREMATCH_MINIMUM_LEAD_SECONDS + 90:
        return {'status': 'PREMATCH_WINDOW_TOO_SHORT'}
    try:
        research = await service.analyze(league, day, home, away)
        if research.get('status') != 'ANALYSIS_OK':
            return {'status': 'RESEARCH_ABSTAIN'}
        r = research.get('snapshot') or {}
        if (r.get('production') is not False or r.get('league') != 'NBA'
                or r.get('fixture_id') != fixture or r.get('fixture_start_utc') != start
                or r.get('scope') != p['scope']):
            return {'status': 'RESEARCH_IDENTITY_MISMATCH'}
        if start - clock() <= PREMATCH_MINIMUM_LEAD_SECONDS:
            return {'status': 'PREMATCH_WINDOW_CLOSED'}
        parts = list(research.get('html_parts') or [research['html']])
        if not parts or any(not isinstance(part, str) or not part for part in parts):
            return {'status': 'RESEARCH_INVALID_REPORT'}
        banner = ('ARAŞTIRMA MODU — ÜRETİM TAHMİNİ DEĞİL — KALİBRE EDİLMEDİ\n'
                  'Ayrı veri kesiti; eşleştirilmiş performans kanıtı değildir.\n')
        parts = [banner + part for part in parts]
        if any(len(part.encode('utf-16-le'))//2 > 4096 for part in parts):
            return {'status': 'RESEARCH_MESSAGE_BUDGET'}
        return {'status': 'RESEARCH_REPORT_READY', 'parts': parts}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return {'status': 'RESEARCH_FAILED', 'error_type': type(exc).__name__}
