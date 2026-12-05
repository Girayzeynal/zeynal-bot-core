"""Opt-in isolated NBA rotation research cycle; no production or ledger writes."""
import asyncio
from collections import defaultdict
from functools import partial
import time
import logging
import threading
from core.team_identity import digest
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.sqlite_read_guard import error_reason
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

RETRY_SECONDS=300
HORIZON_SECONDS=36*3600
START_LEAD_SECONDS=900
log=logging.getLogger(__name__)

def eligible(rows,now,*,minimum_lead=START_LEAD_SECONDS):
    grouped=defaultdict(list)
    for r in rows:grouped[r['fixture_id']].append(r)
    return sorted((v[0] for v in grouped.values() if len(v)==1
        and v[0]['league']=='NBA' and v[0]['actual'] is None
        and now+minimum_lead<=v[0]['fixture_start_utc']<=now+HORIZON_SECONDS),
        key=lambda r:(r['fixture_start_utc'],r['fixture_id']))

def publish(folder,prefix,payload,tip):
    from hybrid_engine.boxes import publish_json
    if int(time.time())>=tip-PREMATCH_MINIMUM_LEAD_SECONDS:
        raise Abstain('ROTATION_AUTO_PUBLICATION_WINDOW_CLOSED')
    pin=digest(payload)
    publish_json(folder/(prefix+pin+'.json'),dict(payload=payload,sha256=pin))
    return pin

