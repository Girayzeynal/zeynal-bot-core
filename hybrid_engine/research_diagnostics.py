"""Observe existing research attempts without changing scientific source pins."""
from collections import Counter
import re
import asyncio
import time

from telegram_delivery import tsi
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS, RESEARCH_POLL_SECONDS


def code(value):
    if (type(value) is str and re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}',value)
            and value.startswith(('ABSTAIN_','ADAPTIVE_','DYNAMIC_','ISSUE90_','SHADOW_',
                                   'NATIVE_','SOURCE_','NBA_','PLAYER_','CURRENT_','RULE_','MODEL_'))):return value
    return 'UNCLASSIFIED_RESEARCH_BLOCK'


def attempt_lines(title,attempt):
    if not attempt:return [title+': henüz gözlenmedi.']
    stamp,rows=attempt
    counts=Counter(row.get('status') for row in rows)
    line=title+': '+tsi(stamp)+' · '+', '.join(
        name+' '+str(counts[name]) for name in ('ARCHIVED','REPLAY','ABSTAIN') if counts[name])
    lines=[line]
    classes={'Abstain','ValueError','KeyError','TypeError','OSError','RuntimeError',
        'OperationalError','TimeoutError','MemoryError','LinAlgError','JSONDecodeError'}
    reasons=Counter((code(row.get('reason')),row.get('error_type') if
        type(row.get('error_type')) is str and row.get('error_type') in classes else None)
        for row in rows if row.get('status')=='ABSTAIN')
    lines.extend(title+' engeli: '+reason+' · '+str(n)+((' · '+error) if error else '')
        for (reason,error),n in sorted(reasons.items(),key=lambda item:(item[0][0],item[0][1] or ''))[:8])
    return lines


class ObservedResearch:
    """The original worker still owns all fitting/admission/publication policy.

    Keep the last attempted score and calibration diagnostics separately: a
    later idle/backoff tick must not hide why zero scores were published.
    Only in-memory status metadata is added, never forecasts or source assets.
    """
    def __init__(self,base):
        self.base=base;self.score_attempt=None;self.shadow_attempt=None

    def __getattr__(self,name):return getattr(self.base,name)

    @property
    def last_report(self):return self.base.last_report

    @last_report.setter
    def last_report(self,value):self.base.last_report=value

    def tick(self):
        report=self.base.tick()
        if not isinstance(report,dict):return report
        stamp=report.get('observed_at_utc')
        if type(stamp) is int and stamp>0:
            for field,attribute in (('captures','score_attempt'),('shadow_captures','shadow_attempt')):
                rows=report.get(field)
                if isinstance(rows,list) and rows:
                    metadata=[]
                    for row in rows[:32]:
                        if not isinstance(row,dict):continue
                        status=row.get('status')
                        metadata.append(dict(status=status if type(status) is str else 'UNKNOWN',
                            reason=code(row.get('reason')),error_type=row.get('error_type')
                            if type(row.get('error_type')) is str else None))
                    setattr(self,attribute,(stamp,metadata))
        return report

    def render(self):
        current=self.last_report or {}
        measured=current.get('performance') or {}
        ready=all(type(measured.get(k)) is int for k in ('admitted','published','matched'))
        lines=([self.base.render()] if ready else [
            '🧪 NBA V3 | ARAŞTIRMA KONTROLÜ BEKLENİYOR',
            'Son kontrol: '+current.get('status','WAITING_UPSTREAM'),
            'Bu süreçte doğrulanmış sayaç raporu henüz hazırlanmadı.',
            'Kayıtlı maç/yayın sayıları henüz okunmadı; sıfır olarak yorumlanmaz.',
            'Mevcut arşiv ve deney planı korunuyor.'])
        if current.get('reason'):lines.append('V3 kontrol engeli: '+code(current['reason']))
        lines.extend(attempt_lines('V3 skor denemesi',self.score_attempt))
        lines.extend(attempt_lines('V3 kalibrasyon denemesi',self.shadow_attempt))
        lines.append('Skor üretimi ile kalibrasyon adayının koşulları ayrı değerlendirilir.')
        return '\n'.join(lines)


