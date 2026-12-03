"""UTC delivery sidecars. Forecast snapshots are never edited to look newly generated."""
import asyncio
from datetime import datetime,timezone
import html
import json
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from core.team_identity import digest
from projection_integrity import assert_projection


def tsi(value):
    if value is None:return 'ayrı kaydedilmemiş / bilinmiyor'
    if type(value) is not int or value<=0:raise ValueError('UTC_INTEGER_REQUIRED')
    return datetime.fromtimestamp(value,ZoneInfo('Europe/Istanbul')).strftime('%d.%m.%Y %H:%M:%S TSİ')


class DeliveryJournal:
    """Dedicated test journal, physically separate from any prediction SQLite file."""
    def __init__(self,path):
        self.path=Path(path).absolute()
        if self.path.resolve()!=self.path or Path('/data') in self.path.parents or not self.path.parent.is_dir():
            raise ValueError('ISOLATED_DELIVERY_PATH_REQUIRED')
        with sqlite3.connect(self.path) as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS delivery_events
              (event_key TEXT PRIMARY KEY,payload TEXT NOT NULL,sha256 TEXT NOT NULL);
              CREATE TRIGGER IF NOT EXISTS delivery_no_update BEFORE UPDATE ON delivery_events
                BEGIN SELECT RAISE(ABORT,'IMMUTABLE_DELIVERY_EVENT'); END;
              CREATE TRIGGER IF NOT EXISTS delivery_no_delete BEFORE DELETE ON delivery_events
                BEGIN SELECT RAISE(ABORT,'IMMUTABLE_DELIVERY_EVENT'); END;''')

    def append(self,key,payload):
        if self.path.resolve()!=self.path:raise ValueError('DELIVERY_SYMLINK_REFUSED')
        body=json.dumps(payload,sort_keys=True,allow_nan=False)
        with sqlite3.connect(self.path,timeout=.2) as db:
            db.execute('INSERT OR IGNORE INTO delivery_events VALUES(?,?,?)',(key,body,digest(payload)))
            raw,pin=db.execute('SELECT payload,sha256 FROM delivery_events WHERE event_key=?',(key,)).fetchone()
        old=json.loads(raw)
        if digest(old)!=pin:raise ValueError('DELIVERY_HASH_MISMATCH')
        return old

    def read(self):
        with sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True) as db:
            rows=db.execute('SELECT payload,sha256 FROM delivery_events ORDER BY rowid').fetchall()
        values=[]
        for raw,pin in rows:
            p=json.loads(raw)
            if digest(p)!=pin:raise ValueError('DELIVERY_HASH_MISMATCH')
            values.append(p)
        return values

    def get(self,key):
        with sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=.2) as db:
            row=db.execute('SELECT payload,sha256 FROM delivery_events WHERE event_key=?',(key,)).fetchone()
        if row is None:return None
        p=json.loads(row[0])
        if digest(p)!=row[1]:raise ValueError('DELIVERY_HASH_MISMATCH')
        return p


def timeline(report,service,now):
    if 'timeline' in report:return dict(report['timeline'],response_prepared_at_utc=now)
    p=report.get('snapshot')
    if p is None:return None
    archived=None;ledger=getattr(service,'ledger',None)
    if ledger is not None:
        path=ledger.path
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2) as db:
            row=db.execute('SELECT snapshot_sha256,completed_utc FROM live_analysis_commit_receipts WHERE league=? AND fixture_id=? AND model_digest=?',
                (p['league'],p['fixture_id'],p['model_digest'])).fetchone()
        if row:
            if row[0]!=digest(p):raise ValueError('TIMELINE_COMMIT_PROOF_CONFLICT')
            archived=row[1]
    return dict(prediction_generated_at_utc=p.get('prediction_generated_at_utc'),
        snapshot_created_at_utc=p['created_at_utc'],first_archived_at_utc=archived,
        archive_published_at_utc=archived,tipoff_utc=p.get('fixture_start_utc'),telegram_reply_at_utc=None,
        response_prepared_at_utc=now,telegram_sent_at_utc=None,
        snapshot_sha256=digest(p),reused_forecast=report.get('new_record') is False)


def render_timeline(text,times):
    if times is None:return text
    text=text.replace('\nKayıt: ','\nİlk snapshot kaydı: ',1)
    lines=[text]
    if times.get('reused_forecast'):lines.append('İlk kayıtlı tahmin arşivden tekrar okundu; bu komutta yeniden üretilmedi. Ayrı bir araştırma adayı varsa hesap zamanı kendi kartında gösterilir.')
    lines.extend(['Üretim: '+tsi(times.get('prediction_generated_at_utc')),
        'İlk kalıcı arşiv: '+tsi(times.get('first_archived_at_utc')),
        'Yanıt hazırlandı: '+tsi(times['response_prepared_at_utc'])])
    # The server's accepted-send time is only known AFTER sendMessage completes.
    lines.append('Telegram gönderim zamanı: başarılı API yanıtında ayrı teslim kaydına alınır.')
    value='\n'.join(lines)
    if len(value.encode('utf-16-le'))//2>4096:raise ValueError('TIMELINE_MESSAGE_BUDGET')
    return value



def nba_p0_delivery_binding(report, state, parts, now):
    """Do not claim delivery until the API acknowledges the bound message."""
    import hashlib,re
    from hybrid_engine.accuracy_delivery import release_sha
    from hybrid_engine.production_mobile_ui import nba_p0_assessment_page
    from hybrid_engine.data import local_path
    from verified_analysis import MODEL_DIGEST
    w=report.get('nba_p0_current_assessment')
    if w is None:return None
    p=w['payload'];snapshot=report['snapshot']
    if (digest(p)!=w['sha256'] or p['original_snapshot_sha256']!=digest(snapshot) or
            p['fixture_id']!=snapshot['fixture_id'] or p['model_digest']!=MODEL_DIGEST or
            p['release_sha']!=release_sha() or not re.fullmatch('[0-9a-f]{40}',str(p['release_sha'])) or
            not p['source_cutoff_utc']<=p['computed_at_utc']<=now<
                min(p['paired']['source_valid_until_utc'],p['fixture_start_utc']-900)):
        raise ValueError('P0_DELIVERY_CANDIDATE_BINDING_OR_CLOCK')
    folder=local_path(state['nba_p0_archive_root'])/'roster'
    path=local_path(report['nba_p0_assessment_path'])
    if path.name!='nba-p0-assessment-'+w['sha256']+'.json' or not path.is_file() or path.stat().st_size>1024*1024 or json.loads(path.read_text())!=w:
        raise ValueError('P0_DELIVERY_DURABLE_ASSESSMENT_PIN')
    for key in ('pdf_sha256','extraction_sha256','source_review_sha256'):
        if not re.fullmatch('[0-9a-f]{64}',str(p[key])):raise ValueError('P0_DELIVERY_SOURCE_PIN')
    pdf=folder/('pdf-'+p['pdf_sha256']+'.pdf')
    if pdf.is_symlink() or not pdf.is_file() or not 8<=pdf.stat().st_size<=8*1024*1024 or hashlib.sha256(pdf.read_bytes()).hexdigest()!=p['pdf_sha256']:
        raise ValueError('P0_DELIVERY_PDF_PIN')
    ext=folder/('pdf-extraction-'+p['extraction_sha256']+'.json')
    if ext.is_symlink() or not ext.is_file() or ext.stat().st_size>512*1024:
        raise ValueError('P0_DELIVERY_EXTRACTION_FILE')
    e=json.loads(ext.read_text())
    if digest(e)!=p['extraction_sha256'] or e['source_pdf_sha256']!=p['pdf_sha256']:
        raise ValueError('P0_DELIVERY_EXTRACTION_PIN')
    rp=folder/('review-'+p['source_review_sha256']+'.json')
    if rp.is_symlink() or not rp.is_file() or rp.stat().st_size>1024*1024:raise ValueError('P0_DELIVERY_REVIEW_FILE')
    review=json.loads(rp.read_text())
    if review['sha256']!=p['source_review_sha256'] or digest(review['payload'])!=review['sha256']:
        raise ValueError('P0_DELIVERY_REVIEW_PIN')
    page=nba_p0_assessment_page(w)
    indices=[i for i,v in enumerate(parts) if v==page]
    mobile=report.get('p0_mobile_card') is True
    token=None
    if mobile:
        token=report.get('p0_mobile_token')
        if not re.fullmatch('[0-9a-f]{12}',str(token)):raise ValueError('P0_DELIVERY_CARD_TOKEN')
        entry=state.get('premium_reports',{}).get(token)
        markup=report.get('reply_markup')
        callbacks=[b.callback_data for row in markup.inline_keyboard for b in row] if markup else []
        if (not entry or parts!=[entry['summary']] or indices or
                entry.get('p0_candidate_sha256')!=w['sha256'] or
                entry.get('p0_candidate_page_sha256')!=digest(page) or
                (entry.get('section_pages',{}).get('audit') or [None])[0]!=page or
                not all(('zdec:' if entry.get('decision_card') else 'zui:')+token+':'+k in callbacks for k in
                    ('period','ranges','market','audit','roster','archive','summary')) or
                (entry.get('decision_card') and 'zdec:'+token+':refresh' not in callbacks)):
            raise ValueError('P0_DELIVERY_MOBILE_RENDER_BINDING')
    elif len(indices)!=1:raise ValueError('P0_DELIVERY_RENDER_BINDING')
    return dict(candidate_sha256=w['sha256'],original_snapshot_sha256=digest(snapshot),
        original_model_digest=snapshot['model_digest'],model_digest=p['model_digest'],
        release_sha=p['release_sha'],pdf_sha256=p['pdf_sha256'],extraction_sha256=p['extraction_sha256'],
        source_review_sha256=p['source_review_sha256'],candidate_part_index=None if mobile else indices[0],
        mobile_card=mobile,card_token=token,candidate_page_sha256=digest(page),
        candidate_section='audit' if mobile else None,
        primary=p['paired']['primary'],s2_conditional=p['paired']['s2_conditional'],
        source_valid_until_utc=p['paired']['source_valid_until_utc'],
        fixture_start_utc=p['fixture_start_utc'])


def visual_summary_enabled():
    import os
    return os.environ.get('ZEYNAL_VISUAL_SUMMARY')=='1'


async def prepare_visual_summary(body):
    """Optional bounded renderer. Failure before transport retains native text."""
    if not visual_summary_enabled():return None
    try:
        from hybrid_engine.production_mobile_ui import visual_summary_png
        return await asyncio.wait_for(asyncio.to_thread(visual_summary_png,body),timeout=4)
    except (ImportError,OSError,ValueError,TypeError,AttributeError,RuntimeError,asyncio.TimeoutError):
        import logging
        logging.getLogger(__name__).warning('Visual summary renderer unavailable; native text retained')
        return None


async def prepare_visual_panel(body,page=0,*,match_name=None):
    if not visual_summary_enabled():return None
    try:
        from hybrid_engine.production_mobile_ui import visual_summary_panel
        return await asyncio.wait_for(asyncio.to_thread(visual_summary_panel,body,page,match_name=match_name),timeout=4)
    except (ImportError,OSError,ValueError,TypeError,AttributeError,RuntimeError,asyncio.TimeoutError):
        import logging
        logging.getLogger(__name__).warning('Visual page unavailable; existing card retained')
        return None


def visual_match_name(entry):
    fixture=entry.get('decision_fixture') or {}
    home=fixture.get('home');away=fixture.get('away')
    if isinstance(home,str) and isinstance(away,str) and home.strip() and away.strip():
        return home+' – '+away
    return None


def visual_navigation_markup(markup,token,section,logical_page,visual_page,count):
    from telegram import InlineKeyboardButton,InlineKeyboardMarkup
    if count<=1:return markup
    rows=[list(row) for row in markup.inline_keyboard]
    prefix=f'zdec:{token}:{section}:{logical_page}:'
    nav=[]
    if visual_page>0:nav.append(InlineKeyboardButton('‹ Sayfa',callback_data=prefix+str(visual_page-1)))
    nav.append(InlineKeyboardButton(f'Sayfa {visual_page+1}/{count}',callback_data=prefix+str(visual_page)))
    if visual_page+1<count:nav.append(InlineKeyboardButton('Sayfa ›',callback_data=prefix+str(visual_page+1)))
    rows.insert(0,nav)
    return InlineKeyboardMarkup(rows)


def visual_summary_body(entry,now):
    """Apply existing freshness rules at display time, not a new analysis."""
    from hybrid_engine.telegram_premium_ui import page_view
    from hybrid_engine.production_mobile_ui import decision_expiry_note
    view=entry
    if entry.get('p0_candidate_sha256'):
        view=dict(entry,current_assessment_panels=True,
            current_assessment_valid_until_utc=entry['p0_candidate_valid_until_utc'])
    body,_=page_view(view,'summary',0,now=now)
    return decision_expiry_note(entry,'summary',body,now) if entry.get('decision_card') else body


VISUAL_CAPTION='Ham model · kalibrasyon teyitsiz.'
VISUAL_COMPANION_CAPTION='Görsel kopya · ayrıntılar ve düğmeler önceki metin kartında.'


def install_decision_callbacks(application):
    """UI-only handler in a distinct namespace; legacy zui callbacks remain untouched."""
    from telegram.ext import CallbackQueryHandler,ApplicationHandlerStop
    if application.bot_data.get('decision_callback_installed'):return

    async def callback(update,context):
        from hybrid_engine.production_mobile_ui import (
            decision_keyboard,decision_three_market_pages,decision_roster_summary,decision_p0_periods,decision_expiry_note)
        from hybrid_engine.telegram_premium_ui import page_view
        from hybrid_engine.elite_render import split_blocks
        from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
        query=update.callback_query
        if query is None or update.effective_chat is None:return
        fields=(query.data or '').split(':')
        if len(fields) not in (3,4,5) or fields[0]!='zdec':return
        _,token,section=fields[:3]
        state=application.bot_data;cache=state.get('premium_reports',{})
        entry=cache.get(token)
        if not entry or not entry.get('decision_card'):
            await query.answer('Kart oturumu kapandı. /analyze ile yeni kart açın.',show_alert=True)
            raise ApplicationHandlerStop
        if entry.get('chat_id')!=update.effective_chat.id:
            await query.answer('Yetkisiz kart.',show_alert=True)
            raise ApplicationHandlerStop
        page=int(fields[3]) if len(fields)>=4 else 0
        visual_page=int(fields[4]) if len(fields)==5 else 0
        if len(fields)==5 and not getattr(query.message,'photo',None):raise ApplicationHandlerStop
        now=int(time.time())
        if section=='refresh':
            if entry.get('restored_archive_session') or now>=entry['tipoff_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:
                await query.answer('Arşiv veya kapalı maç penceresi; yenilenemez.',show_alert=True)
                raise ApplicationHandlerStop
            # Use the actual selected analysis service, not a new engine or
            # fabricated /analyze update. Existing admission remains unchanged.
            fid=entry['decision_fixture']['fixture_id']
            # The NBA P0 service joins the in-flight /analyze task as well as refresh.
            try:
                await query.answer('Mevcut maç ve geçerli kaynak kayıtları kontrol ediliyor…')
                f=entry['decision_fixture'];service=state['verified_analysis_service']
                result=await service.analyze(f['league'],f['day'],f['home'],f['away'])
                from hybrid_engine.production_mobile_ui import compact_report
                result=compact_report(result)
                if (result.get('status')!='ANALYSIS_OK' or not result.get('p0_mobile_card') or
                        result.get('snapshot',{}).get('fixture_id')!=fid or
                        digest(result['snapshot'])!=entry['decision_original_sha256']):
                    raise ValueError('DECISION_REFRESH_ORIGINAL_BINDING')
                await reply_analysis(update,context,result,service)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning('Decision refresh unavailable: %s',type(exc).__name__)
                # Do not attribute an arbitrary transport/render error to P0
                # archive admission. The existing analysis service reports
                # its own P0 abstention in the returned summary.
                code=str(exc) if isinstance(exc,ValueError) and str(exc).isupper() and len(str(exc))<=100 and str(exc).replace('_','').isalnum() else type(exc).__name__
                failure_text='Yenileme doğrulanamadı; önceki kart ve ilk tahmin korundu. Tanı: '+code
                if getattr(query.message,'photo',None):
                    try:
                        await query.edit_message_caption(caption=failure_text,reply_markup=query.message.reply_markup)
                    except Exception:pass
                else:
                    await query.message.reply_text(failure_text)
            raise ApplicationHandlerStop
        if section not in ('summary','period','ranges','market','audit','roster','archive'):
            return
        await query.answer()
        view=entry
        if section=='market':
            # Page 2 uses the existing bulletin reader and same original match
            # context. Raw program only unless already bound pages exist.
            if page==1 and len(fields)!=5 and not entry.get('restored_archive_session') and now<entry['tipoff_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:
                fixture=entry.get('roster_context')
                bulletin=state.get('iddaa_bulletin')
                valid=entry.get('iddaa_bulletin_expires_at_utc',0)
                if fixture and bulletin and (not entry.get('section_pages',{}).get('iddaa') or now>=valid):
                    try:
                        from hybrid_engine.isolated_execution import optional_source_thread
                        from hybrid_engine.iddaa_bulletin import fixture_pages
                        observed=await asyncio.wait_for(optional_source_thread(bulletin.review,'NBA',fixture,return_observation=True),timeout=12)
                        if isinstance(observed,dict):
                            pages=fixture_pages(observed)
                            entry=dict(cache.get(token,entry),section_pages=dict(cache.get(token,entry)['section_pages']))
                            entry['section_pages']['iddaa']=pages
                            entry['iddaa_bulletin_expires_at_utc']=min(observed['observed_at_utc']+60,entry['tipoff_utc'])
                            cache[token]=entry
                    except (ValueError,KeyError,TypeError,OSError,RuntimeError,TimeoutError):
                        pass
            now=int(time.time())
            pages=decision_three_market_pages(entry,now)
            if not 0<=page<3:raise ApplicationHandlerStop
            body=pages[page];count=3
        else:
            if section=='roster':
                view=dict(entry,sections=dict(entry['sections']),section_pages=dict(entry['section_pages']))
                # Only the exact two-team, ID-deduplicated view is exposed here.
                # Unfiltered source pages remain archived, never in the roster UI.
                view['section_pages']['roster']=[decision_roster_summary(entry,now)]
                view['sections']['roster']='\n\n'.join(view['section_pages']['roster'])
            if section=='audit' and entry.get('section_pages',{}).get('p0_roster'):
                view=dict(entry,sections=dict(entry['sections']),section_pages=dict(entry['section_pages']))
                view['section_pages']['audit']=[*entry['section_pages']['audit'],*entry['section_pages']['p0_roster']]
                view['sections']['audit']='\n\n'.join(view['section_pages']['audit'])
            if entry.get('p0_candidate_sha256') and section in ('summary','period','ranges'):
                view=dict(view,current_assessment_panels=True,
                    current_assessment_valid_until_utc=entry['p0_candidate_valid_until_utc'])
            if section=='period' and page==0 and entry.get('decision_p0_period_scores'):
                view=dict(view,sections=dict(view['sections']),section_pages=dict(view['section_pages']))
                view['section_pages']['period']=[decision_p0_periods(entry,now),*view['section_pages']['period'][1:]]
            try:body,count=page_view(view,section,page,now=now)
            except (ValueError,KeyError):raise ApplicationHandlerStop
            body=decision_expiry_note(entry,section,body,now)
            if entry.get('p0_candidate_sha256') and section=='audit' and now>=entry['p0_candidate_valid_until_utc']:
                body='⚠️ P0 kaynak süresi doldu; arşiv görünümü.\n\n'+body
        if len(body.encode('utf-16-le'))//2>4096:
            body='Bu sayfanın sunum sınırı aşıldı. İlk tahmin ve kaynak arşivi korundu.'
        try:
            markup=decision_keyboard(token,section=section,page=page,pages=count)
            # Telegram cannot edit a photo into a text message. Keep P0's
            # canonical same-message acceptance path strictly unchanged.
            from_photo=bool(getattr(query.message,'photo',None))
            if from_photo and entry.get('p0_candidate_sha256'):
                raise ValueError('P0_PHOTO_CALLBACK_REFUSED')
            if from_photo:
                panel=await prepare_visual_panel(body,visual_page,match_name=visual_match_name(entry))
                if panel is None:
                    # No new messages and no loss of navigation on failure.
                    try:
                        await query.edit_message_caption(caption='Görsel sayfa açılamadı; mevcut kart korundu.',reply_markup=query.message.reply_markup)
                    except Exception:pass
                    raise ApplicationHandlerStop
                png,visual_count=panel
                markup=visual_navigation_markup(markup,token,section,page,visual_page,visual_count)
                import io
                from telegram import InputMediaPhoto
                stream=io.BytesIO(png);stream.name='zeynal-summary.png'
                sent=await query.edit_message_media(InputMediaPhoto(stream,caption=VISUAL_CAPTION),reply_markup=markup)
            else:
                # Native text sessions stay native; P0 exact edit proof intact.
                sent=await query.edit_message_text(body,parse_mode='HTML',disable_web_page_preview=True,reply_markup=markup)
            if section=='audit' and page==0 and entry.get('p0_initial_delivery_key'):
                await asyncio.to_thread(record_nba_p0_detail_delivery,state['delivery_journal'],entry,token,body,sent,
                    getattr(query.message,'message_id',None),getattr(update,'update_id',None))
        except ApplicationHandlerStop:
            raise
        except Exception as exc:
            if 'Message is not modified' not in str(exc):
                import logging
                logging.getLogger(__name__).warning('Decision callback unconfirmed: %s',type(exc).__name__)
        raise ApplicationHandlerStop

    application.add_handler(CallbackQueryHandler(callback,
        pattern=r'^zdec:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|refresh)(?::[0-9]{1,3}(?::[0-9]{1,2})?)?$'),group=-50)
    application.bot_data['decision_callback_installed']=True


async def reply_analysis(update,context,report,service):
    refresh=getattr(update,'callback_query',None) is not None
    message=update.effective_message if refresh else update.message
    if message is None:raise ValueError('TELEGRAM_REPLY_MESSAGE_REQUIRED')
    if report.get('p0_mobile_card'):install_decision_callbacks(context.application)
    now=int(time.time())
    from hybrid_engine.production_mobile_ui import europe_display_only
    report=europe_display_only(report,context.application.bot_data,now)
    p=report.get('snapshot',{}).get('prediction',{})
    if 'quarters' in p:assert_projection(p)
    times=await asyncio.to_thread(timeline,report,service,now)
    parts=list(report.get('html_parts') or [report['html']])
    p0=await asyncio.to_thread(nba_p0_delivery_binding,report,context.application.bot_data,parts,now)
    # The mobile candidate already identifies its own clock. The delivery
    # journal below still binds the immutable original and Telegram response.
    if not report.get('compact_candidate_summary'):
        parts[-1]=render_timeline(parts[-1],times)
    journal=context.application.bot_data.get('delivery_journal')
    key=digest(dict(update_id=update.update_id,chat=update.effective_chat.id,kind='REFRESH' if refresh else 'ANALYZE')) if journal else None
    acceptance=None
    if p0 and not journal:raise ValueError('P0_DELIVERY_JOURNAL_REQUIRED')
    if journal:
        from hybrid_engine.accuracy_delivery import release_sha
        tokens=(getattr(message,'text',None) or '').split()
        league=tokens[1].upper() if len(tokens)>1 else None
        status=report.get('status')
        if not refresh and league in ('NBA','EUROLEAGUE','EUROCUP') and status in (
                'ANALYSIS_OK','EUROPE_HYBRID_OK','FORWARD_EUROLEAGUE_OK','FROZEN_REPLAY_OK','NBA_ARCHIVE_REPLAY_OK'):
            acceptance=dict(league=league,release_sha=release_sha(),report_status=status,
                has_buttons=report.get('reply_markup') is not None)
    # Only exact, bound mobile summaries qualify. European and P0 paths
    # retain canonical native text delivery; visual companions are separate.
    visual_entry=None;visual_body=None;primary_png=None;primary_markup=None;companion=False
    if visual_summary_enabled() and len(parts)==1 and report.get('reply_markup'):
        try:
            callback_data=report['reply_markup'].inline_keyboard[0][0].callback_data
            token=callback_data.split(':')[1]
            e=context.application.bot_data.get('premium_reports',{}).get(token)
            if e and e.get('summary')==parts[0] and (e.get('decision_card') or e.get('europe_context')):
                visual_entry=e
                if e.get('decision_card') and not p0 and not e.get('p0_candidate_sha256'):
                    visual_body=visual_summary_body(e,int(time.time()))
                    panel=await prepare_visual_panel(visual_body,match_name=visual_match_name(e))
                    if panel is not None:
                        primary_png,visual_count=panel
                        primary_markup=visual_navigation_markup(report['reply_markup'],token,'summary',0,0,visual_count)
                else:companion=True
        except (ValueError,KeyError,AttributeError,TypeError,IndexError):
            visual_entry=None
    refresh_photo=refresh and bool(getattr(message,'photo',None))
    if refresh_photo and visual_entry is not None and not companion and primary_png is None:
        raise ValueError('VISUAL_REFRESH_RENDER_UNAVAILABLE')
    for i,text in enumerate(parts):
        if len(text.encode('utf-16-le'))//2>4096:raise ValueError('TELEGRAM_MESSAGE_BUDGET')
        part_key=key+':part:'+str(i) if journal else None
        request_pin=digest(update.callback_query.data if refresh else getattr(message,'text',''))
        prior=await asyncio.to_thread(journal.get,part_key+':result') if journal else None
        if p0 and int(time.time())>=min(p0['source_valid_until_utc'],p0['fixture_start_utc']-900):
            raise ValueError('P0_DELIVERY_EXPIRED_BEFORE_SEND')
        if prior:
            if p0 and (prior.get('nba_p0_binding')!=p0 or prior.get('message_sha256')!=digest(text)):
                raise ValueError('P0_DELIVERY_REPLAY_CONFLICT')
            if prior.get('request_sha256')!=request_pin:raise ValueError('DELIVERY_UPDATE_ID_CONFLICT')
            if prior['status']!='TELEGRAM_ACCEPTED':raise ValueError('PRIOR_DELIVERY_UNCONFIRMED_NEW_USER_COMMAND_REQUIRED')
            from types import SimpleNamespace
            sent=SimpleNamespace(date=datetime.fromtimestamp(prior['telegram_sent_at_utc'],timezone.utc),message_id=prior['telegram_message_id'])
            continue
        event=dict(record_type='TELEGRAM_REFRESH_DELIVERY' if refresh else 'TELEGRAM_ANALYSIS_DELIVERY',timeline=times,update_id=getattr(update,'update_id',None),
            part_index=i,part_count=len(parts),request_sha256=request_pin,message_sha256=digest(text),attempted_at_utc=int(time.time()),telegram_sent_at_utc=None)
        png=primary_png if i==0 else None
        if png is not None:
            import hashlib
            # Legacy transport evidence is text-specific. Do not claim its
            # acceptance for a photo. Preserve separate exact visual pins.
            event.update(delivery_kind='TELEGRAM_VISUAL_SUMMARY_EDIT' if refresh_photo else 'TELEGRAM_VISUAL_SUMMARY',
                canonical_summary_sha256=digest(text),rendered_summary_sha256=digest(visual_body),
                media_sha256=hashlib.sha256(png).hexdigest(),message_sha256=digest(VISUAL_CAPTION))
        elif acceptance:event['release_acceptance']=acceptance
        if p0:event['nba_p0_binding']=p0
        if journal:await asyncio.to_thread(journal.append,part_key+':attempt',dict(event,status='ATTEMPTED'))
        try:
            if png is not None:
                import io
                stream=io.BytesIO(png);stream.name='zeynal-summary.png'
                if refresh_photo:
                    from telegram import InputMediaPhoto
                    sent=await update.callback_query.edit_message_media(InputMediaPhoto(stream,caption=VISUAL_CAPTION),reply_markup=primary_markup)
                else:
                    sent=await message.reply_photo(stream,caption=VISUAL_CAPTION,reply_markup=primary_markup)
            else:
                sent=await message.reply_text(text,parse_mode='HTML',disable_web_page_preview=True,
                    reply_markup=report.get('reply_markup') if i==0 else None)
        except Exception as exc:
            if journal:await asyncio.to_thread(journal.append,part_key+':result',dict(event,status='NOT_CONFIRMED',error_type=type(exc).__name__))
            raise
        if journal:
            date=getattr(sent,'edit_date' if png is not None and refresh_photo else 'date',None)
            stamp=int(date.timestamp()) if isinstance(date,datetime) and date.tzinfo is not None else None
            await asyncio.to_thread(journal.append,part_key+':result',dict(event,
                status='TELEGRAM_ACCEPTED' if stamp is not None else 'SERVER_DATE_UNAVAILABLE',
                telegram_sent_at_utc=stamp,telegram_reply_at_utc=stamp,telegram_ack_at_utc=int(time.time()),
                telegram_message_id=getattr(sent,'message_id',None)))
    if p0:
        # Confirm all parts and specifically the scenario page. An HTTP ACK
        # without a real message ID/time cannot close the isolated gate.
        records=[]
        for i,text in enumerate(parts):
            rr=await asyncio.to_thread(journal.get,key+':part:'+str(i)+':result')
            if (not rr or rr.get('status')!='TELEGRAM_ACCEPTED' or
                    rr.get('nba_p0_binding')!=p0 or rr.get('message_sha256')!=digest(text) or
                    type(rr.get('telegram_message_id')) is not int or rr['telegram_message_id']<=0 or
                    type(rr.get('telegram_sent_at_utc')) is not int or
                    type(rr.get('telegram_ack_at_utc')) is not int or
                    not rr['attempted_at_utc']<=rr['telegram_ack_at_utc'] or
                    not 0<rr['telegram_sent_at_utc']<=rr['telegram_ack_at_utc']<
                        min(p0['source_valid_until_utc'],p0['fixture_start_utc']-900)):
                raise ValueError('P0_TELEGRAM_ALL_PARTS_ACK_UNCONFIRMED')
            records.append(dict(part_index=i,message_id=rr['telegram_message_id'],
                message_sha256=rr['message_sha256'],telegram_sent_at_utc=rr['telegram_sent_at_utc'],
                telegram_ack_at_utc=rr['telegram_ack_at_utc']))
        if p0.get('mobile_card'):
            # One actual summary message is not proof the detail was seen.
            receipt=dict(status='ISOLATED_TELEGRAM_SUMMARY_DELIVERED_DETAILS_PENDING',
                binding=p0,parts=records,completed_at_utc=max(x['telegram_ack_at_utc'] for x in records),
                live_production_acceptance=False)
            saved=await asyncio.to_thread(journal.append,key+':nba-p0-summary',receipt)
            if saved!=receipt:raise ValueError('P0_SUMMARY_RECEIPT_CONFLICT')
            entry=context.application.bot_data['premium_reports'].get(p0['card_token'])
            if entry is None or entry.get('p0_candidate_sha256')!=p0['candidate_sha256']:
                raise ValueError('P0_MOBILE_CACHE_CHANGED')
            # In-memory only; restored sessions are archive views.
            entry['p0_initial_delivery_key']=key
        else:
            await asyncio.to_thread(journal.append,key+':nba-p0-acceptance',
                dict(status='ISOLATED_TELEGRAM_CANDIDATE_DELIVERED_NOT_PRODUCTION_ACCEPTANCE',
                    binding=p0,parts=records,completed_at_utc=max(x['telegram_ack_at_utc'] for x in records),
                    live_production_acceptance=False))
    if acceptance and primary_png is None:
        context.application.bot_data.setdefault('last_analysis_delivery_updates',{})[acceptance['league']]=(
            update.update_id,len(parts))
    # Only after the canonical text and its receipt have been completed.
    # No acceptance flag, callback or forecast side effect on the companion.
    if companion and visual_entry is not None:
        try:
            body=visual_summary_body(visual_entry,int(time.time()))
            png=await prepare_visual_summary(body)
            if png is not None:
                import io
                stream=io.BytesIO(png);stream.name='zeynal-summary.png'
                await message.reply_photo(stream,caption=VISUAL_COMPANION_CAPTION)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning('Optional visual copy unavailable: %s',type(exc).__name__)
    return sent


def record_nba_p0_detail_delivery(journal,entry,token,body,sent,message_id,update_id):
    """Accept actual Telegram edit of the exact candidate detail, not a cached page."""
    if entry.get('restored_archive_session') or not entry.get('p0_initial_delivery_key'):
        return False
    key=entry['p0_initial_delivery_key']
    summary=journal.get(key+':nba-p0-summary')
    if not summary or summary['status']!='ISOLATED_TELEGRAM_SUMMARY_DELIVERED_DETAILS_PENDING':
        raise ValueError('P0_DETAIL_SUMMARY_RECEIPT_MISSING')
    binding=summary['binding'];now=int(time.time())
    deadline=min(binding['source_valid_until_utc'],binding['fixture_start_utc']-900)
    edit_date=getattr(sent,'edit_date',None)
    stamp=int(edit_date.timestamp()) if isinstance(edit_date,datetime) and edit_date.tzinfo is not None else None
    if (not binding.get('mobile_card') or binding['card_token']!=token or
            binding['candidate_sha256']!=entry.get('p0_candidate_sha256') or
            binding['candidate_page_sha256']!=entry.get('p0_candidate_page_sha256') or
            digest(body)!=binding['candidate_page_sha256'] or
            len(summary['parts'])!=1 or type(message_id) is not int or message_id<=0 or
            summary['parts'][0]['message_id']!=message_id or getattr(sent,'message_id',None)!=message_id or
            type(update_id) is not int or type(stamp) is not int or
            not summary['parts'][0]['telegram_sent_at_utc']<=stamp<=now<deadline):
        return False
    detail=dict(section='audit',page=0,delivery_kind='TELEGRAM_EDIT_ACK',
        callback_update_id=update_id,message_id=message_id,message_sha256=digest(body),
        telegram_sent_at_utc=stamp,telegram_ack_at_utc=now)
    receipt=dict(status='ISOLATED_TELEGRAM_CANDIDATE_DELIVERED_NOT_PRODUCTION_ACCEPTANCE',
        binding=binding,parts=summary['parts'],detail_delivery=detail,completed_at_utc=now,
        live_production_acceptance=False)
    saved=journal.append(key+':nba-p0-acceptance',receipt)
    return saved.get('binding')==binding and saved.get('detail_delivery',{}).get('message_sha256')==digest(body)
