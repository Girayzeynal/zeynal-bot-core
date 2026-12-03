"""Autonomous on-demand NBA evidence workflow for the isolated Telegram bot.

One /analyze is the trigger: reply with the immutable model forecast first,
then deliver fresh, source-labeled roster evidence and attempt the prospective
player-minutes collection automatically. Never change the original forecast or
claim an uncalibrated player model was applied. All source work is bounded.
"""
import asyncio
import html
import time

from hybrid_engine.current_roster import context_for,render_review
from hybrid_engine.data import local_path
from hybrid_engine.player_inputs import collect
from hybrid_engine.elite_render import split_blocks


def admission(snapshot,now):
    """Only a truly future NBA match gets present-day live roster observations."""
    if not isinstance(snapshot,dict) or snapshot.get('league')!='NBA':
        return 'NOT_AN_NBA_SNAPSHOT'
    start=snapshot.get('fixture_start_utc')
    if type(start) is not int or start<=now:
        return 'MATCH_ALREADY_STARTED_NO_PREMATCH_BACKFILL'
    try:
        context_for(snapshot)
    except (ValueError,KeyError,TypeError):
        return 'SNAPSHOT_OR_SOURCE_IDENTITY_UNVERIFIED'
    return 'FUTURE_FIXTURE_VERIFIED_CONTEXT'


async def collect_auto(snapshot,reviewer,assets,directory,*,now=None,
                       review_call=None,input_call=None,
                       roster_timeout=20,input_timeout=55):
    """Return an honest append-only sidecar; source failures never block score."""
    now=int(time.time()) if now is None else now
    gate=admission(snapshot,now)
    result=dict(format='AUTO_NBA_PLAYER_OBSERVATION_V1',
        status='BLOCKED',reason=None,roster_report=None,
        player_input_status='NOT_ATTEMPTED',player_input_reason=None,
        forecast_changed=False,model_coefficients_applied=False,
        calibration_status='NOT_CALIBRATED',production_changed=False,
        original_forecast_digest_verified=False)
    if gate!='FUTURE_FIXTURE_VERIFIED_CONTEXT':
        result['reason']=gate
        return result
    context=context_for(snapshot)
    result['original_forecast_digest_verified']=True
    reviewer_call=review_call or reviewer.review
    try:
        review=await asyncio.wait_for(
            asyncio.to_thread(reviewer_call,context),timeout=roster_timeout)
        if (review.get('fixture_id')!=snapshot['fixture_id'] or
            review.get('original_snapshot_sha256')!=context['original_snapshot_sha256'] or
            review.get('fixture_start_utc')!=snapshot['fixture_start_utc']):
            raise ValueError('AUTOMATIC_ROSTER_FORECAST_BINDING')
        result['status']='ROSTER_OBSERVED'
        result['roster_status']=review.get('status')
        result['roster_observed_at_utc']=review.get('observed_at_utc')
        result['roster_valid_until_utc']=review.get('valid_until_utc')
        result['roster_report']=render_review(review)
        result['espn_observations']=sum(r.get('source')=='ESPN' for r in review.get('records',[]))
        result['official_pdf_observations']=sum(r.get('source')=='NBA_OFFICIAL_PDF'
                                                 for r in review.get('records',[]))
        result['official_pdf_status']=review.get('official_code')
    except asyncio.TimeoutError:
        result.update(status='ROSTER_UNAVAILABLE',reason='ROSTER_SOURCE_TIME_BUDGET')
    except (ValueError,KeyError,TypeError,OSError):
        result.update(status='ROSTER_UNAVAILABLE',reason='ROSTER_SOURCE_OR_BINDING_UNAVAILABLE')

    if int(time.time()) >= snapshot['fixture_start_utc']-900:
        result['player_input_status']='NOT_ATTEMPTED_SAFE_WINDOW_CLOSED'
        return result
    if assets is None or directory is None:
        result['player_input_status']='NOT_CONFIGURED'
        return result
    try:
        collector=input_call or collect
        attempt=await asyncio.wait_for(asyncio.to_thread(
            collector,snapshot,assets,local_path(directory),reviewer=reviewer,refresh_expired=True),timeout=input_timeout)
        result['player_input_status']=attempt.get('status','UNKNOWN')
        result['player_input_reason']=attempt.get('reason')
        result['real_minutes_sha256']=attempt.get('projection')
        result['minutes_first_archived_at_utc']=attempt.get('first_archived_at_utc')
        result['minutes_new_record']=attempt.get('new_record') is True
        result['conditional_score']=attempt.get('conditional_score')
        result['model_coefficients_applied']=False
        result['original_forecast_digest_verified']=bool(
            attempt.get('forecast_changed') is False)
        if attempt.get('forecast_changed') is not False or attempt.get('production_changed') is not False:
            raise ValueError('PLAYER_AUTOMATION_FORECAST_CHANGED')
        if attempt.get('status') not in (
            'BLOCKED','PROSPECTIVE_MINUTES_ARCHIVED','EXISTING_MINUTES_REPLAY'):
            result['player_input_status']='UNVERIFIED_COLLECTION_STATUS'
            result['real_minutes_sha256']=None
    except asyncio.TimeoutError:
        result.update(player_input_status='SOURCE_TIME_BUDGET',player_input_reason='INPUT_COLLECTION_TIMEOUT')
    except (ValueError,KeyError,TypeError,OSError):
        result.update(player_input_status='SOURCE_OR_ARCHIVE_UNAVAILABLE',
                      player_input_reason='INPUT_COLLECTION_EXCEPTION')
    return result


