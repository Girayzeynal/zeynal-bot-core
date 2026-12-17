"""Fresh research assessments with stored joint paths; originals are never rewritten.

No fitting in Telegram. No player, news, itinerary or OT effect is invented.
These hourly assessments have their own clock and descriptive result cohort.
"""
from collections import defaultdict
from copy import deepcopy
import hashlib
import html
from pathlib import Path
import time

import numpy as np
from core.team_identity import digest
from hybrid_engine import adaptive_models,nba_dynamic
from hybrid_engine.adaptive_research import Registry,read_wrapper
from hybrid_engine.boxes import publish_json
from hybrid_engine.data import Abstain,local_path
from hybrid_engine.distributions import Forecast
from hybrid_engine.europe_prematch import publication_lock
from hybrid_engine.intervals import prediction_intervals
from hybrid_engine.issue90_research import pins,reason
from telegram_delivery import tsi

VERSION='CURRENT_RESEARCH_ASSESSMENT_V1'
POLICY=dict(version=VERSION,refresh_seconds=3600,maximum_model_age_seconds=21600,
    minimum_lead_seconds=900,maximum_records=512,maximum_bytes=256*1024*1024,
    automatic_promotion=False,original_performance_eligible=False)


class AssessmentRegistry(Registry):
    """Verify publication metadata on scan; authenticate all selected assets on use.

    Avoid decoding every 10,000-path asset for every unrelated match command.
    No cross-request cache and no asset is used without its archived SHA check.
    """
    def records(self):
        slots=sorted(self.root.glob('first-*.json'))
        if len(slots)>POLICY['maximum_records']:raise ValueError('CURRENT_ASSESSMENT_SCAN_BUDGET')
        out=[]
        for slot in slots:
            if slot.stat().st_size>65536:raise ValueError('CURRENT_PUBLICATION_SIZE')
            publication=self.publication(slot);ref=publication['forecast']
            if Path(ref['file']).name!=ref['file'] or (self.root/ref['file']).stat().st_size>256*1024:
                raise ValueError('CURRENT_FORECAST_PATH_OR_SIZE')
            p=self.read_asset(ref);key=digest(dict(fixture=p['fixture']['canonical_id'],version=p['version']))
            if slot.stem!='first-'+key or ref['file']!='forecast-'+digest(p)+'.json':raise ValueError('CURRENT_PUBLICATION_PIN')
            clocks=[p['source_available_max_utc'],p['prediction_generated_at_utc'],p['snapshot_created_at_utc'],
                publication['first_archived_at_utc'],p['fixture']['start_ts_utc']]
            if (any(type(v) is not int for v in clocks) or p.get('actual') is not None or
                    not 0<clocks[0]<=clocks[1]<=clocks[2]<=clocks[3]<=int(time.time()) or
                    clocks[3]>=clocks[4] or publication['classification']!='PREMATCH' or
                    publication['eligible_for_prospective_audit'] is not True):
                raise ValueError('CURRENT_PUBLICATION_CLOCK')
            receipt_path=self.root/('assessment-commit-'+key+'.json')
            if not receipt_path.is_file():raise Abstain('CURRENT_ASSESSMENT_COMMIT_UNCONFIRMED')
            receipt=read_wrapper(receipt_path,maximum=65536)['payload']
            if (receipt['forecast_sha256']!=ref['sha256'] or receipt['publication_sha256']!=digest(publication) or
                    type(receipt['completed_at_utc']) is not int or not clocks[3]<=receipt['completed_at_utc']<=int(time.time()) or
                    receipt['eligible']!=(receipt['completed_at_utc']<clocks[4]-900)):
                raise ValueError('CURRENT_ASSESSMENT_COMMIT_BINDING')
            if not receipt['eligible']:continue
            out.append(dict(payload=p,publication=publication))
        return out

    def record(self,payload):
        p,new=super().record(payload)
        if new:
            key=digest(dict(fixture=p['fixture']['canonical_id'],version=p['version']))
            publication=self.publication(self.root/('first-'+key+'.json'));completed=int(time.time())
            receipt=dict(forecast_sha256=publication['forecast']['sha256'],publication_sha256=digest(publication),
                completed_at_utc=completed,eligible=completed<p['fixture']['start_ts_utc']-900)
            publish_json(self.root/('assessment-commit-'+key+'.json'),dict(payload=receipt,sha256=digest(receipt)))
            if not receipt['eligible']:raise Abstain('CURRENT_ASSESSMENT_LATE_COMMIT_EXCLUDED')
        return p,new

    def validate_assets(self,p):
        for ref in p['assets']:
            if Path(ref['file']).name!=ref['file'] or (self.root/ref['file']).stat().st_size>16*1024*1024:
                raise ValueError('CURRENT_ASSET_PATH_OR_SIZE')
            self.read_asset(ref)


