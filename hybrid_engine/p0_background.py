"""Isolated scheduled P0 preparation and score publication.

Use the same source object, cache, in-flight key, persistent 5-minute cycle
lock and 16-request budget as /analyze. Do not create first forecasts or call
market providers. All score acceptance and output pins remain in the existing
P0 calculator. An archived conditional S2 is not confirmed player availability.
"""
import asyncio
import re
import sqlite3
import time

from core.team_identity import digest
from hybrid_engine.runtime_confirmed_nba import read_confirmed_runtime as read_confirmed
from hybrid_engine.isolated_execution import optional_source_thread


class P0Background:
    def __init__(self,ledger,sources,calculate,release,*,clock=time.time,loader=read_confirmed):
        self.ledger=ledger
        self.sources=sources
        self.calculate=calculate
        self.release=release
        self.clock=clock
        self.loader=loader
        self.attempted={}
        self.published={}
        self.last=None
        self.operational_journal=None

    def tick(self):
        now=int(self.clock())
        report=dict(status='IDLE',evaluated_at_utc=now,actual_cycle_requests=0,
                    request_limit=16,original_changed=False,production_changed=False,
                    actual_telegram_delivery_verified=False)
        fid=None
        try:
            records=self.loader(self.ledger.path)
            counts={}
            for r in records:
                key=r['snapshot']['fixture_id']
                counts[key]=counts.get(key,0)+1
            all_future=[r for r in records if r['snapshot']['league']=='NBA'
                        and 900<r['snapshot']['fixture_start_utc']-now<=36*3600]
            eligible=[r for r in all_future if counts[r['snapshot']['fixture_id']]==1]
            active={r['snapshot']['fixture_id'] for r in eligible}
            self.attempted={k:v for k,v in self.attempted.items() if k[0] in active}
            self.published={k:v for k,v in self.published.items() if k in active}
            report.update(eligible=len(eligible),ambiguous_excluded=len(all_future)-len(eligible))
            ready=[]
            for r in eligible:
                p=r['snapshot']; key=p['fixture_id'];lead=p['fixture_start_utc']-now
                phase='NEAR' if lead<=5400 else 'HISTORY'
                previous=self.attempted.get((key,phase),0)
                # Fairness within a phase. Near-window jobs take precedence;
                # early history never suppresses a later near-window attempt.
                delay=300 if phase=='NEAR' else 3600
                if not previous or now-previous>=delay:
                    ready.append((phase!='NEAR',previous,p['fixture_start_utc'],key,r,phase))
            if not ready:
                report['status']='NO_DUE_FIXTURE'
                return report
            _,_,_,fid,entry,phase=min(ready,key=lambda v:v[:4])
            original=entry['snapshot'];pin=entry['snapshot_sha256']
            report.update(fixture_id=fid,phase=phase,tipoff_utc=original['fixture_start_utc'])
            if not re.fullmatch('[0-9a-f]{40}',str(self.release())):
                raise ValueError('P0_BACKGROUND_RELEASE_PIN_REQUIRED')
            stored=self.ledger.get('NBA',fid,original['model_digest'])
            if stored is None or digest(stored)!=pin or digest(original)!=pin:
                raise ValueError('P0_ORIGINAL_LEDGER_BINDING')
            if not 900<stored['fixture_start_utc']-int(self.clock())<=36*3600:
                raise ValueError('P0_BACKGROUND_WINDOW_CLOSED')
            observed=self.sources.prepare(stored)
            report.update(status=observed['status'],actual_cycle_requests=observed['actual_cycle_requests'],
                reason=observed.get('reason'),source_failure=observed.get('source_failure'),
                review_sha256=observed.get('review_sha256'),next_attempt_utc=observed.get('next_attempt_utc'))
            if type(report['actual_cycle_requests']) is not int or not 0<=report['actual_cycle_requests']<=16:
                raise ValueError('P0_BACKGROUND_REQUEST_BUDGET')
            roster=(observed.get('roster') or [{}])[0]
            report['identity_evidence']=roster.get('p02_identity_evidence')
            report['unmatched_official']=roster.get('identity_unmatched')
            report['unmatched_espn']=roster.get('espn_directory_unmatched')
            report['official_code']=roster.get('official_code')
            report['index_failure']=roster.get('index_failure')
            report['alternate_index_failure']=roster.get('alternate_index_failure')
            report['official_discovery_mode']=roster.get('official_discovery_mode')
            report['official_pdf_http_status']=roster.get('official_pdf_http_status')
            report['official_index_http_status']=roster.get('official_index_http_status')
            if observed['status'] not in ('P0_AUTO_CYCLE_BUSY','P0_AUTO_CYCLE_COOLDOWN'):
                self.attempted[(fid,phase)]=now
            review=observed.get('review_sha256')
            if not review or not 900<stored['fixture_start_utc']-int(self.clock())<=5400:
                return report
            self.attempted[(fid,phase)]=now
            if self.published.get(fid)==review:
                report['status']='SAME_REVIEW_ALREADY_COMPUTED'
                return report
            result=self.calculate(stored,review)
            p=result['payload']
            if (digest(p)!=result['sha256'] or p.get('source_review_sha256')!=review
                or p.get('fixture_id')!=fid or p.get('original_snapshot_sha256')!=pin
                or p.get('status')!='ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST'
                or p.get('release_sha')!=self.release() or p.get('forecast_created') is not False
                or p.get('production_changed') is not False
                or p['computed_at_utc']>=stored['fixture_start_utc']-900
                or set(p['paired']['scenarios'])!={'S0','S1','S2'}):
                raise ValueError('P0_BACKGROUND_CANDIDATE_BINDING')
            after=self.ledger.get('NBA',fid,original['model_digest'])
            if after is None or digest(after)!=pin:
                raise ValueError('P0_ORIGINAL_LEDGER_BINDING')
            self.published[fid]=review
            report.update(status='CANDIDATE_ARCHIVED',candidate_sha256=result['sha256'],
                primary=p['paired']['primary'],s2_conditional=p['paired']['s2_conditional'],
                minute_packet_present=p['gate_evidence']['full_minute_packet_present'])
            # Preserve existing gate explanations only; never infer a decision.
            from hybrid_engine.fail_closed_reason import codes
            gate=p['paired'].get('gate') or {}
            report['diagnostic_gate_codes']=list(dict.fromkeys(
                c for v in [*(gate.get('reasons') or []),p['gate_evidence'].get('minute_packet_blocker')]
                for c in codes(v)))
            return report
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,sqlite3.Error) as exc:
            from hybrid_engine.runtime_reports import failure
            report.update(status='ABSTAIN',reason=failure(exc))
            from hybrid_engine.fail_closed_reason import exception_codes
            report['diagnostic_exception_codes']=list(exception_codes(exc))
            if fid is not None and 'phase' in report:
                self.attempted[(fid,report['phase'])]=now
            return report
        finally:
            self.last=report

    async def run(self):
        # No Telegram command is required. The same native cycle guard still
        # owns every actual request. This serial task cannot queue itself.
        while True:
            if self.operational_journal is None:await optional_source_thread(self.tick)
            else:await self.operational_journal.periodic('p0_prepare',self.tick,offload=optional_source_thread)
            await asyncio.sleep(60)

    def render(self):
        from hybrid_engine.current_roster import tsi
        r=self.last or {}
        lines=['NBA P0 otomatik hazırlık: '+r.get('status','WAITING_UPSTREAM')]
        if not r:return lines
        lines.append('P0 kontrol: '+tsi(r['evaluated_at_utc'])+' · Uygun '+str(r.get('eligible','NOT_REPORTED_BY_STAGE'))+
            ' · İstek '+str(r['actual_cycle_requests'])+'/16')
        if r.get('fixture_id'):lines.append('P0 maç: '+r['fixture_id']+' · '+r['phase'])
        for field,label in (('index_failure','İlk NBA adresi'),('alternate_index_failure','İkinci NBA adresi'),('source_failure','Kaynak engeli')):
            value=r.get(field) or {}
            if value:
                from urllib.parse import urlsplit
                host=urlsplit(value.get('url') or '').hostname or label
                code='HTTP '+str(value['http_status']) if type(value.get('http_status')) is int else str(value.get('status') or 'BELİRSİZ')
                lines.append(label+': '+host+' · '+code)
        if r.get('official_discovery_mode'):
            lines.append('Resmî yayın yolu: '+r['official_discovery_mode']+' · PDF HTTP '+str(r.get('official_pdf_http_status'))+
                         ' · Index HTTP '+str(r.get('official_index_http_status')))
        if r.get('unmatched_official') is not None or r.get('unmatched_espn') is not None:
            lines.append('Eşleşmeyen kimlik: PDF '+str(r.get('unmatched_official'))+' · ESPN '+str(r.get('unmatched_espn')))
        if r.get('reason'):lines.append('P0 engeli: '+r['reason'])
        if r.get('candidate_sha256'):
            lines.append('Ayrı P0 SHA: '+r['candidate_sha256']+' · seçili '+str(r['primary'])+
                         ' · S2 koşullu '+str(r['s2_conditional'])+' · dakika paketi '+str(r['minute_packet_present']))
        from hybrid_engine.fail_closed_reason import background_notice, line
        lines.append(line(background_notice(r)))
        return lines
