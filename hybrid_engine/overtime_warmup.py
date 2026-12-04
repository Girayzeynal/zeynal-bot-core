"""Prepare the existing NBA overtime fit outside score and Telegram work."""

import asyncio
from datetime import datetime, timezone
import time

from hybrid_engine.data import Abstain
from hybrid_engine.isolated_execution import optional_source_thread
from hybrid_engine.overtime_archive_continuation import OvertimeArchiveContinuation
from hybrid_engine.overtime_market_input import FIT_SLOT_SECONDS
from hybrid_engine.overtime_research import fit


class NBAOvertimeWarmup:
    def __init__(self, assessments, *, clock=time.time):
        self.assessments = assessments
        self.clock = clock
        self.status = 'WAITING'
        self.scan = None

    @staticmethod
    def _slot(cutoff):
        date = datetime.fromtimestamp(cutoff, timezone.utc)
        year = date.year - (date.month < 7)
        return f'{year}/{year+1}', cutoff // FIT_SLOT_SECONDS

    def _fit(self, cutoff, year):
        if self.scan is None or self._slot(self.scan.cutoff)!=self._slot(cutoff):
            self.scan=OvertimeArchiveContinuation(self.assessments.worker.store,'NBA',year,cutoff)
        rows=self.scan.advance()
        if rows is None:return None
        # Fit only after the full frozen inventory has passed native validation.
        original_cutoff=self.scan.cutoff
        self.scan=None
        return fit(rows,cutoff_utc=original_cutoff)

    async def tick(self):
        cutoff = int(self.clock())
        key = self._slot(cutoff)
        cache = self.assessments.overtime_fits
        if cache.get('NBA', ())[:2] == key:
            self.scan=None
            self.status = 'READY'
            return
        self.status = 'READING_ARCHIVE'
        try:
            model = await optional_source_thread(self._fit, cutoff, int(key[0][:4]))
        except (asyncio.TimeoutError, TimeoutError):
            self.scan=None
            self.status = 'ARCHIVE_TIMEOUT'
            return
        except Abstain:
            self.scan=None
            self.status = 'INSUFFICIENT_NATIVE_HISTORY'
            return
        except (ValueError, KeyError, TypeError, OSError):
            self.scan=None
            self.status = 'ARCHIVE_UNAVAILABLE'
            return
        if self._slot(int(self.clock())) != key:
            self.scan=None
            self.status = 'SLOT_CHANGED'
            return
        if model is None:
            self.status='ARCHIVE_CONTINUATION_PENDING'
            return
        if cache.get('NBA', ())[:2] != key:
            cache['NBA'] = (*key,model)
        self.status = 'READY'

    async def run(self):
        await asyncio.sleep(10)
        while True:
            await self.tick()
            await asyncio.sleep(5 if self.status=='ARCHIVE_CONTINUATION_PENDING' else 300)

    def render(self):
        return 'NBA uzatma geçmişi · '+{
            'WAITING':'Hazırlık bekleniyor',
            'READING_ARCHIVE':'Resmî geçmiş okunuyor',
            'ARCHIVE_CONTINUATION_PENDING':'Geçmiş paketler halinde doğrulanıyor; henüz model yok',
            'READY':'Mevcut model için geçmiş hazır',
            'ARCHIVE_TIMEOUT':'Geçmiş okuması zaman aşımına uğradı',
            'INSUFFICIENT_NATIVE_HISTORY':'Doğrulanmış uzatma geçmişi yetersiz',
            'ARCHIVE_UNAVAILABLE':'Geçmiş kayıtları doğrulanamadı',
            'SLOT_CHANGED':'Yeni hazırlık dönemi bekleniyor',
        }[self.status]
