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
    def __init__(self, assessments, *, clock=time.time, rotation_store=None, rotation_cache=None):
        self.assessments = assessments
        if (rotation_store is None)!=(rotation_cache is None):
            raise ValueError('OVERTIME_ROTATION_STORE_AND_CACHE_REQUIRED')
        # Rotation has a narrower native source allowlist. Its published fit
        # must come from that exact store, never from an assessment cache miss.
        self.store = assessments.worker.store if rotation_store is None else rotation_store
        self.rotation_cache = rotation_cache
        self.clock = clock
        self.status = 'WAITING'
        self.scan = None
        self.last_slice = None
        self.last_reason = None
        self.operational_journal=None

    @staticmethod
    def _slot(cutoff):
        date = datetime.fromtimestamp(cutoff, timezone.utc)
        year = date.year - (date.month < 7)
        return f'{year}/{year+1}', cutoff // FIT_SLOT_SECONDS

    def _fit(self, cutoff, year):
        self.last_slice = None
        started = time.monotonic()
        if self.scan is not None and self._slot(self.scan.cutoff)!=self._slot(cutoff):
            self.last_reason = 'SLOT_CHANGED_BEFORE_SLICE'
        if self.scan is None or self._slot(self.scan.cutoff)!=self._slot(cutoff):
            self.scan=OvertimeArchiveContinuation(self.store,'NBA',year,cutoff)
            if self.operational_journal is not None:
                from hybrid_engine.overtime_runtime_checkpoint import restore, NAME
                saved=self.operational_journal.load_checkpoint(NAME)
                if saved is not None:
                    previous=saved.get('scope') or {}
                    old=previous.get('cutoff')
                    if type(old) is int and old<=cutoff and self._slot(old)==self._slot(cutoff):
                        candidate=OvertimeArchiveContinuation(self.store,'NBA',year,old)
                        if restore(self.operational_journal,candidate):self.scan=candidate
        try:
            rows=self.scan.advance()
        finally:
            # In-memory scalar diagnostics only; no new source or archive reads.
            scan=self.scan
            position=getattr(scan,'position',None)
            refs=getattr(scan,'refs',None)
            if type(position) is int and isinstance(refs,tuple) and 0<=position<=len(refs):
                self.last_slice=dict(position=position,total=len(refs),cutoff=scan.cutoff,
                                     seconds=round(time.monotonic()-started,3))
        if self.operational_journal is not None:
            from hybrid_engine.overtime_runtime_checkpoint import save
            self.last_checkpoint_sha256=save(self.operational_journal,self.scan)
        if rows is None:return None
        # Fit only after the full frozen inventory has passed native validation.
        original_cutoff=self.scan.cutoff
        self.scan=None
        return fit(rows,cutoff_utc=original_cutoff)

    async def tick(self):
        cutoff = int(self.clock())
        key = self._slot(cutoff)
        cache = self.assessments.overtime_fits if self.rotation_cache is None else self.rotation_cache
        if cache.get('NBA', ())[:2] == key:
            self.scan=None
            self.status = 'READY'
            return
        self.status = 'READING_ARCHIVE'
        self.last_reason = None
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
        except (ValueError, KeyError, TypeError, OSError) as exc:
            # Expose only bounded known diagnostic codes, never arbitrary text.
            reason=str(exc) if isinstance(exc,ValueError) else None
            self.last_reason=reason if reason in (
                'OVERTIME_ARCHIVE_INVENTORY_CHANGED','OVERTIME_NATIVE_CATALOG_PIN',
                'OVERTIME_ARCHIVE_SCOPE_CONFLICT','OVERTIME_COHORT_BUDGET',
                'ADAPTIVE_FEED_BUDGET') else type(exc).__name__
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
        # Only the full verified scan can publish to the dedicated rotation
        # cache. An assessment's independent cold read cannot populate it.
        if self.rotation_cache is not None and self.assessments.overtime_fits.get('NBA', ())[:2] != key:
            self.assessments.overtime_fits['NBA'] = cache['NBA']
        self.status = 'READY'

    async def run(self):
        await asyncio.sleep(10)
        while True:
            if self.operational_journal is None:await self.tick()
            else:await self.operational_journal.periodic('overtime_history_verifier',self.tick,asynchronous=True,
                reporter=self.operational_report)
            await asyncio.sleep(5 if self.status=='ARCHIVE_CONTINUATION_PENDING' else 300)

    def operational_report(self):
        r=dict(status=self.status,reason=self.last_reason)
        if self.last_slice is not None:
            p=self.last_slice;r.update(cursor=p['position'],total_references=p['total'],cutoff_utc=p['cutoff'])
            if getattr(self,'last_checkpoint_sha256',None):r['checkpoint_sha256']=self.last_checkpoint_sha256
        return r

    def render(self):
        text='NBA uzatma geçmişi · '+{
            'WAITING':'Hazırlık bekleniyor',
            'READING_ARCHIVE':'Resmî geçmiş okunuyor',
            'ARCHIVE_CONTINUATION_PENDING':'Geçmiş paketler halinde doğrulanıyor; henüz model yok',
            'READY':'Mevcut model için geçmiş hazır',
            'ARCHIVE_TIMEOUT':'Geçmiş okuması zaman aşımına uğradı',
            'INSUFFICIENT_NATIVE_HISTORY':'Doğrulanmış uzatma geçmişi yetersiz',
            'ARCHIVE_UNAVAILABLE':'Geçmiş kayıtları doğrulanamadı',
            'SLOT_CHANGED':'Yeni hazırlık dönemi bekleniyor',
        }[self.status]
        if self.last_slice is not None:
            from telegram_delivery import tsi
            p=self.last_slice
            text+=f" · Son dilim: {p['position']}/{p['total']} referans · {p['seconds']:.3f} sn · kesit {tsi(p['cutoff'])}"
        if getattr(self,'last_checkpoint_sha256',None):text+=' · Checkpoint SHA '+self.last_checkpoint_sha256[:16]
        if self.last_reason is not None:
            text+=' · Tanı: '+self.last_reason
        return text