def prepared_rotation_overtime(store,target,paths,*,asof_utc,cache):
    """Consume a complete same-slot fit without a cold archive read or cache write."""
    from hybrid_engine.overtime_market_input import FIT_SLOT_SECONDS,prepare
    key=(target['season'],asof_utc//FIT_SLOT_SECONDS)
    saved=cache.get(target['league'].upper())
    if saved is None or saved[:2]!=key:
        raise Abstain('OVERTIME_WARMUP_PENDING')
    # Local snapshot: prepare cannot overwrite the warmup-owned cache.
    return prepare(store,target,paths,asof_utc=asof_utc,cache={target['league'].upper():saved})


def capture_one(root,ledger,row,rows,transport,*,source_cutoff,minute_update=None,overtime_cache=None,projection_pin=None,prepared_overtime_only=False):
    from hybrid_engine import rotation_efficiency as factor
    from hybrid_engine import rotation_periods as period
    from hybrid_engine import rotation_joint as joint
    from hybrid_engine.adaptive_data import FeatureStore
    from hybrid_engine.historical_five import collect_historical
    from hybrid_engine.boxes import collect_boxes
    from hybrid_engine.fixture_rotation_input import SOURCE, current_rotation, latest_projection_pins
    from hybrid_engine.player_inputs import load_snapshot
    root=local_path(root);folder=root/'player-shadow'
    tip=row['fixture_start_utc'];fid=row['fixture_id']
    snapshot=load_snapshot(ledger,fid,verified_row=row)
    if digest(snapshot)!=row['snapshot_sha256'] or snapshot['fixture_start_utc']!=tip:
        raise ValueError('ROTATION_AUTO_SNAPSHOT_BINDING')
    cutoff=int(time.time())
    start_lead=PREMATCH_MINIMUM_LEAD_SECONDS if minute_update else START_LEAD_SECONDS
    if cutoff>=tip-start_lead:raise Abstain('ROTATION_AUTO_START_WINDOW_CLOSED')
    # Check historical residual availability before any new provider requests.
    pool=joint.residual_pool(rows,row,source_cutoff)
    store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
        lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
    cohort=store.cohort('NBA',int(snapshot['season'].split('/')[0]),cutoff)
    games,_=factor.training_rows(cohort,cutoff)
    games=[g for g in games if g['season']==snapshot['season']]
    control=factor.fit(games,cutoff,players_enabled=False)
    candidate=factor.fit(games,cutoff,players_enabled=True)
    pgames,_=period.training_rows(cohort,cutoff)
    pgames=[g for g in pgames if g['season']==snapshot['season']]
    a=period.fit(pgames,cutoff,players_enabled=False)
    b=period.fit(pgames,cutoff,players_enabled=True)
    if int(time.time())>=tip-PREMATCH_MINIMUM_LEAD_SECONDS:
        raise Abstain('ROTATION_AUTO_PUBLICATION_WINDOW_CLOSED')
    now=int(time.time())
    result=None
    try:
        key=(snapshot['fixture_id'],digest(snapshot))
        available=latest_projection_pins(folder,{key},asof_utc=now).get(key) if not minute_update and not projection_pin else None
        pin=minute_update[0] if minute_update else projection_pin or (available[0] if available else None)
        if pin:
            rotations,valid_until=current_rotation(folder,snapshot,pin,asof_utc=now)
            prospective=factor.compare_exposures(rotations,pin,snapshot,control,candidate,now)
            if min(prospective['player_candidate']['represented_minutes'])<=0:
                raise Abstain('ROTATION_NO_FITTED_MINUTES_FOR_ONE_TEAM')
            result=dict(prospective,rotation_source=SOURCE,rotation_valid_until_utc=valid_until)
    except (ValueError,KeyError,TypeError,OSError) as exc:
        if minute_update:
            raise
        log.info('Prospective rotation input unavailable: %s',error_reason(exc))
    if result is None:
        rotation=collect_historical(snapshot,root/'live-nba/assets',folder,
            box_collector=partial(collect_boxes,fetcher=transport))
        rotation={k:v for k,v in rotation.items() if k!='sha256'}
        result=factor.compare(rotation,snapshot,control,candidate,int(time.time()))
    rotation_basis=result.get('rotation_source')
    rotation_expiry=result.get('rotation_valid_until_utc')
    for model in (control,candidate):
        publish(folder,'factor-model-',model['payload'],tip)
    factor_pin=publish(folder,'factor-score-',result,tip)
    result=period.capture(folder,result,factor_pin,snapshot,a,b,int(time.time()))
    for model in (a,b):publish(folder,'period-model-',model['payload'],tip)
    period_pin=publish(folder,'period-score-',result,tip)
    # Keep the exact source-time residual pool; new labels after the initial
    # decision are deliberately not admitted into this forecast.
    sim,paths=joint.simulate(result['player_allocation']['quarters'],pool,with_paths=True)
    overtime=None
    if overtime_cache is not None:
        from hybrid_engine.overtime_market_input import prepare
        try:
            reader=prepared_rotation_overtime if prepared_overtime_only else prepare
            overtime=reader(store,snapshot,paths,asof_utc=int(time.time()),cache=overtime_cache)
        except (ValueError,KeyError,TypeError,OSError,TimeoutError) as exc:
            log.info('Rotation overtime input unavailable: %s',error_reason(exc))
    decision=int(time.time())
    pool_pin=publish(folder,'joint-pool-',pool,tip)
    receipt=dict(format=joint.VERSION,status='FORWARD_JOINT_RESEARCH',fixture_id=fid,
        fixture_start_utc=tip,generated_at_utc=decision,original_snapshot_sha256=row['snapshot_sha256'],
        period_sha256=period_pin,original_model_version=row['model_version'],
        residual_games=len(pool),residual_pool_sha256=pool_pin,residual_cutoff_utc=source_cutoff,
        residual_model_digests=len({v['model_digest'] for v in pool}),simulation=sim,
        production_enabled=False,forecast_changed=False,calibrated=False)
    if rotation_basis is not None:
        if not decision<=int(time.time())<rotation_expiry:
            raise Abstain('ROTATION_MINUTES_REVIEW_EXPIRED')
        receipt.update(rotation_source=rotation_basis,rotation_valid_until_utc=rotation_expiry,
                       rotation_input_sha256=pin)
        if minute_update:
            receipt.update(rotation_minutes_sha256=pin,rotation_predecessor_sha256=minute_update[1])
    if overtime is not None:receipt['overtime_research']=overtime
    return publish(folder,'joint-score-',receipt,tip)

class RotationCycle:
    def __init__(self,root,ledger,transport,*,capture=capture_one,clock=time.time,forward_enabled=False,selective_enabled=False,refresh_enabled=False,half_reference_enabled=False,overtime_research=False,prepared_overtime_cache=None):
        self.root=local_path(root);self.ledger=local_path(ledger);self.transport=transport
        self.selective_enabled=False;self.forward_enabled=False;self.capture=capture;self.clock=clock;self.retry={};self.attempted={};self.completed=set()
        self.minute_updates={}
        self.prepared_overtime_only=overtime_research and prepared_overtime_cache is not None
        self.overtime_cache=(prepared_overtime_cache if self.prepared_overtime_only else {}) if overtime_research else None
        self.refresh_enabled=False;self.refresh_turn=True;self.refresh_last=None
        # Legacy flags cannot override direction-first policy.
        self.half_reference_enabled=half_reference_enabled;self.half_attempted={};self.half_last='WAITING'
        self.minute_failures={}
        self.last=dict(status='WAITING',enabled=True)
        self.request_lock=threading.Lock()
        self.requested={}
        self.request_event=asyncio.Event()
        self.performance_last=None
        self.performance_attempt_at=None

    def request_fixture(self,snapshot,*,source_changed=False):
        """Wake the serial rotation worker, without fitting in the Telegram handler."""
        now=int(self.clock())
        if not isinstance(snapshot,dict) or snapshot.get('league')!='NBA':return False
        fid,tip=snapshot.get('fixture_id'),snapshot.get('fixture_start_utc')
        if (not isinstance(fid,str) or not 0<len(fid)<=160 or type(tip) is not int
                or not now+PREMATCH_MINIMUM_LEAD_SECONDS<tip<=now+HORIZON_SECONDS):return False
        with self.request_lock:
            self.requested={k:v for k,v in self.requested.items() if now<v}
            new=fid not in self.requested
            self.requested[fid]=tip-PREMATCH_MINIMUM_LEAD_SECONDS
            self.requested=dict(sorted(self.requested.items(),key=lambda x:(x[1],x[0]))[:16])
            accepted=fid in self.requested
        if (new or source_changed) and accepted:self.request_event.set()
        return accepted

    def _forget_request(self,fid):
        with self.request_lock:self.requested.pop(fid,None)

    def tick(self):
        from hybrid_engine.runtime_reports import RuntimeLedgerReports
        from hybrid_engine.rotation_report import records
        from hybrid_engine.fixture_rotation_input import SOURCE,latest_projection_pins
        now=int(self.clock())
        if not self.ledger.is_file():return dict(status='LEDGER_NOT_PRESENT',eligible=0)
        report=RuntimeLedgerReports(self.ledger).read('NBA',summarize=False)
        if report['status']!='VERIFIED_LIVE_REPORT':raise ValueError('ROTATION_AUTO_LEDGER_UNVERIFIED')
        rows=eligible(report['forecasts'],now,minimum_lead=PREMATCH_MINIMUM_LEAD_SECONDS+1)
        keys={(r['fixture_id'],r['snapshot_sha256']) for r in rows}
        with self.request_lock:
            self.requested={k:v for k,v in self.requested.items() if now<v}
            requested=set(self.requested)
        self.completed.intersection_update(keys)
        self.minute_updates={k:v for k,v in self.minute_updates.items() if k in keys}
        try:
            minutes=latest_projection_pins(self.root/'player-shadow',keys,asof_utc=now)
        except (ValueError,OSError) as exc:
            log.warning('Prospective minute index unavailable: %s',error_reason(exc))
            minutes={}
        self.minute_failures={k:v for k,v in self.minute_failures.items() if k in keys}
        self.retry={k:v for k,v in self.retry.items() if k in keys}
        self.attempted={k:v for k,v in self.attempted.items() if k in keys}
        # One bounded, fair local first-half reference attempt per tick.
        # Never issue a new provider request or interfere with raw capture.
        if self.half_reference_enabled:
            self.half_attempted={k:v for k,v in self.half_attempted.items() if k in keys}
            try:
                from hybrid_engine.rotation_iddaa_direction import capture_one as capture_half
                candidates=[r for r in rows if (self.root/'iddaa-bulletin'/'first-half'/'NBA'/str(r['fixture_start_utc'])).is_dir()]
                if candidates:
                    r=min(candidates,key=lambda v:(self.half_attempted.get((v['fixture_id'],v['snapshot_sha256']),-1),v['fixture_start_utc'],v['fixture_id']))
                    key=(r['fixture_id'],r['snapshot_sha256']);self.half_attempted[key]=now
                    old,_,_=records(self.root/'player-shadow',self.ledger,now=now,selector=r['fixture_id'],include_minute_updates=True)
                    matches=[e for e in old if e[4]['snapshot_sha256']==key[1]
                             and now<e[3].get('rotation_valid_until_utc',r['fixture_start_utc'])]
                    newest=max(matches,key=lambda e:(e[3].get('rotation_source')==SOURCE,e[:3]),default=None)
                    self.half_last=capture_half(self.root,newest) if newest else 'HOLD_NO_RAW_RECEIPT'
                else:self.half_last='HOLD_NO_LOCAL_REFERENCE'
            except Exception as exc:self.half_last='ABSTAIN:'+error_reason(exc)
        # Alternate refresh and first-capture lanes. A refresh failure never
        # prevents an ordinary first forecast from being captured.
        if self.refresh_enabled:
            turn=self.refresh_turn;self.refresh_turn=not turn
            if turn:
                try:
                    from hybrid_engine.rotation_refresh import refresh_one
                    self.refresh_last=refresh_one(self.root,self.ledger)
                except Exception as exc:
                    self.refresh_last=dict(status='ABSTAIN',reason=error_reason(exc))
                if self.refresh_last['status']=='CAPTURED_REFRESH':
                    return dict(status='REFRESHED',eligible=len(rows),completed=len(self.completed),refresh=self.refresh_last)
        # Never let a repeatedly failing earliest fixture monopolize the lane.
        for row in sorted(rows,key=lambda r:(self.attempted.get((r['fixture_id'],r['snapshot_sha256']),-1),
                                                  r['fixture_id'] not in requested,r['fixture_start_utc'],r['fixture_id'])):
            key=(row['fixture_id'],row['snapshot_sha256'])
            late=row['fixture_start_utc']-now<=START_LEAD_SECONDS
            if self.retry.get(key,0)>now:continue
            if key in self.minute_updates and (key not in minutes or self.minute_updates[key]==minutes[key][0]):continue
            if (late or key in self.completed) and key not in minutes:continue
            # Keep the first receipt; each newer fresh package may add a revision.
            existing,_,_=records(self.root/'player-shadow',self.ledger,now=now,selector=row['fixture_id'],include_minute_updates=True)
            prior=[e for e in existing if e[4]['snapshot_sha256']==key[1]]
            minute_update=None
            if prior:
                self.completed.add(key)
                first=min(prior,key=lambda e:e[:3])
                latest=max(prior,key=lambda e:e[:3])
                if key not in minutes or minutes[key][1]<latest[0]:continue
                if latest[3].get('rotation_source')==SOURCE:
                    used=latest[3].get('rotation_input_sha256') or latest[3].get('rotation_minutes_sha256')
                    if used==minutes[key][0] or (used is None and minutes[key][1]<=latest[0]):continue
                minute_update=(minutes[key][0],first[2])
            if late and not minute_update:continue
            try:
                self.attempted[key]=now
                options={'minute_update':minute_update} if minute_update else ({'projection_pin':minutes[key][0]} if key in minutes else {})
                if self.overtime_cache is not None:options['overtime_cache']=self.overtime_cache
                if self.prepared_overtime_only:options['prepared_overtime_only']=True
                pin=self.capture(self.root,self.ledger,row,report['forecasts'],self.transport,source_cutoff=now,**options)
                self.completed.add(key)
                if minute_update:self.minute_updates[key]=minute_update[0]
                self.minute_failures.pop(key,None)
                self._forget_request(key[0])
                forward=dict(status='DISABLED')
                if self.forward_enabled:
                    try:
                        from hybrid_engine.rotation_forward_calibration import capture_new
                        forward=capture_new(self.root,self.ledger,pin)
                    except Exception as exc:
                        reason=str(exc)
                        forward=dict(status='ABSTAIN',reason=error_reason(exc))
                selective=dict(status='DISABLED')
                if self.selective_enabled:
                    try:
                        from hybrid_engine.rotation_selective import capture_new
                        selective=capture_new(self.root,self.ledger,pin)
                    except Exception as exc:
                        reason=str(exc)
                        selective=dict(status='ABSTAIN',reason=error_reason(exc))
                return dict(status='CAPTURED_MINUTE_UPDATE' if minute_update else 'CAPTURED',eligible=len(rows),fixture_id=key[0],
                    receipt_sha256=pin,completed=len(self.completed),calibrated=False,forward_correction=forward,selective=selective)
            except Exception as exc:
                # Isolate failures per fixture; no new forecast is reported.
                self.retry[key]=int(self.clock())+RETRY_SECONDS
                reason=str(exc)
                safe=error_reason(exc)
                from hybrid_engine.rotation_minutes_audit import HistoricalMinuteError
                if isinstance(exc,HistoricalMinuteError):self.minute_failures[key]=exc.detail
                return dict(status='ABSTAIN',eligible=len(rows),fixture_id=key[0],reason=safe,
                    retry_at_utc=self.retry[key],completed=len(self.completed))
        return dict(status='IDLE',eligible=len(rows),completed=len(self.completed),
                    retrying=sum(v>now for v in self.retry.values()),refresh=self.refresh_last)
    def review_performance(self):
        """Run the existing chronological result audit without changing a forecast."""
        from hybrid_engine.rotation_report import records,result_metrics
        from hybrid_engine.rotation_calibration import audit
        now=int(self.clock())
        folder=self.root/'player-shadow'
        entries,excluded,duplicates=records(folder,self.ledger,now=now)
        return dict(status='OBSERVED' if entries else 'NO_VERIFIED_RECORDS',
            observed_at_utc=now,metrics=result_metrics(entries,now),
            calibration=audit(entries,now),excluded=excluded,duplicates=duplicates)

    async def run(self):
        while True:
            self.request_event.clear()
            try:self.last=await asyncio.to_thread(self.tick)
            except asyncio.CancelledError:raise
            except Exception as exc:
                self.last=dict(status='ABSTAIN',reason=error_reason(exc),eligible=self.last.get('eligible',0),
                    completed=self.last.get('completed',0),counts_stale=True,retry_at_utc=int(self.clock())+RETRY_SECONDS)
                log.warning('Rotation cycle tick failed: %s',error_reason(exc))
            now=int(self.clock())
            if (not self.request_event.is_set() and self.last.get('status')=='IDLE' and
                    (self.performance_attempt_at is None or now-self.performance_attempt_at>=900)):
                self.performance_attempt_at=now
                try:self.performance_last=await asyncio.to_thread(self.review_performance)
                except asyncio.CancelledError:raise
                except Exception as exc:
                    self.performance_last=dict(status='ABSTAIN',observed_at_utc=now,reason=error_reason(exc))
            try:await asyncio.wait_for(self.request_event.wait(),timeout=RETRY_SECONDS)
            except (asyncio.TimeoutError,TimeoutError):pass

    def render_status(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        r=self.last
        lines=['NBA OTOMATİK ROTASYON — İZOLE ARAŞTIRMA','Kalibre edilmedi; üretim tahmini değişmedi.',
            'Yön öncelikli politika: AKTİF · Ortak sayı düzeltmesi: KAPALI',
            'Öğrenme: HOLD_UNVERIFIED · /rotation direction',
            'Durum: '+r['status'], 'Uygun maç: '+str(r.get('eligible',0)),
            'Doğrulanmış/üretilmiş kayıt: '+str(r.get('completed',0))]
        if self.half_reference_enabled:lines.append('İddaa ilk yarı referansı: '+self.half_last)
        if self.performance_last:
            lines.append('Otomatik sonuç/kalibrasyon denetimi: '+self.performance_last['status'])
            lines.append('Denetim zamanı: '+datetime.fromtimestamp(self.performance_last['observed_at_utc'],ZoneInfo('Europe/Istanbul')).strftime('%d.%m.%Y %H:%M TSİ'))
            if self.performance_last.get('reason'):lines.append('Denetim engeli: '+self.performance_last['reason'])
            for scope,m in self.performance_last.get('metrics',{}).items():
                full=m.get('markets',{}).get('FULL')
                if full:lines.append(f"{scope} · n={m['matched']} · Toplam MAE {full['mae']:.2f} · Bias {full['bias']:+.2f}")
        if r.get('counts_stale'):lines.append('Sayılar son başarılı döngüden; güncel okuma başarısız.')
        if r.get('reason'):lines.append('Engel: '+r['reason'])
        if r.get('status')=='ABSTAIN' and r.get('fixture_id'):lines.append('Engellenen hedef maç: '+r['fixture_id'])
        if self.minute_failures:
            from hybrid_engine.rotation_minutes_audit import detail_line
            lines.append('Geçmiş dakika engeli olan hedef: '+str(len(self.minute_failures))+' · /rotation audit')
            for d in list(self.minute_failures.values())[:3]:lines.append(detail_line(d))
        if r.get('retry_at_utc'):
            lines.append('Yeniden deneme: '+datetime.fromtimestamp(r['retry_at_utc'],ZoneInfo('Europe/Istanbul')).strftime('%d.%m.%Y %H:%M TSİ'))
        if r.get('receipt_sha256'):lines.append('Kayıt: '+r['receipt_sha256'][:16])
        if r.get('forward_correction'):
            f=r['forward_correction'];lines.append('İleri düzeltme: '+f['status'])
            if f.get('reason'):lines.append('Düzeltme engeli: '+f['reason'])
            if f.get('prior_n'):lines.append('Önceki sonuç: '+str(f['prior_n']))
        if r.get('selective'):
            s=r['selective'];lines.append('Seçici gölge: '+s['status'])
            if s.get('reason'):lines.append('Seçici engel: '+s['reason'])
            if s.get('screen'):lines.append('Regresyon elemesi: '+s['screen'])
        if self.refresh_enabled:
            f=self.refresh_last or dict(status='WAITING')
            lines.append('Sonuç sonrası güncelleme: '+f['status'])
            if f.get('prior_n'):lines.append('Güncellemede öğrenilen sonuç: '+str(f['prior_n']))
            if f.get('fixture_id'):lines.append('Güncellenen maç: '+f['fixture_id'])
            if f.get('reason'):lines.append('Güncelleme engeli: '+f['reason'])
        return '\n'.join(lines)
