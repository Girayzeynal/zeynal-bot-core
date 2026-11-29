"""Resolve one archived model revision for a Telegram analysis."""
import asyncio
import logging
from dataclasses import dataclass

from core.team_identity import digest

READ_SECONDS = 2.0
UNBOUND = object()


@dataclass(frozen=True)
class AssessmentReference:
    version: str
    sha256: str


@dataclass(frozen=True)
class AssessmentSelection:
    record: dict | None = None
    issue: str | None = None

    @property
    def reference(self):
        if self.record is None or not self.record.get('version'):
            return None
        return AssessmentReference(self.record['version'], digest(self.record))


async def select_assessment(reader, context, *, timeout=READ_SECONDS):
    read = getattr(reader, 'latest_display', None)
    if not callable(read):
        read = reader.latest
    try:
        record = await asyncio.wait_for(asyncio.to_thread(read, context), timeout=timeout)
    except (ValueError, KeyError, TypeError, OSError, asyncio.TimeoutError, TimeoutError) as exc:
        logging.getLogger(__name__).warning('Current assessment lookup failed: %s', type(exc).__name__)
        issue = ('CURRENT_READ_TIMEOUT' if isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                 else 'CURRENT_RESEARCH_RECORD_UNAVAILABLE')
        return AssessmentSelection(issue=issue)
    return AssessmentSelection(record)