class CurrentAssessments:
    def __init__(self,directory,worker,study,*,overtime_research=False):
        self.root=local_path(directory);self.registry=AssessmentRegistry(self.root/'records')
        self.worker=worker;self.study=study;self.last_report=None;self.overtime_research=overtime_research

    def plan(self,create=False):
        path=self.root/'policy.json'
        with publication_lock(self.root):
            if not path.exists() and create:
                p=dict(policy=POLICY,source_pins=pins(),
                    registered_at_utc=int(time.time()),registration='LOCAL_RESEARCH_NOT_SUPERIORITY_PREREGISTRATION')
                publish_json(path,dict(payload=p,sha256=digest(p)))
        w=read_wrapper(path);p=w['payload']
        if (p['policy']!=POLICY or p['source_pins']!=pins() or
                not 0<p['registered_at_utc']<=int(time.time())):
            raise ValueError('CURRENT_ASSESSMENT_POLICY_CHANGED_NEW_STUDY_REQUIRED')
        return w

    def _capture(self,case,model,plan):
        target=case['target'];now=int(time.time());slot=now//POLICY['refresh_seconds']
        version=plan['sha256']+':'+str(slot)
        old=next((r['payload'] for r in self.registry.records() if r['payload']['version']==version and
                  r['payload']['fixture']['canonical_id']==target['fixture_id']),None)
        if old:
            if old['original_snapshot_sha256']!=case['original']:raise Abstain('CURRENT_ASSESSMENT_ORIGINAL_CONFLICT')
            self.registry.validate_assets(old);return old,False
        cutoff=model['payload']['cutoff_utc']
        if not 0<=now-cutoff<=POLICY['maximum_model_age_seconds']:raise Abstain('CURRENT_MODEL_TOO_OLD')
        if now>=target['fixture_start_utc']-900:raise Abstain('CURRENT_ASSESSMENT_SAFE_WINDOW_CLOSED')
        first=self.worker.verify(target)
        if target['league']=='NBA':forecast=nba_dynamic.predict(model,target,cutoff_utc=now)
        else:
            forecasts,_,_=adaptive_models.predict(model,target,cutoff_utc=now)
            forecast=forecasts['PACE_EFFICIENCY']
        final=self.worker.verify(target);generated=int(time.time())
        if generated>=target['fixture_start_utc']-900:raise Abstain('CURRENT_ASSESSMENT_SAFE_WINDOW_CLOSED')
        files=[f for f in self.registry.root.iterdir() if f.is_file()]
        if len(self.registry.records())>=POLICY['maximum_records'] or sum(f.stat().st_size for f in files)>POLICY['maximum_bytes']-4*1024*1024:
            raise Abstain('CURRENT_ASSESSMENT_STORAGE_BUDGET')
        bands=prediction_intervals(forecast);q=forecast.summary()
        paths=dict(format='INTEGER_JOINT_REGULATION_PATHS_V1',samples=forecast.samples.tolist(),
            dtype=forecast.samples.dtype.str,summary=q,intervals=bands,model_artifact_sha256=model['sha256'],feature_cutoff_utc=now)
        refs=[self.registry.asset('model',model),self.registry.asset('native-before',first),
              self.registry.asset('native-after',final),self.registry.asset('joint-paths',paths)]
        m=q['metadata'];features=dict(team_efficiency='APPLIED',
            box_pace='APPLIED_BOX_ESTIMATE_NOT_MEASURED_PBP',
            opponent_form='APPLIED' if m.get('opponent_adjusted') else 'TEAM_MODEL_ONLY',
            periods='STOCHASTIC_CORRELATED' if m.get('deterministic_period_allocation') is False else 'MODEL_PERIOD_PATHS',
            players='NOT_APPLIED_REQUIRES_VERIFIED_MINUTES_AND_FITTED_PLAYER_MODEL',
            news='OBSERVATION_ONLY_NOT_PLAYER_EFFECT',rest_travel='NOT_APPLIED',
            overtime='NO_VERIFIED_PATHS',market='SEPARATE_CURRENT_PRICE_REVIEW')
        body=dict(record_type=VERSION,version=version,protocol_sha256=plan['sha256'],
            runtime_implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            fixture=dict(target,canonical_id=target['fixture_id'],start_ts_utc=target['fixture_start_utc']),
            original_snapshot_sha256=case['original'],original_model_digest=case.get('snapshot',{}).get('model_digest'),
            source_available_max_utc=max(first['ingested_at_utc'],final['ingested_at_utc'],model['payload']['prepared_at_utc']),
            prediction_generated_at_utc=generated,feature_cutoff_utc=now,parameter_fit_cutoff_utc=cutoff,
            candidate=q,intervals=bands,features=features,assets=refs,actual=None,
            eligible_for_original_forecast_metrics=False,confidence_index=None,production_enabled=False)
        return self.registry.record(body)

    def tick(self):
        plan=self.plan(create=True);cases=self.worker.cases();captures=[];now=int(time.time())
        saved={(r['payload']['fixture']['canonical_id'],r['payload']['version']) for r in self.registry.records()}
        ready=[c for c in cases if (c['target']['fixture_id'],plan['sha256']+':'+str(now//3600)) not in saved]
        for c in ready[:2]:
            try:
                t=c['target']
                if t['league']=='NBA':model=self.study.fit(t['season'])[0]
                else:
                    rows=self.worker.store.cohort(c['code'],int(t['season'].split('/')[0]),int(time.time()))
                    model=self.worker.research.fit(rows,t['league'],t['season'])[0]
                p,new=self._capture(c,model,plan)
                captures.append(dict(status='ARCHIVED' if new else 'REPLAY',fixture_id=t['fixture_id'],sha256=digest(p)))
            except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                captures.append(dict(status='ABSTAIN',reason=reason(exc),error_type=type(exc).__name__))
        self.last_report=dict(status='PARTIAL_ABSTAIN' if any(r['status']=='ABSTAIN' for r in captures) else 'CHECKED',
            observed_at_utc=int(time.time()),captures=captures,originals_changed=False,
            performance=self.performance(self.worker.labels()))
        return self.last_report

    def performance(self,labels):
        from hybrid_engine.live_metrics import metrics
        mapped={}
        for r in labels:
            if r.get('actual') is None:continue
            key=(r['fixture_id'],r['snapshot_sha256'])
            if key in mapped and any(mapped[key][k]!=r[k] for k in ('actual','actual_periods','fixture_start_utc')):
                raise ValueError('CURRENT_ASSESSMENT_NATIVE_LABEL_CONFLICT')
            mapped[key]=r
        groups=defaultdict(list);first={}
        for entry in self.registry.records():
            p=entry['payload'];t=p['fixture'];q=p['candidate'];key=(t['league'],t['season'],q['model'],t['fixture_id'])
            if key not in first or p['prediction_generated_at_utc']<first[key]['prediction_generated_at_utc']:first[key]=p
        for key,p in first.items():
            r=mapped.get((p['fixture']['fixture_id'],p['original_snapshot_sha256']))
            if r is None:continue
            self.registry.validate_assets(p)
            if (r['fixture_start_utc']!=p['fixture']['fixture_start_utc'] or
                    p.get('original_model_digest') and r['model_digest']!=p['original_model_digest']):
                raise ValueError('CURRENT_ASSESSMENT_NATIVE_LABEL_BINDING')
            q=p['candidate']
            # Group a declared chronological refresh strategy, not a single fit.
            groups[key[:3]].append(dict(prediction=[q['home'],q['away']],actual=r['actual'],
                actual_periods=r['actual_periods'],predicted_quarters=q['quarters'],winner=q['winner'],
                intervals=p['intervals'],fixture_start_utc=r['fixture_start_utc'],
                prediction_generated_at_utc=p['prediction_generated_at_utc'],label_available_utc=r['label_available_utc']))
        return dict(groups=[dict(league=k[0],season=k[1],model=k[2],metrics=metrics(v)) for k,v in sorted(groups.items())],
            unit='FIRST_CURRENT_ASSESSMENT_PER_FIXTURE_AND_STRATEGY',
            cohort='CHRONOLOGICAL_REFRESH_STRATEGY_NOT_SINGLE_FIT',original_metrics_changed=False,
            superiority_claim=False)

    def render_performance(self):
        lines=['GÜNCEL DEĞERLENDİRMELER | AYRI BETİMSEL PERFORMANS',
            'Her maç/strateji için ilk değerlendirme; sonraki güncellemeler örnek sayısını artırmaz.']
        if not self.last_report or 'performance' not in self.last_report:
            return '\n'.join(lines+['Bu süreçte doğrulanmış rapor henüz hazırlanmadı.'])
        groups=self.last_report['performance']['groups']
        for g in groups:
            m=g['metrics'];lines.append(g['league']+' '+g['model']+f" · n={m['n']} · Takım MAE {m['team_scores']['mae']:.2f} · Toplam MAE {m['total']['mae']:.2f}")
        if not groups:lines.append('Henüz doğrulanmış sonuçla eşleşme yok.')
        return '\n'.join(lines+['İlk tahmin performansına eklenmez; üstünlük veya kalibrasyon kanıtı değildir.'])

    def render_rows(self,rows):
        rendered=[];seen=set()
        for row in rows:
            key=(row['fixture_id'],row['snapshot_sha256'])
            if key in seen:continue
            seen.add(key)
            matches=[r['payload'] for r in self.registry.records() if r['payload']['fixture']['fixture_id']==row['fixture_id']]
            if not matches:continue
            p=matches[-1];t=p['fixture']
            ctx=dict(league=t['league'],season=t['season'],fixture_id=t['fixture_id'],
                fixture_start_utc=t['fixture_start_utc'],original_forecast_sha256=row['snapshot_sha256'],
                home=dict(provider_id=t['home_team_id']),away=dict(provider_id=t['away_team_id']))
            rendered.append(self.render(ctx))
        return '\n\n'.join(rendered)

    def latest(self,context):
        if not (self.root/'policy.json').is_file():return None
        self.plan();pin=context.get('original_forecast_sha256') or digest(context)
        fid=context['fixture_id'];rows=[r['payload'] for r in self.registry.records() if r['payload']['fixture']['canonical_id']==fid]
        if not rows:return None
        p=max(rows,key=lambda r:r['prediction_generated_at_utc'])
        self.registry.validate_assets(p)
        if p['original_snapshot_sha256']!=pin:raise ValueError('CURRENT_ASSESSMENT_ORIGINAL_PIN')
        t=p['fixture']
        if (t['league'].upper()!=context['league'].upper() or t['season']!=context['season'] or
                t['fixture_start_utc']!=context['fixture_start_utc'] or
                any(t[s+'_team_id']!=context[s]['provider_id'] for s in ('home','away'))):
            raise ValueError('CURRENT_ASSESSMENT_FIXTURE_BINDING')
        return p

    def market_context(self,context):
        p=self.latest(context)
        if p is None:return None
        now=int(time.time());age=now-p['prediction_generated_at_utc']
        if not 0<=age<=3600 or now>=p['fixture']['fixture_start_utc']:raise Abstain('CURRENT_ASSESSMENT_STALE_OR_STARTED')
        if now-p['parameter_fit_cutoff_utc']>21600:raise Abstain('CURRENT_MODEL_TOO_OLD')
        ref=next(r for r in p['assets'] if r['file'].startswith('joint-paths-'))
        asset=self.registry.read_asset(ref);q=p['candidate']
        samples=np.asarray(asset['samples'])
        if samples.shape!=(10000,4,2) or not np.issubdtype(samples.dtype,np.integer):raise ValueError('CURRENT_JOINT_PATH_SHAPE')
        if asset['dtype'] not in ('<i4','>i4','<i8','>i8') or np.any(samples<0) or np.any(samples>1000):
            raise ValueError('CURRENT_JOINT_PATH_DTYPE_OR_RANGE')
        samples=samples.astype(asset['dtype'])
        forecast=Forecast(q['model'],np.asarray(q['quarters']),samples=samples,metadata=q['metadata'])
        if asset['summary']!=q or prediction_intervals(forecast)!=p['intervals']:
            raise ValueError('CURRENT_JOINT_PATH_PIN')
        snap=dict(league=context['league'],season=context['season'],fixture_id=context['fixture_id'],
            fixture_start_utc=context['fixture_start_utc'],home=deepcopy(context['home']),away=deepcopy(context['away']),
            model_version=q['model'],model_digest=asset['model_artifact_sha256'],
            prediction_generated_at_utc=p['prediction_generated_at_utc'],intervals=p['intervals'],
            parameter_fit_cutoff_utc=p['parameter_fit_cutoff_utc'],
            input_clocks=[dict(ingested_at_utc=p['source_available_max_utc'])],record_type=VERSION,
            linked_original_snapshot_sha256=p['original_snapshot_sha256'],current_assessment_sha256=digest(p))
        from hybrid_engine.decision_audit import trace_for
        from hybrid_engine.decision_layer import DecisionDistribution
        return snap,DecisionDistribution(forecast,trace_for(snap))

    def available_market_context(self,context):
        try:return self.market_context(context)
        except Abstain as exc:
            if str(exc) not in ('CURRENT_ASSESSMENT_STALE_OR_STARTED','CURRENT_MODEL_TOO_OLD'):raise
            return None  # A stale assessment is never presented as current.

    def render(self,context):
        p=self.latest(context)
        if p is None:
            cutoff=context.get('parameter_fit_cutoff_utc')
            age='bilinmiyor' if type(cutoff) is not int else str(max(0,int(time.time())-cutoff)//3600)+' saat'
            return 'Güncel araştırma değerlendirmesi: kayıt henüz yok; ilk tahmin gösteriliyor.\nİlk modelin parametre yaşı: '+age
        q=p['candidate'];now=int(time.time())
        fresh=0<=now-p['prediction_generated_at_utc']<=3600 and now<context['fixture_start_utc'] and now-p['parameter_fit_cutoff_utc']<=21600
        return '\n'.join(['🧪 '+('GÜNCEL' if fresh else 'ARŞİV')+' ARAŞTIRMA DEĞERLENDİRMESİ',
            q['model'],f"Ev {q['home']:.2f} · Dep {q['away']:.2f} · Toplam {q['total']:.2f}",
            'Hesap: '+tsi(p['prediction_generated_at_utc'])+' · Model kesiti: '+tsi(p['parameter_fit_cutoff_utc']),
            'Tempo/verimlilik hesaba uygulandı; oyuncu, haber ve seyahat etkisi uygulanmadı.',
            'Tam ortak simülasyon yolları kayıtlı; piyasa aynı değerlendirmeyle karşılaştırılır.',
            'NOT_CALIBRATED · İlk tahmin ve eski deney değiştirilmedi.',
            'Değerlendirme SHA: '+digest(p)[:16]])


def install_display(state,assessments):
    """Read existing assessment only; no fit/source calls in handlers or callbacks."""
    base=state['verified_analysis_service']
    class Display:
        ledger=getattr(base,'ledger',None)
        async def analyze(self,league,*args):
            import asyncio
            response=await base.analyze(league,*args)
            context=response.get('snapshot');entry=None
            keyboard=response.get('reply_markup')
            if keyboard:
                try:
                    token=keyboard.inline_keyboard[0][0].callback_data.split(':')[1]
                    entry=state.get('premium_reports',{}).get(token)
                    if context is None and entry:context=entry.get('europe_context')
                except (AttributeError,IndexError,TypeError):pass
            if context is None:return response
            assessment_verified=False
            try:
                latest=getattr(assessments,'latest',None)
                if callable(latest):
                    record=await asyncio.wait_for(asyncio.to_thread(latest,context),timeout=10)
                    assessment_verified=record is not None
                value=await asyncio.wait_for(asyncio.to_thread(assessments.render,context),timeout=10)
            except (AttributeError,ValueError,KeyError,TypeError,OSError,TimeoutError):
                value='Güncel araştırma değerlendirmesi doğrulanamadı; ilk tahmin korunuyor.'
            prefix=html.escape(value)+'\n\n'
            result=dict(response)
            # Only a separately pinned existing assessment may use the
            # read-only delivery path; this is never a live ledger receipt.
            if assessment_verified:
                result['current_assessment_readonly']=True
                result['current_assessment_snapshot_sha256']=digest(context)
            parts=list(response.get('html_parts') or [response['html']])
            if len((prefix+parts[0]).encode('utf-16-le'))//2<=3500:parts[0]=prefix+parts[0]
            else:parts.insert(0,prefix)
            result['html_parts']=parts;result['html']=parts[0]
            if entry:
                from hybrid_engine.elite_render import split_blocks
                original=entry.get('summary','')
                if len((prefix+original).encode('utf-16-le'))//2<=3500:entry['summary']=prefix+original
                audit=entry['sections'].get('audit','')
                entry['sections']['audit']=prefix+audit
                entry['section_pages']['audit']=split_blocks(entry['sections']['audit'].splitlines(),limit=3200)
            return result
    state['verified_analysis_service']=Display()

def nba_p0_archive_assessment(root, review_sha256, *, original=None, live=False, release_sha=None, output=None, quotes=(), price_status='NO_NATIVE_PRICE_RECEIPTS'):
    """Read actual wave-one receipts; offline replay never creates a forecast.

    Live isolated publication is a separate immutable current assessment,
    never an update to the original ledger or its performance cohort.
    """
    import json,re
    from hybrid_engine.boxes import normalize_box,url_for
    from hybrid_engine.conditional_rotation import conditional_rotation
    from hybrid_engine.player_minutes import projection
    from hybrid_engine.rotation_efficiency import training_rows
    from historical_research import historical_rows
    from season_archive_inventory import validate_catalog
    from verified_analysis import project_live_scores,MODEL_DIGEST,MODEL_VERSION
    root=local_path(root)
    def read(path,limit=8*1024*1024):
        if path.is_symlink() or not path.is_file() or path.stat().st_size>limit:
            raise ValueError('P0_ARCHIVE_FILE_REFUSED')
        return json.loads(path.read_text())
    def pin(value):
        if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{64}',value):
            raise ValueError('P0_ARCHIVE_PIN_REQUIRED')
        return value
    def content(folder,kind,p):
        p=pin(p);v=read(folder/(kind+'-'+p+'.json'))
        if digest(v)!=p:raise ValueError('P0_ARCHIVE_CONTENT_PIN')
        return v
    raw=root/'receipts';roster=root/'roster'
    review_sha256=pin(review_sha256)
    w=read(roster/('review-'+review_sha256+'.json'),1024*1024)
    review=w['payload']
    if w['sha256']!=review_sha256 or digest(review)!=review_sha256:
        raise ValueError('P0_REVIEW_PIN')
    now=int(time.time());cutoff=now if live else review['observed_at_utc']
    if not 0<review['observed_at_utc']<=cutoff<=now or cutoff>=review['valid_until_utc']:
        raise Abstain('P0_REVIEW_EXPIRED_OR_CLOCK_INVALID')
    if live and not 900<review['fixture_start_utc']-cutoff<=5400:
        raise Abstain('P0_LIVE_90_TO_15_MINUTE_WINDOW_REQUIRED')
    if not live and original is not None:raise ValueError('P0_OFFLINE_ORIGINAL_NOT_REQUIRED')
    pdf_pin=pin(review['official_pdf_sha256'])
    pdf=roster/('pdf-'+pdf_pin+'.pdf')
    if pdf.is_symlink() or not pdf.is_file() or not 8<=pdf.stat().st_size<=8*1024*1024:
        raise ValueError('P0_PDF_FILE_REFUSED')
    body=pdf.read_bytes()
    if not body.startswith(b'%PDF-') or hashlib.sha256(body).hexdigest()!=pdf_pin:
        raise ValueError('P0_PDF_PIN')
    extraction=content(roster,'pdf-extraction',review['official_extraction_receipt_sha256'])
    if (extraction.get('source_pdf_sha256')!=pdf_pin or
            extraction.get('rows_sha256')!=review['official_rows_sha256'] or
            digest(extraction['rows'])!=review['official_rows_sha256'] or
            extraction.get('worker_row_schema_verified') is not True or
            review.get('official_pdf_http_status')!=200 or
            review.get('official_pdf_clock_verified') is not True or
            review.get('official_code')!='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED' or
            any(review.get(k)!=0 for k in ('official_target_identity_unmatched',
                'official_fixture_rejected_rows','espn_directory_unmatched'))):
        raise Abstain('P0_PDF_EXTRACTION_OR_IDENTITY_REFUSED')
    def bounded(folder,pattern):
        paths=sorted(folder.glob(pattern))
        if len(paths)>4096:raise ValueError('P0_ARCHIVE_SCAN_BUDGET')
        return paths
    # Replay exact raw directory sources, not just the witness player list.
    directories={}
    from hybrid_engine.current_roster import roster_ids,bind_summary,nba_rows,espn_rows
    for tid,d in review['directory_witnesses'].items():
        if d.get('complete') is not True or d.get('http_status')!=200 or not 0<=cutoff-d['observed_at_utc']<=300:
            raise Abstain('P0_DIRECTORY_INCOMPLETE_OR_STALE')
        sources=[v for v in review['sources'] if v.get('url')==d['source_url'] and v.get('body_sha256')==d['body_sha256']]
        if len(sources)!=1:raise ValueError('P0_DIRECTORY_SOURCE_BINDING')
        meta=sources[0]
        doc=read(roster/('source-'+digest(meta)+'.json'),17*1024*1024)
        raw_body=bytes.fromhex(doc.pop('body_hex'))
        if doc!=meta or hashlib.sha256(raw_body).hexdigest()!=d['body_sha256']:
            raise ValueError('P0_DIRECTORY_RAW_PIN')
        parsed=json.loads(raw_body)
        # Native team name is checked again against target below.
        directories[tid]=(d,parsed)
    # Recover exact native summary envelopes and catalog raw documents.
    receipts={}
    for path in bounded(raw,'source-*.json'):
        e=read(path,32768)
        if path.stem!='source-'+digest(e):raise ValueError('P0_SOURCE_ENVELOPE_PIN')
        if e.get('format')!='AGENT_SOURCE_ENVELOPE_V1':continue
        meta=e['receipt'];url=meta.get('source_url','')
        if meta.get('provider')!='ESPN' or '/summary?event=' not in url or meta.get('ingested_at_utc',cutoff+1)>cutoff:continue
        doc=content(raw,'document',e['document_sha256']);rr=dict(meta,document=doc)
        if (digest(rr)!=e['original_sha256'] or rr.get('document_sha256')!=e['document_sha256'] or
                rr.get('status')!='DOCUMENT_RECEIVED' or rr.get('http_status')!=200 or rr.get('transport_fallback') or
                not 0<rr['observed_at_utc']<=rr['ingested_at_utc']<=cutoff):
            raise ValueError('P0_SUMMARY_SOURCE_REFUSED')
        receipts.setdefault(url,[]).append(rr)
    target=None;target_catalogs=[];candidates={}
    for path in bounded(raw,'catalog-*.json'):
        e=read(path)
        if path.stem!='catalog-'+digest(e):raise ValueError('P0_CATALOG_ENVELOPE_PIN')
        if e.get('format')!='AGENT_CATALOG_ENVELOPE_V1':continue
        p=e['payload']
        if p.get('provider')!='ESPN' or p.get('ingested_at_utc',cutoff+1)>cutoff:continue
        b=dict(payload=dict(p,raw=content(raw,'document',e['raw_sha256'])),sha256=e['catalog_sha256'])
        if digest(b)!=e['original_sha256']:raise ValueError('P0_CATALOG_ORIGINAL_PIN')
        p=validate_catalog(b,trusted_sha256=b['sha256'])
        for g in p['fixtures']:
            if g['canonical_id']==review['fixture_id']:
                if g['completed'] or g['start_ts_utc']!=review['fixture_start_utc'] or g['provider_fixture_ids']!=review['provider_fixture_ids']:
                    raise ValueError('P0_TARGET_FIXTURE_CONFLICT')
                if target is not None and target!=g:raise ValueError('P0_TARGET_IDENTITY_CONFLICT')
                target=g;target_catalogs.append(b)
        # P0 admitted boxes were written from single-game summary catalogs.
        if len(p['fixtures'])!=1 or not p['fixtures'][0]['completed']:continue
        g=p['fixtures'][0]
        if g['start_ts_utc']>=cutoff or g['canonical_id']==review['fixture_id']:continue
        row=historical_rows([(b,b['sha256'])])[0][-1]
        if row['season']!=review['season']:continue
        for rr in receipts.get(url_for(row),[]):
            if (rr['observed_at_utc'],rr['ingested_at_utc'])!=(p['observed_at_utc'],p['ingested_at_utc']):continue
            try:
                box=normalize_box(row,rr)
                if not box.get('regulation_eligible'):continue
                pathbox=raw/('box-'+digest(box)+'.json')
                if not pathbox.is_file():continue
                if content(raw,'box',digest(box))!=box:raise ValueError('P0_BOX_CONTENT')
                accepted,_=training_rows([[dict(row,box=box)]],cutoff)
                if len(accepted)!=1:continue
            except (ValueError,KeyError,TypeError):continue
            prev=candidates.get(row['fixture_id'])
            if prev is None or (rr['ingested_at_utc'],digest(box))>(prev[2]['ingested_at_utc'],digest(prev[3])):
                candidates[row['fixture_id']]=(g,b,rr,box)
    if target is None:raise Abstain('P0_TARGET_NOT_ARCHIVED')
    if live and not any(0<=cutoff-c['payload']['observed_at_utc']<=300 for c in target_catalogs):
        raise Abstain('P0_LIVE_FIXTURE_WITNESS_STALE')
    ids={target[s+'_team_id'] for s in ('home','away')}
    if set(directories)!=ids:raise ValueError('P0_TARGET_DIRECTORY_TEAM_MISMATCH')
    ctx=dict(league='NBA',season=review['season'],fixture_id=review['fixture_id'],
        provider_fixture_ids=review['provider_fixture_ids'],fixture_start_utc=review['fixture_start_utc'],
        original_snapshot_sha256=review['original_snapshot_sha256'],prediction_generated_at_utc=review['prediction_utc'])
    rosters={}
    # Use archived exact target scoreboard names and validate roster IDs again.
    from hybrid_engine.current_roster import player_key
    tc=max(target_catalogs,key=lambda c:c['payload']['observed_at_utc'])
    event=next(e for e in tc['payload']['raw']['events'] if e['id'] in target['provider_fixture_ids'])
    if event['competitions'][0]['status']['type']['name']!='STATUS_SCHEDULED':
        raise Abstain('P0_TARGET_NOT_SCHEDULED')
    for side in ('home','away'):
        tid=target[side+'_team_id'];d,parsed=directories[tid]
        name=next(t['team']['displayName'] for t in event['competitions'][0]['competitors'] if t['homeAway']==side)
        ctx[side]=dict(provider_id=tid,official_name=name)
        mapping=roster_ids(parsed,dict(id=tid,name=name),review['season'])
        if mapping!=d['name_to_id'] or sorted(mapping.values())!=d['players']:
            raise ValueError('P0_DIRECTORY_REPLAY_MISMATCH')
        rosters[side]=dict(team_id=tid,season=d['season'],players=d['players'],
            observed_at_utc=d['observed_at_utc'],source_sha256=d['body_sha256'])
    # Rebind the source summary and the already archived PDF extraction to
    # the native fixture and directory. No provider calls or fresh parser run.
    source_url='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event='+target['provider_fixture_ids'][0]
    refs=[v for v in review['sources'] if v.get('url')==source_url]
    if len(refs)!=1:raise ValueError('P0_TARGET_SUMMARY_SOURCE_BINDING')
    meta=refs[0];doc=read(roster/('source-'+digest(meta)+'.json'),17*1024*1024)
    native_bytes=bytes.fromhex(doc.pop('body_hex'))
    if doc!=meta or hashlib.sha256(native_bytes).hexdigest()!=meta['body_sha256']:
        raise ValueError('P0_TARGET_SUMMARY_RAW_PIN')
    native=json.loads(native_bytes);teams=bind_summary(native,ctx,review['observed_at_utc'])
    official_rows,rejected=nba_rows(extraction,teams,{tid:d[0]['name_to_id'] for tid,d in directories.items()},ctx,
        review['official_report']['report_timestamp_utc'])
    if rejected or official_rows!=[v for v in review['records'] if v['source']=='NBA_OFFICIAL_PDF']:
        raise ValueError('P0_PDF_FIXTURE_ROW_REPLAY_MISMATCH')
    espn,_=espn_rows(native,teams,review['observed_at_utc'])
    if espn!=[v for v in review['records'] if v['source']=='ESPN']:
        raise ValueError('P0_ESPN_STATUS_ROW_REPLAY_MISMATCH')
    if live:
        if not isinstance(original,dict) or original.get('fixture_id')!=target['canonical_id'] or original.get('league')!='NBA':
            raise Abstain('P0_IMMUTABLE_ORIGINAL_REQUIRED')
        if (original.get('fixture_start_utc')!=target['start_ts_utc'] or original.get('season')!=review['season'] or
                any(original[s]['provider_id']!=ctx[s]['provider_id'] for s in ('home','away')) or
                original.get('prediction_generated_at_utc',cutoff+1)>cutoff):
            raise ValueError('P0_ORIGINAL_FIXTURE_CLOCK_MISMATCH')
    items=list(candidates.values());boxes=[i[3] for i in items]
    scenarios=conditional_rotation(ctx,review,rosters,boxes,now=cutoff)
    minutes=None;why=None
    try:minutes=projection(ctx,review,rosters,boxes,generated_at_utc=cutoff)
    except (ValueError,KeyError,TypeError) as exc:why=str(exc)
    inputs=dict(context=ctx,review=review,rosters=rosters,scenarios=scenarios,minutes=minutes,
        minute_reason=why,generated_at_utc=cutoff,valid_until_utc=review['valid_until_utc'],
        box_pins=sorted(digest(b) for b in boxes))
    t=dict(league='NBA',season=review['season'],fixture_id=target['canonical_id'],
        fixture_start_utc=target['start_ts_utc'],home_team_id=target['home_team_id'],away_team_id=target['away_team_id'])
    # Only live, independently re-admitted native prices from this fixture,
    # available at the actual cutoff. No synthetic lines or borrowed V3 mass.
    accepted=[]
    if live:
        for wq in quotes:
            q=wq['payload']
            if (digest(q)!=wq['sha256'] or q.get('source_provider')!='THE_ODDS_API'
                    or q.get('publisher_price_time_verified') is not True
                    or q.get('settlement_scope')!='UNKNOWN'
                    or any(q.get(k)!=t[k] for k in ('league','season','fixture_id','fixture_start_utc','home_team_id','away_team_id'))
                    or not 0<q['published_at_utc']<=q['observed_at_utc']<=q['ingested_at_utc']<=cutoff
                    or cutoff-q['published_at_utc']>300):continue
            accepted.append(wq)
    prediction,_=project_live_scores([i[0] for i in items],t['home_team_id'],t['away_team_id'],
        [i[1] for i in items],t,cutoff,quotes=accepted,box_receipts=[i[2] for i in items],rotation_inputs=inputs)
    paired=prediction['components'].get('nba_p0_scenarios')
    if not paired:raise Abstain('P0_PAIRED_SCENARIO_UNAVAILABLE:'+str(prediction['components'].get('player_reason')))
    player=prediction['components']['player']
    for side in ('home','away'):
        for rotation in (player['historical_expected_minutes'][side],player['conditional_expected_minutes'][side]):
            if abs(sum(rotation.values())-240)>1e-6 or any(not 0<=v<=48+1e-8 for v in rotation.values()):
                raise ValueError('P0_ROTATION_CONSERVATION')
        if any(player['conditional_expected_minutes'][side].get(pid,0)!=0 for pid in player['confirmed_absences'][side]):
            raise ValueError('P0_OUT_NOT_ZERO')
    # The selected scenario's QMC paths already produced these distributions
    # inside the unchanged score engine. Persist them rather than simulate
    # again or borrow a V3 interval. Clock, seed and selected score must agree.
    import math
    qmc=prediction.get('qmc') or {}
    winner=prediction.get('winner')
    bands=prediction.get('intervals') or {}
    selected=paired['scenarios'][paired['primary']]['qmc']
    if (qmc.get('seed')!=paired['scenarios'][paired['primary']]['seed']
            or any(abs(prediction[k]-selected[k])>1e-8 for k in ('home','away','total'))
            or not isinstance(winner,(list,tuple)) or len(winner)!=3
            or any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1 for v in winner)
            or abs(sum(winner)-1)>1e-6
            or bands.get('status')!='RAW_MODEL_QUANTILES_NOT_CALIBRATED'
            or bands.get('scope')!='REGULATION_ONLY'
            or bands.get('scenarios')!=qmc.get('simulations')
            or not re.fullmatch('[0-9a-f]{64}',str(bands.get('sample_sha256')))):
        raise Abstain('P0_PRIMARY_DISTRIBUTION_BINDING_UNVERIFIED')
    rows=prediction.get('market') or []
    native_by_pin={q['sha256']:q['payload'] for q in accepted}
    market_rows=[]
    for row in rows:
        quote=native_by_pin.get(row.get('quote_sha256'))
        if quote is None or row.get('probability_scope')!='REGULATION_ONLY' or row.get('conditional_only') is not True:
            continue
        probs=row.get('probabilities')
        if not isinstance(probs,dict) or set(probs)!={'under','push','over'} or any(
                type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1 for v in probs.values()
                ) or abs(sum(probs.values())-1)>1e-6:
            continue
        expiry=min(quote['published_at_utc']+300,quote['observed_at_utc']+300,
                   review['valid_until_utc'],t['fixture_start_utc']-900)
        if expiry<=cutoff:continue
        market_rows.append(dict(row,published_at_utc=quote['published_at_utc'],valid_until_utc=expiry,
            observation_sha256=quote['observation_sha256'],native_quote_evidence_sha256=quote['native_quote_evidence_sha256']))
    market_status=('P0_RAW_REGULATION_PRICE_COMPARISON' if market_rows else
        'NO_FRESH_MATCHING_P0_PRICE' if accepted else price_status)
    # No changes to role weights here: flag implausible extrapolation using
    # the same six admitted team boxes; avoid a new model identity mid-release.
    from hybrid_engine.player_minutes import historical_minutes
    from hybrid_engine.p0_rotation_capacity import bounded_minutes
    minute_audit={};capacity_scenarios={};player_labels={}
    for side in ('home','away'):
        tid=t[side+'_team_id']
        recent=sorted((b for b in boxes if tid in (b['home_team_id'],b['away_team_id'])),
                      key=lambda b:(b['fixture_start_utc'],b['fixture_id']))[-6:]
        maxima={}
        for b in recent:
            for row in b['players']:
                if row['team_id']==tid:
                    pid=row['player_id'];maxima[pid]=max(maxima.get(pid,0.),historical_minutes(row))
        base=player['historical_expected_minutes'][side]
        excluded=set(player['confirmed_absences'][side]) | (set(base)&set(player['conditional_official_only_out_player_ids']))
        capacity_scenarios[side]=dict(S1=bounded_minutes(base,maxima),
            S2=bounded_minutes(base,maxima,excluded))
        # Names from the same pinned native roster, not a separate lookup.
        d,parsed=directories[tid]
        player_labels[side]={a['id']:a['displayName'] for a in parsed['athletes']
            if a['id'] in d['players']}
        if set(player_labels[side])!=set(d['players']):
            raise ValueError('P0_DISPLAY_DIRECTORY_NAME_BINDING')
        minute_audit[side]=[
            dict(player_id=pid,historical_max=maxima.get(pid),conditional_minutes=v,
                 reason='FULL_GAME_MINUTES' if v>=48-1e-8 else 'ABOVE_OBSERVED_SIX_GAME_MAX')
            for pid,v in player['conditional_expected_minutes'][side].items()
            if v>0 and (v>=48-1e-8 or (pid in maxima and v>maxima[pid]+1e-8))]
    result=dict(format='NBA_P0_CURRENT_ASSESSMENT_V1',status='OFFLINE_ARCHIVE_REPLAY_NOT_LIVE',
        fixture_id=t['fixture_id'],fixture_start_utc=t['fixture_start_utc'],season=t['season'],
        source_cutoff_utc=cutoff,computed_at_utc=int(time.time()),source_review_sha256=review_sha256,
        model_digest=MODEL_DIGEST,model_version=MODEL_VERSION,release_sha=release_sha,
        pdf_sha256=pdf_pin,extraction_sha256=review['official_extraction_receipt_sha256'],
        original_snapshot_sha256=digest(original) if original is not None else None,
        historical_box_count=len(boxes),historical_box_sha256=inputs['box_pins'],
        historical_team_coverage={s:sum(t[s+'_team_id'] in (b['home_team_id'],b['away_team_id']) for b in boxes) for s in ('home','away')},
        directory_player_counts={s:len(rosters[s]['players']) for s in ('home','away')},
        unseen_current_roster_players={s:scenarios['teams'][s]['unseen_current_roster_players'] for s in ('home','away')},
        paired=paired,primary_distribution=dict(scenario=paired['primary'],seed=qmc['seed'],
            winner=list(winner),intervals=bands,scope='REGULATION_ONLY',calibration_status='NOT_CALIBRATED'),
        p0_market=dict(status=market_status,rows=market_rows,accepted_quote_count=len(accepted),
            quote_evidence=accepted,scope='REGULATION_ONLY',settlement_verified=False,
            sample_sha256=bands['sample_sha256'],scenario=paired['primary'],calibration_status='NOT_CALIBRATED'),
        # Technical replay witnesses are separate from the original acceptance
        # flags. No inference of full participation, explicit meridiem or
        # independent medical confirmation from matching rows.
        gate_evidence=dict(pdf_body_and_extraction_pin_replayed=True,
            exact_native_fixture_and_ordered_team_pair_replayed=True,
            native_tipoff_utc=target['start_ts_utc'],
            official_target_rows=len(official_rows),official_rejected_rows=rejected,
            exact_official_and_espn_row_replay=True,
            full_report_completeness_verified=review.get('full_report_completeness_verified') is True,
            official_extraction_flag_verified=review['official_report'].get('extraction_verified') is True,
            pdf_clock_precisions=sorted({r['source_clock_precision'] for r in official_rows}),
            independent_status_verified_count=sum(r.get('independent_status_verified') is True for r in official_rows),
            unresolved_player_ids=player.get('unresolved_player_ids',[]),
            conditional_official_only_ids=player['conditional_official_only_out_player_ids'],
            full_minute_packet_present=minutes is not None,minute_packet_blocker=why,
            original_participation_gate_unchanged=True),
        rotation_extrapolation_audit=minute_audit,rotation_capacity_research=capacity_scenarios,
        directory_player_labels=player_labels,
        historical_minutes=player['historical_expected_minutes'],
        conditional_minutes=player['conditional_expected_minutes'],confirmed_absences=player['confirmed_absences'],
        official_only_out=player['conditional_official_only_out_player_ids'],
        eligible_for_original_forecast_metrics=False,forecast_created=False,production_changed=False,
        calibration_status='NOT_CALIBRATED',api_requests=0)
    if live:
        if output is None or not re.fullmatch('[0-9a-f]{40}',str(release_sha)):
            raise ValueError('P0_LIVE_RELEASE_OR_DIRECTORY_REQUIRED')
        if int(time.time())>=min(review['valid_until_utc'],t['fixture_start_utc']-900):
            raise Abstain('P0_CURRENT_CANDIDATE_EXPIRED_BEFORE_PUBLICATION')
        result['status']='ISOLATED_CURRENT_ASSESSMENT_NOT_ORIGINAL_FORECAST'
        folder=local_path(output);folder.mkdir(parents=True,exist_ok=True)
        p=digest(result)
        publish_json(folder/('nba-p0-assessment-'+p+'.json'),dict(payload=result,sha256=p))
        return dict(payload=result,sha256=p)
    return dict(payload=result,sha256=digest(result))


def nba_p0_offline_main():
    import argparse,json
    p=argparse.ArgumentParser(description='Read-only P0 wave-two archived evidence replay')
    p.add_argument('--root',required=True);p.add_argument('--review-sha',required=True,action='append')
    p.add_argument('--expect-boxes',type=int);p.add_argument('--summary',action='store_true')
    a=p.parse_args();results=[]
    for sha in a.review_sha:
        try:
            result=nba_p0_archive_assessment(a.root,sha)
            if a.expect_boxes is not None and result['payload']['historical_box_count']!=a.expect_boxes:
                raise ValueError('P0_EXPECTED_ARCHIVE_BOX_COUNT_MISMATCH')
            if a.summary:
                v=result['payload'];paired=v['paired']
                summary={k:v[k] for k in ('status','fixture_id','source_cutoff_utc','computed_at_utc',
                    'historical_box_count','historical_team_coverage','directory_player_counts',
                    'source_review_sha256','pdf_sha256','extraction_sha256','model_digest',
                    'confirmed_absences','official_only_out','unseen_current_roster_players',
                    'forecast_created','production_changed','api_requests')}
                summary.update(primary=paired['primary'],s2_conditional=paired['s2_conditional'],gate=paired['gate'],
                    scenario_scores=paired['scenarios'],
                    S1_minutes={k:sum(x.values()) for k,x in v['historical_minutes'].items()},
                    S2_minutes={k:sum(x.values()) for k,x in v['conditional_minutes'].items()},
                    S2_out_minutes={k:{pid:v['conditional_minutes'][k].get(pid) for pid in ids} for k,ids in v['confirmed_absences'].items()})
                result=dict(payload=v,sha256=result['sha256'],summary=summary)
            results.append(result)
        except (ValueError,KeyError,TypeError,OSError,RuntimeError,np.linalg.LinAlgError) as exc:
            results.append(dict(status='BLOCKED',review_sha256=sha,reason=str(exc),production_changed=False))
    print(json.dumps([dict(r['summary'],diagnostic_sha256=r['sha256']) if a.summary and 'summary' in r else r for r in results],indent=2,allow_nan=False))
    return 0 if all('payload' in r for r in results) else 2


if __name__=='__main__':
    raise SystemExit(nba_p0_offline_main())
