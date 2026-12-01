"""Prepare the existing NBA overtime fit outside score and Telegram work."""

import asyncio
from datetime import datetime, timezone
import time

from hybrid_engine.data import Abstain
from hybrid_engine.isolated_execution import optional_source_thread
from hybrid_engine.overtime_archive_audit import earliest_rows
from hybrid_engine.overtime_market_input import FIT_SLOT_SECONDS
from hybrid_engine.overtime_research import fit


class NBAOvertimeWarmup:
    def __init__(self, assessments, *, clock=time.time):
        self.assessments = assessments
        self.clock = clock
        self.status = 'WAITING'

    @staticmethod
    def _slot(cutoff):
        date = datetime.fromtimestamp(cutoff, timezone.utc)
        year = date.year - (date.month < 7)
        return f'{year}/{year+1}', cutoff // FIT_SLOT_SECONDS

    def _fit(self, cutoff, year):
        deadline = time.monotonic()+25
        rows, _, _ = earliest_rows(self.assessments.worker.store, 'NBA', year, cutoff,
                                    deadline=deadline)
        if time.monotonic() >= deadline:
            raise TimeoutError('OVERTIME_ARCHIVE_READ_DEADLINE')
        model = fit(rows, cutoff_utc=cutoff)
        if time.monotonic() >= deadline:
            raise TimeoutError('OVERTIME_ARCHIVE_READ_DEADLINE')
        return model

    async def tick(self):
        cutoff = int(self.clock())
        key = self._slot(cutoff)
        cache = self.assessments.overtime_fits
        if cache.get('NBA', ())[:2] == key:
            self.status = 'READY'
            return
        self.status = 'READING_ARCHIVE'
        try:
            model = await optional_source_thread(self._fit, cutoff, int(key[0][:4]))
        except (asyncio.TimeoutError, TimeoutError):
            self.status = 'ARCHIVE_TIMEOUT'
            return
        except Abstain:
            self.status = 'INSUFFICIENT_NATIVE_HISTORY'
            return
        except (ValueError, KeyError, TypeError, OSError):
            self.status = 'ARCHIVE_UNAVAILABLE'
            return
        if self._slot(int(self.clock())) != key:
            self.status = 'SLOT_CHANGED'
            return
        if cache.get('NBA', ())[:2] != key:
            cache['NBA'] = (*key,model)
        self.status = 'READY'

    async def run(self):
        await asyncio.sleep(10)
        while True:
            await self.tick()
            await asyncio.sleep(300)

    def render(self):
        return 'NBA uzatma geçmişi · '+{
            'WAITING':'Hazırlık bekleniyor',
            'READING_ARCHIVE':'Resmî geçmiş okunuyor',
            'READY':'Mevcut model için geçmiş hazır',
            'ARCHIVE_TIMEOUT':'Geçmiş okuması zaman aşımına uğradı',
            'INSUFFICIENT_NATIVE_HISTORY':'Doğrulanmış uzatma geçmişi yetersiz',
            'ARCHIVE_UNAVAILABLE':'Geçmiş kayıtları doğrulanamadı',
            'SLOT_CHANGED':'Yeni hazırlık dönemi bekleniyor',
        }[self.status]