class ResearchCycle:
    """Serial, independently observed stages; V3 need not wait for V2 acquisition."""
    def __init__(self,worker,study,assessments=None,player_history=None):
        self.worker=worker;self.study=study;self.assessments=assessments;self.stages={}
        self.player_history=player_history
        self.requested_fixtures=[];self.requested_deadlines={}
        self.publication_requested=asyncio.Event()
        self.operational_journal=None

    def request_fixture(self,context):
        """Prioritize a user's prospective fixture in the next serial research cycle.

        No model fitting, network request, or ledger write in the Telegram handler.
        """
        if not isinstance(context,dict) or context.get('league') not in ('NBA','EUROLEAGUE','EUROCUP'):
            return False
        fid=context.get('fixture_id')
        tip=context.get('fixture_start_utc')
        if (not isinstance(fid,str) or not 0<len(fid)<=160 or
                type(tip) is not int or int(time.time())>=tip-PREMATCH_MINIMUM_LEAD_SECONDS):
            return False
        now=int(time.time())
        self.requested_fixtures=[x for x in self.requested_fixtures
                                 if now<self.requested_deadlines.get(x,0)]
        self.requested_deadlines={x:self.requested_deadlines[x] for x in self.requested_fixtures}
        new_request=fid not in self.requested_deadlines
        if fid not in self.requested_fixtures:self.requested_fixtures.append(fid)
        self.requested_deadlines[fid]=tip-PREMATCH_MINIMUM_LEAD_SECONDS
        self.requested_fixtures.sort(key=lambda x:(self.requested_deadlines[x],x))
        if len(self.requested_fixtures)>16:
            dropped=self.requested_fixtures.pop()
            self.requested_deadlines.pop(dropped,None)
        accepted=fid in self.requested_deadlines
        if accepted and new_request:
            self.publication_requested.set()
        return accepted

    async def _stage(self,name,call,app,asynchronous=False):
        queued = time.monotonic()
        state=dict(status='QUEUED',queued_at_utc=int(time.time()))
        def start():
            started = time.monotonic()
            state.update(status='RUNNING',started_at_utc=int(time.time()),queued_seconds=round(started-queued,3))
            return started
        running = None
        self.stages[name]=state
        def sync():
            nonlocal running
            running = start()
            return call()
        try:
            if self.operational_journal is not None:
                if asynchronous:
                    actual_result=None
                    async def async_call():
                        nonlocal running,actual_result
                        running=start()
                        actual_result=await call()
                        return actual_result
                    def observed():
                        progress=getattr(self.worker,'progress',{}) or {}
                        result=dict(actual_result) if isinstance(actual_result,dict) else {}
                        if result.get('reason')!='ADAPTIVE_ALREADY_RUNNING':
                            result['eligible_future_fixtures']=progress.get('eligible_future_fixtures')
                        return result
                    value=await self.operational_journal.run(name,async_call,asynchronous=True,reporter=observed if name=='adaptive_v2' else None)
                else:value=await self.operational_journal.run(name,sync)
            elif asynchronous:
                running = start()
                value = await call()
            else:value=await asyncio.to_thread(sync)
            state.update(status='DEFERRED_BACKOFF' if isinstance(value,dict) and value.get('status')=='DEFERRED_BACKOFF' else 'COMPLETED',completed_at_utc=int(time.time()))
            app.bot_data['last_'+name+'_poll']=value
        except asyncio.CancelledError:
            state['status']='CANCELLED';raise
        except Exception as exc:
            from hybrid_engine.issue90_research import reason
            value=dict(status='ABSTAIN',reason=reason(exc),error_type=type(exc).__name__)
            state.update(status='FAILED',completed_at_utc=int(time.time()),reason=code(value['reason']))
            app.bot_data['last_'+name+'_poll']=value
            if name=='issue90':self.study.last_report=value
            elif name=='adaptive_v2':self.worker.last_report=value
            elif name=='current_assessment' and self.assessments:self.assessments.last_report=value
        finally:
            if running is not None:
                state['work_seconds']=round(time.monotonic()-running,3)

    async def once(self,app):
        # Keep stages serial so fitted source snapshots and provider budgets
        # cannot overlap. A slow V2 acquisition must not delay a requested
        # current V3 score beyond the five-minute pre-tipoff cutoff.
        # Existing V2 player inputs can be incorporated on the next cycle;
        # this current score is explicitly NOT a player-impact forecast.
        players=getattr(getattr(self.worker,'research',None),'players',None)
        # First publish a genuinely current score using the prefit/fixed-slot
        # research model. The independent V3 shadow-calibration sweep must not
        # delay the score's pre-tipoff publication until after its deadline.
        if self.assessments:
            # A queued request is acknowledged only by a verified publication
            # (or an already-published hourly slot), not by a failed attempt.
            # Retry failed targets on later serial cycles until pre-tipoff cutoff.
            now=int(time.time())
            self.requested_fixtures=[fid for fid in self.requested_fixtures
                                     if now<self.requested_deadlines.get(fid,0)]
            self.requested_deadlines={fid:self.requested_deadlines[fid]
                                      for fid in self.requested_fixtures}
            self.requested_fixtures.sort(key=lambda x:(self.requested_deadlines[x],x))
            preferred=(self.requested_fixtures.pop(0) if self.requested_fixtures else None)
            publish=(self.assessments.tick if preferred is None else
                     lambda:self.assessments.tick(preferred_fixture_id=preferred))
            await self._stage('current_assessment',publish,app)
            if preferred is not None:
                outcome=app.bot_data.get('last_current_assessment_poll') or {}
                published=outcome.get('requested_fixture_status') in (
                    'PUBLISHED_OR_REPLAYED','ALREADY_RECORDED_THIS_HOUR')
                if not published and int(time.time())<self.requested_deadlines.get(preferred,0):
                    if preferred not in self.requested_fixtures:self.requested_fixtures.append(preferred)
                else:
                    self.requested_fixtures=[fid for fid in self.requested_fixtures if fid!=preferred]
                    self.requested_deadlines.pop(preferred,None)
        # Collect native player inputs after the time-sensitive current score.
        if players is not None:
            from hybrid_engine.player_shadow import readiness
            await self._stage('player_shadow',lambda:readiness(players),app)
        await self._stage('adaptive_v2',self.worker.tick,app,asynchronous=True)
        if players is not None:
            await self._stage('player_shadow',lambda:readiness(players),app)
        if self.study:await self._stage('issue90',self.study.tick,app)
        if self.player_history:
            # Late in the serial cycle; never fit in a command or delay a
            # known imminent publication for this optional research diagnostic.
            def history():return self.player_history.tick(case_loader=self.worker.cases)
            await self._stage('player_history',history,app)

    async def run(self,app):
        while True:
            self.publication_requested.clear()
            await self.once(app)
            acceptance=getattr(self,'normal_v3_acceptance',None)
            if acceptance is not None and not self.requested_fixtures:
                await acceptance.tick(app)
            try:
                await asyncio.wait_for(self.publication_requested.wait(),timeout=RESEARCH_POLL_SECONDS)
            except (asyncio.TimeoutError,TimeoutError):
                pass

    def render(self):
        lines=['Araştırma işçisi: güncel skor → oyuncu hazırlığı → V2 → oyuncu denetimi → V3 deneyi']
        for name in ('adaptive_v2','player_shadow','issue90','current_assessment','player_history'):
            s=self.stages.get(name)
            if not s:lines.append(name+': WAITING_UPSTREAM');continue
            elapsed=s.get('work_seconds',max(0,int(time.time())-s.get('started_at_utc',s['queued_at_utc'])))
            lines.append(f"{name} · {s['status']} · kuyruk {s.get('queued_seconds',0):.1f} sn · işlem {elapsed:.1f} sn")
            if s.get('reason'):lines.append('Aşama engeli: '+s['reason'])
        return '\n'.join(lines)