async def refresh_for_context(context,ledger,config,rotation_cycle=None,*,loader=None,collector=None):
    """Refresh an expired roster card through the same minutes pipeline as /analyze.

    Bind to the original immutable forecast, never to a later assessment.
    A successful collection wakes the existing serial rotation worker only.
    """
    from hybrid_engine.player_inputs import load_snapshot
    snapshot=await asyncio.wait_for(asyncio.to_thread(loader or load_snapshot,ledger,context['fixture_id']),timeout=8)
    if context_for(snapshot)!=context:
        raise ValueError('ROSTER_REVIEW_CONTEXT_CONFLICT')
    result=await (collector or collect_auto)(snapshot,config['reviewer'],config['assets'],config['directory'])
    if result.get('forecast_changed') is not False or result.get('production_changed') is not False:
        raise ValueError('PLAYER_AUTOMATION_FORECAST_CHANGED')
    if result.get('minutes_new_record') is True and result.get('player_input_status')=='PROSPECTIVE_MINUTES_ARCHIVED':
        wake=getattr(rotation_cycle,'request_fixture',None)
        if callable(wake):
            try:wake(snapshot,source_changed=True)
            except (ValueError,KeyError,TypeError,RuntimeError):pass
    return result


def render_auto(result):
    """Keep source/score boundary explicit in the automatically sent follow-up."""
    esc=html.escape
    lines=['<b>OTOMATİK NBA OYUNCU / KADRO KONTROLÜ</b>',
        'Bu rapor için yeni Telegram komutu veya UserLAnd işlemi gerekmez.',
        'İlk skor tahmini korunur. Bu bölüm kaynak ve dakika girdisi denetimidir; seçili skor modelinden ayrıdır.']
    status=result.get('status','UNKNOWN')
    if status=='ROSTER_OBSERVED':
        lines.append('ESPN gözlemleri: '+str(result.get('espn_observations',0))+
            ' | NBA resmî PDF gözlemleri: '+str(result.get('official_pdf_observations',0)))
        lines.append('Resmî PDF durumu: '+esc(str(result.get('official_pdf_status') or 'DOĞRULANMADI')))
    else:
        lines.append('Güncel kaynak: '+esc(str(result.get('reason') or status))+
            '. Bu, oyuncuların sağlıklı veya eksiksiz olduğu anlamına gelmez.')
    observed=result.get('player_input_status','NOT_ATTEMPTED')
    lines.append('Gerçek dakika paketi: '+esc(str(observed)))
    if result.get('player_input_reason'):
        lines.append('Engel: '+esc(str(result['player_input_reason'])))
    if observed=='PROSPECTIVE_MINUTES_ARCHIVED':
        lines.append('Yeni maç önü dakika projeksiyonu arşivlendi; kesin ilk beş veya gerçekleşen dakika değildir.')
    elif observed=='EXISTING_MINUTES_REPLAY':
        lines.append('Geçerlilik kontrolünden geçen arşiv dakika paketi kullanıldı; yeni paket üretilmedi.')
    conditional=result.get('conditional_score')
    if isinstance(conditional,dict):
        if conditional.get('score_computed') is True and conditional.get('valid_until_utc',0)>int(time.time()):
            lines.append('<b>Koşullu oyuncu etkili skorlar · normal süre</b>')
            lines.append('Senaryolar eşit olasılıklı kabul edilmedi; katılım olasılığı bilinmiyor.')
            for case in conditional['cases'][:8]:
                label=', '.join(str(a['player_id'])+(' oynarsa' if a['plays'] else ' oynamazsa') for a in case['assumptions'])
                lines.append(esc(label or 'Bilinen kadro kısıtları')+': '+
                    f"{case['home']:.2f} – {case['away']:.2f} | Toplam {case['total']:.2f}")
            if len(conditional['cases'])>8:
                lines.append('Arşivde toplam '+str(len(conditional['cases']))+' koşullu senaryo mevcut.')
            lines.append('Ayrı fitted model senaryolarıdır; ilk tahmin değiştirilmedi.')
        else:
            lines.append('Koşullu skor: '+esc(str(conditional.get('reason') or 'KAYNAK SÜRESİ DOLDU')))
    selected=result.get('selected_rotation')
    if selected:
        lines.append('Gösterilen ayrı rotasyon modeli: '+esc(selected['pin'][:16])+
            ' · '+('kart oluşturulurken geçerli' if selected['valid_until']>result.get('render_asof_utc',0)
                       else 'kaynak süresi doldu; arşiv referansı'))
        lines.append('Bu skorun dakika girdisi: '+esc(selected['minute_source']))
    else:
        lines.append('Bu kadro kontrolünde oyuncu etkili skor yeniden hesaplanmadı; ayrı rotasyon arşivinin durumu bu rapordan çıkarılamaz.')
        lines.append('Bu kaynak denetiminde yeni skor: <b>BU ANALİZDE AKTİF DEĞİL</b>')
    lines.append('Bağımsız kalibrasyon: doğrulanmadı.')
    return '\n'.join(lines)


def schedule_auto(app,league,report,chat_id,*,clock=time.time):
    """Collect automatically after /analyze, attach data to its roster button.

    The 5-minute value is a duplicate-work cooldown, NOT an archive or model
    expiry. Future user commands can still display the stored forecast.
    """
    # An explicit P0 card already collected (or safely deferred) its source
    # evidence under the common 16-request budget. No second legacy pipeline.
    if report.get('p0_mobile_card'):
        return False
    config=app.bot_data.get('auto_nba_player_pipeline')
    if (league.upper()!='NBA' or not isinstance(config,dict) or
            chat_id!=config.get('chat_id') or report.get('status')!='ANALYSIS_OK'):
        return False
    snapshot=report.get('snapshot')
    now=int(clock())
    if admission(snapshot,now)!='FUTURE_FIXTURE_VERIFIED_CONTEXT':
        return False
    fid=snapshot['fixture_id']
    attempts=app.bot_data.setdefault('auto_nba_attempt_clocks',{})
    previous=attempts.get(fid)
    cooldown=config.get('cooldown_seconds',300)
    if previous is not None and 0<=now-previous<cooldown:
        return False
    attempts[fid]=now
    # Keep a bounded in-memory receipt of actual automation activity, rather
    # than mistakenly displaying the independent research worker status.
    state=app.bot_data
    state['auto_nba_last_attempt']=dict(
        format='AUTO_NBA_COLLECTION_RUNTIME_V1',fixture_id=fid,
        scheduled_at_utc=now,status='SCHEDULED',player_input_status='NOT_STARTED',
        forecast_changed=False,model_coefficients_applied=False,
        telegram_followup_delivery='NOT_ATTEMPTED')

    attempt_receipt=state['auto_nba_last_attempt']

    async def work():
        receipt=attempt_receipt
        receipt['status']='RUNNING'
        try:
            result=await collect_auto(snapshot,config['reviewer'],config['assets'],
                                     config['directory'])
            # Wake only the existing serial worker; never fit or fetch odds here.
            if result.get('minutes_new_record') and result.get('player_input_status')=='PROSPECTIVE_MINUTES_ARCHIVED':
                wake=getattr(state.get('rotation_cycle'),'request_fixture',None)
                if callable(wake):
                    try:wake(snapshot,source_changed=True)
                    except (ValueError,KeyError,TypeError,RuntimeError):pass
            selected=report.get('presented_model')
            if isinstance(selected,dict) and selected.get('role')=='ROTATION_ASSESSMENT':
                pin=selected.get('projection_sha256');until=selected.get('valid_until_utc')
                inputs=selected.get('score_inputs') or {}
                if isinstance(pin,str) and len(pin)==64 and type(until) is int:
                    result['selected_rotation']=dict(pin=pin,valid_until=until,minute_source=str(inputs.get('player_minutes','UNKNOWN')))
                    result['render_asof_utc']=int(clock())
            receipt.update(status='DATA_COLLECTION_FINISHED',
                completed_at_utc=int(clock()),
                roster_status=result.get('roster_status') or result['status'],
                player_input_status=result.get('player_input_status'),
                player_input_reason=result.get('player_input_reason'),
                forecast_changed=False,model_coefficients_applied=False)
            # The user wants one analysis card: feed the existing roster
            # button instead of sending a second standalone Telegram report.
            markup=report.get('reply_markup')
            token=None
            if markup:
                try:
                    token=markup.inline_keyboard[0][0].callback_data.split(':')[1]
                except (AttributeError,IndexError,TypeError,ValueError):
                    token=None
            entry=state.get('premium_reports',{}).get(token) if token else None
            if entry is not None and entry.get('chat_id')==chat_id:
                from hybrid_engine.telegram_premium_ui import cache_report
                current=render_auto(result)
                if result.get('roster_report'):
                    current+='\n\n'+result['roster_report']
                new_entry=dict(entry,sections=dict(entry['sections']),
                    section_pages=dict(entry['section_pages']))
                new_entry['sections']['roster']=current
                new_entry['section_pages']['roster']=split_blocks(current.splitlines(),limit=3200)
                now=int(clock())
                observed=result.get('roster_observed_at_utc');valid=result.get('roster_valid_until_utc')
                new_entry['roster_review_at_utc']=observed if type(observed) is int else now
                new_entry['roster_valid_until_utc']=min(valid,snapshot['fixture_start_utc']) if type(valid) is int else now
                new_entry['roster_auto_ready']=True
                cache_report(state['premium_reports'],token,new_entry)
                receipt['status']='ROSTER_BUTTON_UPDATED'
            else:
                receipt['status']='ROSTER_EVIDENCE_COLLECTED_NO_BUTTON'
            receipt['telegram_followup_delivery']='NOT_SENT_IN_PLACE_BUTTON_ONLY'
        except Exception as exc:
            # Never leak source exceptions, tokens or private paths to Telegram.
            import logging
            receipt.update(status='FAILED',error_class=type(exc).__name__,
                completed_at_utc=int(clock()),
                telegram_followup_delivery='NOT_VERIFIED')
            logging.getLogger(__name__).warning('Autonomous NBA evidence unavailable: %s',
                                                type(exc).__name__)
            # No unsolicited second message. The roster button retries its
            # source check when opened; failure remains in the runtime receipt.
    app.create_task(work())
    return True


async def send_auto(bot,chat_id,result,*,limit=3000):
    """Automatic continuation without another command; no fabricated delivery receipt."""
    summary=render_auto(result)
    await bot.send_message(chat_id=chat_id,text=summary,parse_mode='HTML',
                           disable_web_page_preview=True)
    roster=result.get('roster_report')
    if roster:
        for block in split_blocks(roster.splitlines(),limit=limit):
            await bot.send_message(chat_id=chat_id,text=block,parse_mode='HTML',
                                   disable_web_page_preview=True)
