"""Opt-in isolated Telegram test bot. No production token or user account is used."""
import argparse
import asyncio
from contextvars import ContextVar
import json
import logging
import os
import sqlite3
from pathlib import Path
import time

from telegram import Update
from telegram.ext import Application,ApplicationHandlerStop,TypeHandler
from telegram.request import HTTPXRequest

from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.frozen_archive import FrozenArchive,FrozenHybridService
from hybrid_engine.prospective_results import ProspectiveResults,ResearchReports,OFFICIAL
from hybrid_engine.source_policy import ControlledTransport
from season_archive_collect import fetch_document
from telegram_delivery import DeliveryJournal
from verified_analysis import VerifiedAnalyzeService

_update=ContextVar('isolated_test_update_id',default=None)
REQUIRED=('ZEYNAL_TEST_BOT_TOKEN','ZEYNAL_TEST_BOT_ID','ZEYNAL_TEST_BOT_USERNAME','ZEYNAL_TEST_CHAT_ID')
SAFE_FAILURE_CODES=frozenset(('TEST_BOT_SERVER_IDENTITY_MISMATCH','TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED',
    'DEDICATED_TEST_BOT_IDENTITY_REQUIRED','EXPLICIT_TEST_IDENTITY_REQUIRED','ISOLATED_DIRECTORIES_REQUIRED',
    'REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION','BOUNDED_RESULT_POLL_INTERVAL_REQUIRED',
    'NBA_REPLAY_PACKET_REQUIRED_OR_TOO_LARGE','NBA_REPLAY_PACKET_SHA256','NBA_REPLAY_CAPTURE_PIN_OR_COUNT',
    'STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL','EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED',
    'ISOLATED_LOCAL_RESEARCH_PATH_REQUIRED','PREPARED_ARTIFACT_TRUSTED_PIN','NBA_REPLAY_NATIVE_FIXTURE_IDENTITY'))


def failure_report(exc):
    # Only fixed internal codes may leave the process. API exception strings can
    # contain credential-bearing URLs; never echo them as diagnostic detail.
    text=str(exc)
    return dict(status='FAILED',error_type=type(exc).__name__,
        reason=text if text in SAFE_FAILURE_CODES else 'ISOLATED_TEST_BOT_FAILED',actual_telegram_delivery_verified=False)


async def _refresh_open_nba_market(entry, service, bridge, deadline):
    from hybrid_engine.current_assessment_ui import bound_current_market_cards, current_price_pages
    from hybrid_engine.current_market_lookup import IndexedMarketReader
    from hybrid_engine.isolated_execution import optional_source_thread
    from hybrid_engine.market_direction_ui import order
    from hybrid_engine.market_turkish import message
    from hybrid_engine.player_inputs import load_snapshot
    from hybrid_engine.provider_bridge import nba_provider_review

    row,reference=entry['nba_market_binding']
    snapshot=await optional_source_thread(load_snapshot,service.ledger.path,row['fixture_id'],verified_row=row)
    selected=await optional_source_thread(IndexedMarketReader(bridge.assessments,reference).latest,snapshot)
    if int(time.time())>=deadline:
        return None,'Bu kartın güncel piyasa kontrol süresi doldu.'
    review=await nba_provider_review(snapshot,service,bridge,assessment_reference=reference)
    now=int(time.time())
    if now>=deadline:
        return None,'Bu kartın güncel piyasa kontrol süresi doldu.'
    matching=bound_current_market_cards(snapshot,selected,dict(
        research_market_snapshot=review['market_candidate_snapshot'],research_market_cards=review['cards']),now=now)
    if not matching:
        status=review['market_review_status']
        source=(review['market_source_status'] if status=='NO_NATIVE_OBSERVATIONS' else status)
        return None,'Bu kart için doğrulanmış yeni fiyat yok. '+message(source)+'.'
    return current_price_pages(order(matching),deadline),None


def configuration(env):
    missing=[n for n in REQUIRED if not env.get(n)]
    if missing:return dict(status='NOT_CONFIGURED',missing=missing,actual_telegram_delivery_verified=False)
    token=env['ZEYNAL_TEST_BOT_TOKEN'];bid=int(env['ZEYNAL_TEST_BOT_ID']);chat=int(env['ZEYNAL_TEST_CHAT_ID'])
    username=env['ZEYNAL_TEST_BOT_USERNAME'].lstrip('@')
    if token.split(':',1)[0]!=str(bid) or not any(s in username.lower() for s in ('test','sandbox','research')):
        raise ValueError('DEDICATED_TEST_BOT_IDENTITY_REQUIRED')
    if bid<=0 or chat==0:raise ValueError('EXPLICIT_TEST_IDENTITY_REQUIRED')
    return dict(status='CONFIGURED_NOT_TESTED',bot_id=bid,username=username,chat_id=chat,actual_telegram_delivery_verified=False)


class AuditedRequest(HTTPXRequest):
    def __init__(self,journal,*,expected_identity=None,**kwargs):
        super().__init__(**kwargs);self.journal=journal;self.expected_identity=expected_identity;self.identity_verified=False
        from concurrent.futures import ThreadPoolExecutor
        self._journal_executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='telegram-journal')
        self.journal_status='NOT_ATTEMPTED'
        # HTTPX INFO request lines contain the Bot API token in the URL path.
        logging.getLogger('httpx').setLevel(logging.ERROR)
        logging.getLogger('httpcore').setLevel(logging.ERROR)
    async def append_journal(self,journal,key,event):
        # Research deliberately has one worker. Accepted HTTP responses and
        # authorized human commands must not queue behind a model fit there.
        from functools import partial
        try:
            await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
                self._journal_executor,partial(journal.append,key,event)),timeout=2)
        except Exception as exc:
            self.journal_status='UNAVAILABLE'
            logging.getLogger(__name__).warning('Telegram delivery journal unavailable: %s',type(exc).__name__)
            return False
        self.journal_status='WRITTEN'
        return True

    async def shutdown(self):
        try:await super().shutdown()
        finally:self._journal_executor.shutdown(wait=False,cancel_futures=True)

    async def do_request(self,url,method,**kwargs):
        name=url.rsplit('/',1)[-1]
        try:status,body=await super().do_request(url,method,**kwargs)
        except Exception as exc:
            if name=='sendMessage':
                await self.append_journal(self.journal,digest(dict(update=_update.get(),kind='SEND_UNCONFIRMED')),
                    dict(kind='SEND_UNCONFIRMED',update_id=_update.get(),error_type=type(exc).__name__,observed_at_utc=int(time.time())))
            raise
        if name=='sendMessage' and status!=200:
            await self.append_journal(self.journal,digest(dict(update=_update.get(),kind='SEND_UNCONFIRMED',status=status)),
                dict(kind='SEND_UNCONFIRMED',update_id=_update.get(),http_status=status,
                     error_type='TELEGRAM_HTTP_RESPONSE',observed_at_utc=int(time.time())))
            return status,body
        from hybrid_engine.telegram_evidence import official_endpoint,plaintext
        identity=self.expected_identity or {}
        official=official_endpoint(url,identity.get('bot_id'),name)
        if name=='getMe' and official:
            data=json.loads(body);r=data.get('result',{})
            self.identity_verified=bool(status==200 and data.get('ok') is True and r.get('id')==identity.get('bot_id') and
                r.get('username')==identity.get('username') and r.get('is_bot') is True)
        if name=='sendMessage':
            data=json.loads(body)
            if status==200 and data.get('ok'):
                r=data['result'];event=dict(kind='DELIVERY_ACCEPTED',update_id=_update.get(),telegram_sent_at_utc=r['date'],
                    telegram_reply_at_utc=r['date'],
                    telegram_message_id=r['message_id'],chat_id=r['chat']['id'],ack_at_utc=int(time.time()),
                    message_sha256=digest(r.get('text','')))
                request_data=kwargs.get('request_data');parameters=getattr(request_data,'parameters',{}) or {}
                event.update(transport='OFFICIAL_TELEGRAM_BOT_API' if official else 'MOCK_OR_UNATTESTED_ENDPOINT',
                    bot_id=identity.get('bot_id') if self.identity_verified and official else None,
                    dedicated_bot_identity_verified=self.identity_verified and official,
                    expected_chat_matches=r['chat']['id']==identity.get('chat_id'),
                    response_content_matches_request=(type(parameters.get('text')) is str and
                        plaintext(parameters['text'],parameters.get('parse_mode'))==r.get('text')),
                    response_sha256=digest(data),request_text_sha256=digest(parameters.get('text','')))
                await self.append_journal(self.journal,digest(dict(chat=event['chat_id'],message=event['telegram_message_id'])),event)
        return status,body


class NBAReplayReadOnlyReports:
    """Read-only research view of verified, frozen NBA replay snapshots.

    Does not fetch results, modify archives, or claim retrospective accuracy.
    """
    def __init__(self,replay,fallback):
        self.replay=replay
        self.fallback=fallback

    def read(self,league=None,fixture_id=None):
        if league is not None and league.upper()!='NBA':
            return dict(source='fallback',report=self.fallback.read(league,fixture_id))
        cases=self.replay.cases()
        rows=[]
        for case in cases:
            snap=case['snapshot']
            ids={str(snap['fixture_id']),*(str(x) for x in snap['provider_fixture_ids'])}
            if fixture_id is not None and str(fixture_id) not in ids:
                continue
            prediction=snap['prediction']
            rows.append(dict(fixture_id=str(snap['fixture_id']),
                provider_ids=sorted(ids-{str(snap['fixture_id'])}),
                home=case['home'],away=case['away'],
                home_score=prediction['home'],away_score=prediction['away'],
                snapshot_sha256=case['snapshot_sha256']))
        if fixture_id is not None and len(rows)>1:
            raise ValueError('REPORT_AMBIGUOUS_FIXTURE')
        return dict(source='nba_replay',rows=rows,total_archived=len(cases),
            verified_finals=0,finals_status='NOT_INGESTED')

    def render_accuracy(self,r):
        if r['source']=='fallback':
            return self.fallback.render_accuracy(r['report'])
        header=('ZEYNAL | NBA ARŞİV REPLAY DENETİMİ | ÜRETİM DEĞİL\n'
            f"Arşiv tahmini: {r['total_archived']} | Doğrulanmış final: 0\n"
            'Final sonuçları bu izole replay modunda toplanmıyor. '
            'Bekleyen/sonuçlanan canlı tahmin sayısı ve başarı oranı hesaplanmadı.\n'
            'Arşiv replay kayıtları ileriye dönük doğrulanmış performans değildir.\n'
            'Karşılaştırma için doğrulanmış maç kimlikleri:\n')
        commands='\n'.join(
            f"{row['home']} – {row['away']}: /compare NBA {row['fixture_id']}"
            for row in r['rows'])
        return header+commands

    def render_compare(self,r):
        if r['source']=='fallback':
            return self.fallback.render_compare(r['report'])
        if not r['rows']:
            return 'Bu kimlik için doğrulanmış NBA replay tahmini bulunamadı.'
        row=r['rows'][0]
        return ('ZEYNAL | NBA ARŞİV REPLAY KARŞILAŞTIRMASI | ÜRETİM DEĞİL\n'
            f"{row['home']} – {row['away']}\n"
            f"Maç kimliği: {row['fixture_id']}\n"
            f"Orijinal skor: {row['home_score']:.2f} – {row['away_score']:.2f}\n"
            'Gerçek final: doğrulanmadı / bu replay moduna aktarılmadı.\n'
            'MAE, RMSE ve başarı yüzdesi hesaplanmadı. '
            'Orijinal arşiv kaydı değiştirilmedi.')


def install_isolated_services(app,archive,data_directory,*,chat_id,transport=None,nba_service=None,decision_layer=False,audit_report=None,nba_replay=None,replay_only=False,forward_el=None,provider_bridge=None,roster_review=None,europe_directory=None):
    if replay_only and (nba_service is not None or forward_el is not None or europe_directory is not None):raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_NBA_SERVICE')
    if nba_replay is None and nba_service is None:
        from hybrid_engine.nba_replay import NBAReplayArchive
        nba_replay=NBAReplayArchive()
    root=local_path(data_directory)
    from hybrid_engine.p0_segment_startup import open_startup_view, BudgetedRosterOnly
    p0_view=open_startup_view(os.environ,root,nba_enabled=nba_service is not None,replay_only=replay_only)
    if p0_view is not None and roster_review is not None:raise ValueError('P0_SEGMENT_EXTERNAL_ROSTER_REVIEW_REFUSED')
    root.mkdir(parents=True,exist_ok=True)
    # An isolated, render-only cache survives process restarts. Restored pages
    # are marked archival; no model, quote, or roster fetch is replayed.
    if 'premium_reports' not in app.bot_data:
        from hybrid_engine.premium_report_cache import DiskBackedReports
        app.bot_data['premium_reports']=DiskBackedReports(root/'telegram-premium-pages',chat_id)
    # Shared typed evidence gate for NBA and Europe; an empty dict is not a data provider.
    app.bot_data.setdefault('verified_roster_packets',{})
    from hybrid_engine.market_observations import ObservationStore
    market_store=ObservationStore(root/'market-observations')
    app.bot_data['market_observation_store']=market_store
    if nba_service is not None:
        from hybrid_engine.current_roster import CurrentRosterReview
        # Share only the explicit, validated official link archive. Each review
        # retains its own native source receipt, original binding and clocks.
        shared_p0_root=str(p0_view.root) if p0_view is not None else (os.getenv('ZEYNAL_NBA_P0_ARCHIVE_ROOT') if not replay_only else None)
        shared_reports=local_path(shared_p0_root)/'roster' if shared_p0_root else root/'official-reports'
        p0_shared_cache=None
        if shared_p0_root:
            from hybrid_engine.p0_automatic_sources import SharedRosterCache,SharedRosterReview
            p0_shared_cache=SharedRosterCache(shared_reports)
            app.bot_data['current_roster_review']=(BudgetedRosterOnly() if p0_view is not None else roster_review or SharedRosterReview(p0_shared_cache))
        else:
            app.bot_data['current_roster_review']=roster_review or CurrentRosterReview(
                root/'current-roster',report_archive=shared_reports,
                bounded_public_pdf_fallback=True)
        # /analyze launches the bounded optional data continuation by itself.
        # Production-only services have no such opt-in. This never edits a
        # stored forecast or introduces uncalibrated player score corrections.
        if p0_view is None:
            app.bot_data['auto_nba_player_pipeline']=dict(
                reviewer=app.bot_data['current_roster_review'],
                assets=getattr(nba_service,'assets',None),directory=root/'player-shadow',
                chat_id=chat_id,cooldown_seconds=300)
    from hybrid_engine.isolated_execution import optional_source_thread
    from hybrid_engine.runtime_reports import RuntimeLedgerReports, failure
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');results=ProspectiveResults(archive,root/'official-results')
    frozen=FrozenHybridService(archive)
    if nba_service is not None:
        from ledger_reports import render_accuracy,render_compare
        class Dispatch:
            ledger=nba_service.ledger
            async def analyze(self,league,*args):
                response=await (nba_service if league.upper()=='NBA' else frozen).analyze(league,*args)
                if league.upper()=='NBA' and response.get('status')=='ABSTAIN':
                    from hybrid_engine.fixture_rejection_diagnostic import enrich_fixture_rejection, render_fixture_rejection
                    preflight=await enrich_fixture_rejection(response.get('preflight') or {},args[0],transport or ControlledTransport(fetch_document))
                    diagnostic=render_fixture_rejection(preflight)
                    if diagnostic:
                        response=dict(response)
                        response['html']=(response.get('html') or '')+diagnostic
                    return response
                if league.upper()!='NBA' or response.get('status')!='ANALYSIS_OK':
                    return response
                from hybrid_engine.prediction_audit import audit_snapshot,render_source_annotation
                try:
                    quality=await asyncio.to_thread(audit_snapshot,response['snapshot'],nba_service.assets)
                except (ValueError,KeyError,TypeError,OSError):
                    return dict(status='ABSTAIN',html='Kayıtlı tahminin kaynak/zaman/model bütünlüğü doğrulanamadı; tahmin değiştirilmedi ve analiz yayınlanmadı.')
                from hybrid_engine.quality_monitor import monitor
                from hybrid_engine.health_card import build as build_health, render as render_health
                def prior_quality():
                    snapshot=response['snapshot']
                    asof=snapshot['prediction_generated_at_utc']
                    report=RuntimeLedgerReports(nba_service.ledger.path).read('NBA',
                        fit=snapshot['model_digest'],archived_by=asof,settled_only=True,summarize=False)
                    if report['status']!='VERIFIED_LIVE_REPORT':
                        raise ValueError(report['status'])
                    return monitor(report['forecasts'],asof_utc=asof)
                try:
                    prior=await asyncio.wait_for(optional_source_thread(prior_quality),timeout=2)
                except Exception as exc:
                    logging.getLogger(__name__).warning('Prior quality read unavailable: %s',failure(exc))
                    prior=None
                health=build_health(response['snapshot'],quality,prior_quality=prior)
                if not health['publication_allowed']:
                    return dict(status='ABSTAIN',html=render_health(health)+'\nVar olan tahminler değiştirilmedi; sağlık denetimi bu analiz yayını durdurdu.')
                response=dict(response,quality_audit=quality,html_parts=[*response['html_parts'],render_source_annotation(quality)])
                from hybrid_engine.market_evidence_report import observed_market_evidence, render_quote_line
                from hybrid_engine.assessment_selection import select_assessment
                import html as _html
                from datetime import datetime, timezone
                snapshot=response['snapshot']
                # Resolve the existing rotation before expensive provider/model work.
                # The outer presenter receives this exact choice; an absent receipt
                # wakes the worker early while other inputs are collected.
                rotation_selection=None
                rotation_reader=app.bot_data.get('rotation_selection_reader')
                if callable(rotation_reader):
                    rotation_selection=await rotation_reader(snapshot)
                assessments=app.bot_data.get('current_assessments')
                # P0 staging gets a bounded 5-second archive-read allowance;
                # producer, asset validation, expiry and prematch gates unchanged.
                selection=await select_assessment(assessments,snapshot,**({'timeout':5.0} if shared_p0_root else {})) if assessments is not None and rotation_selection is None else None
                try:
                    evidence=observed_market_evidence(
                        nba_service.assets,
                        {str(i): ref for i,ref in enumerate(snapshot['source_assets'])},
                        snapshot['fixture_id'],
                        snapshot['prediction_generated_at_utc'],
                        snapshot['fixture_start_utc'])
                except (ValueError, KeyError, TypeError, OSError):
                    evidence=[]
                if evidence:
                    market_lines=['<b>GÖZLENEN PİYASA | ARAŞTIRMA</b>',
                        'Normal süre/uzatma kapsamı doğrulanmadı; karşılaştırılabilir edge veya güven endeksi yok.']
                    report_utc=int(datetime.now(timezone.utc).timestamp())
                    for quote in evidence:
                        market_lines.append(_html.escape(render_quote_line(
                            quote, snapshot['prediction_generated_at_utc'], report_utc)))
                else:
                    market_lines=['<b>PİYASA KAYNAĞI</b>',
                        'Tahmin anından önce doğrulanmış piyasa çizgisi yok; barem veya güven endeksi üretilmedi.']
                direction_cards=[]
                market_candidate_snapshot=None
                market_candidate_cards=[]
                native_price_pins=None
                provider_report_pin=None
                provider_source_html=None
                market_source_status='PROVIDER_NOT_CONFIGURED' if provider_bridge is None else 'PROVIDER_REVIEW_PENDING'
                if provider_bridge is not None:
                    started=time.monotonic()
                    try:
                        from hybrid_engine.provider_bridge import nba_provider_review
                        binding={} if selection is None else dict(assessment_reference=selection.reference)
                        if rotation_selection is not None:binding['source_only']=True
                        provider_panel=await nba_provider_review(snapshot,nba_service,provider_bridge,**binding)
                        market_lines.append(provider_panel['html'])
                        direction_cards.extend(provider_panel['cards'])
                        native_price_pins=provider_panel.get('native_price_pins')
                        provider_report_pin=provider_panel.get('provider_report_pin')
                        provider_source_html=provider_panel.get('provider_source_html')
                        market_candidate_snapshot=provider_panel.get('market_candidate_snapshot')
                        market_candidate_cards=provider_panel['cards'][:128] if market_candidate_snapshot else []
                        market_source_status=provider_panel.get('market_source_status','PROVIDER_STATUS_UNAVAILABLE')
                        review_state=provider_panel.get('market_review_status')
                        if review_state in ('NATIVE_PRICE_ADMISSION_FAILED','MODEL_DISTRIBUTION_UNAVAILABLE',
                                'CONTRACT_EVALUATION_FAILED','CURRENT_REVIEW_ARCHIVE_FAILED','CURRENT_REVIEW_RENDER_FAILED',
                                'MARKET_MODEL_REVIEW_TIMEOUT'):
                            market_source_status=review_state
                    except Exception as exc:
                        market_source_status=('PROVIDER_REVIEW_TIMEOUT' if isinstance(exc,(asyncio.TimeoutError,TimeoutError))
                            else 'PROVIDER_REVIEW_STORAGE_OR_IO' if isinstance(exc,OSError)
                            else 'PROVIDER_REVIEW_SQLITE_ERROR' if isinstance(exc,sqlite3.Error)
                            else 'PROVIDER_REVIEW_VALIDATION_FAILED' if isinstance(exc,(ValueError,KeyError,TypeError))
                            else 'PROVIDER_REVIEW_UNAVAILABLE')
                        logging.getLogger(__name__).warning('Provider review unavailable: %s after %.2fs',
                            market_source_status,time.monotonic()-started)
                        market_lines.append('Sağlayıcı denetimi tamamlanamadı. Kod: '+market_source_status+'.')
                market_note=None
                from hybrid_engine.market_panels import nba_panel
                try:
                    panel=await asyncio.wait_for(optional_source_thread(nba_panel,snapshot,nba_service,evidence,market_store),timeout=3)
                    market_lines.append(panel['html'])
                    direction_cards.extend(panel.get('cards',[]))
                    if panel['observations']:
                        market_note=f"Piyasa düğmesinde {panel['observations']} kaynak gözlemi / {panel['lines']} barem; ham model hesabı."
                except Exception as exc:
                    logging.getLogger(__name__).warning('Market source panel unavailable: %s',type(exc).__name__)
                    market_lines.append('Piyasa kaynak/dağılım denetimi tamamlanamadı; skor tahmini korunuyor. Kod: MARKET_PANEL_UNAVAILABLE')
                response=dict(response,native_price_pins=native_price_pins,provider_report_pin=provider_report_pin,assessment_selection=selection,
                              rotation_selection=rotation_selection,
                              provider_source_html=provider_source_html)
                from hybrid_engine.telegram_premium_ui import (
                    compact_summary,keyboard,detail_sections,direction_card_matches_snapshot)
                import secrets
                token=secrets.token_hex(6)
                from hybrid_engine.market_direction_ui import order,pages as direction_pages
                ranked=order(direction_cards)
                # Later research context may have a different model digest or
                # clock than the immutable first NBA forecast. It is not an
                # original-model direction and must never break /analyze.
                current_totals=[c for c in ranked if c['current'] and
                                c['period']=='FULL' and c['market']=='TOTAL']
                bound_totals=[c for c in current_totals if
                              direction_card_matches_snapshot(snapshot,c)]
                first_total=bound_totals[0] if bound_totals else None
                if len(bound_totals)!=len(current_totals):
                    market_lines.append('Piyasa araştırması farklı model kesiti/zamanıyla hesaplandı; '
                        'ilk skor tahminine güncel model yönü olarak bağlanmadı. '
                        'Piyasa kartları kendi kanıtlarıyla ayrı görüntülenebilir.')
                    logging.getLogger(__name__).info(
                        'NBA current market headline suppressed due to model/clock/mean mismatch: %s',
                        len(current_totals)-len(bound_totals))
                summary=compact_summary(snapshot,evidence,replayed=not response['new_record'],health=health,
                    market_note=market_note,direction_card=first_total)
                from hybrid_engine.telegram_roster_bridge import read_fixture_roster_evidence
                roster=read_fixture_roster_evidence(
                    app.bot_data.get('verified_roster_packets'),
                    fixture_id=snapshot['fixture_id'],
                    prediction_utc=snapshot['prediction_generated_at_utc'],
                    fixture_start_utc=snapshot['fixture_start_utc'],
                    home_team_id=str(snapshot['home'].get('team_id') or snapshot['home'].get('official_name')),
                    away_team_id=str(snapshot['away'].get('team_id') or snapshot['away'].get('official_name')))
                market_pages=direction_pages(direction_cards)
                first_market_pages=direction_pages([card for card in direction_cards
                                                    if card not in market_candidate_cards])
                market_html=market_pages[0] if market_pages else '<b>PİYASA</b>\nDoğrulanabilir barem yok; yön veya yüzde üretilmedi.\nSağlayıcı ayrıntıları: Model / Kaynak düğmesi.'
                if len(bound_totals)!=len(current_totals):
                    market_html=('⚠️ <b>AYRI ARAŞTIRMA MODELİ</b>\n'
                        'Bu piyasa kartının model kesiti/saati ilk tahminle eşleşmedi. '
                        'İlk skor tahminine uygulanmadı; kalibre edilmiş yön değildir.\n\n'
                        +market_html)
                sections=detail_sections(response['html_parts'],market_html,
                                         roster_evidence=roster)
                sections['audit']=render_health(health)+'\n\n'+sections['audit']+'\n\n'+'\n\n'.join(market_lines)
                from hybrid_engine.elite_render import split_blocks
                section_pages={k:split_blocks(v.splitlines(),limit=3200) for k,v in sections.items()}
                if market_pages:
                    section_pages['market']=([market_html,*market_pages[1:]]
                        if len(bound_totals)!=len(current_totals) else market_pages)
                cache=app.bot_data.setdefault('premium_reports',{})
                from hybrid_engine.telegram_premium_ui import cache_report
                expiry=[c['valid_until_utc'] for c in ranked if c['current']]
                entry=dict(summary=summary,sections=sections,section_pages=section_pages,chat_id=chat_id,
                    tipoff_utc=snapshot['fixture_start_utc'],quote_valid_until_utc=min(expiry) if expiry else None,
                    research_market_snapshot=market_candidate_snapshot,
                    research_market_cards=market_candidate_cards,
                    first_model_market_pages=first_market_pages or [
                        'İlk tahminle eşleşen kayıtlı piyasa kartı yok. Kaynak denetimi Model / Kaynak bölümündedir.'],
                    research_market_source_status=market_source_status)
                try:
                    from hybrid_engine.current_roster import context_for
                    entry['roster_context']=context_for(snapshot)
                    halves=snapshot.get('prediction',{}).get('halves')
                    if halves:
                        entry['iddaa_first_half_total']=sum(halves[0])
                    entry['original_roster_html']='🏥 <b>İLK TAHMİN ANINDAKİ KADRO KANITI</b>\n'+sections['roster']
                except (ValueError,KeyError,TypeError):
                    entry['roster_context']=None
                cache_report(cache,token,entry)
                response['html_parts']=[summary]
                response['reply_markup']=keyboard(token)
                return response
        class Reports:
            def __init__(self):self.live=RuntimeLedgerReports(nba_service.ledger.path);self.frozen=ResearchReports(results)
            def read(self,league=None,fixture_id=None):
                live=league is None or league.upper()=='NBA'
                return dict(live=live,report=(self.live if live else self.frozen).read('NBA' if live else league,fixture_id))
            def render_accuracy(self,r):
                if not r['live']:return self.frozen.render_accuracy(r['report'])
                original='İZOLE NBA HİBRİT ARAŞTIRMA — ÜRETİM DEĞİL\n'+render_accuracy(r['report'])
                # Include the already computed, separate, prospective model
                # comparison; never refit or call a provider in /accuracy.
                assessments=app.bot_data.get('current_assessments')
                if assessments is not None:
                    original+='\n\n'+assessments.render_performance()
                return original
            def render_compare(self,r):
                return ('İZOLE NBA HİBRİT ARAŞTIRMA — ÜRETİM DEĞİL\n'+render_compare(r['report'])) if r['live'] else self.frozen.render_compare(r['report'])
        app.bot_data['verified_analysis_service']=Dispatch();app.bot_data['ledger_reports']=Reports()
    else:
        app.bot_data['verified_analysis_service']=frozen
        app.bot_data['ledger_reports']=(NBAReplayReadOnlyReports(nba_replay,ResearchReports(results))
            if replay_only and nba_replay is not None else ResearchReports(results))
    if forward_el is not None:
        from hybrid_engine.live_euroleague import LiveEuroLeagueService
        from hybrid_engine.forward_reports import ForwardEuroLeagueReports
        live_el=LiveEuroLeagueService(archive,forward_el,transport or ControlledTransport(fetch_document),frozen)
        prior=app.bot_data['verified_analysis_service']
        class LeagueDispatch:
            ledger=getattr(prior,'ledger',None)
            async def analyze(self,league,*args):
                return await (live_el if league.upper()=='EUROLEAGUE' else prior).analyze(league,*args)
        app.bot_data['verified_analysis_service']=LeagueDispatch()
        app.bot_data['ledger_reports']=ForwardEuroLeagueReports(live_el,app.bot_data['ledger_reports'])
    # Listing the preserved five-game archive does not require enabling inference.
    from types import SimpleNamespace
    from hybrid_engine.europe_reports import EuropeanReports,EuropeanReportRouter
    empty=SimpleNamespace(independent_records=lambda:[])
    legacy_service=(SimpleNamespace(league='EUROLEAGUE',registry=forward_el,pair=live_el._pair) if forward_el is not None else
                    SimpleNamespace(league='EUROLEAGUE',registry=empty))
    europe_readers={'EUROLEAGUE':EuropeanReports(legacy_service,results),
                    'EUROCUP':EuropeanReports(SimpleNamespace(league='EUROCUP',registry=empty))}
    europe_services={}
    if europe_directory is not None:
        from hybrid_engine.europe_command_identity import EuropeanCommandService as EuropeanService
        directory=local_path(europe_directory)
        for code in ('EUROLEAGUE','EUROCUP'):
            service=EuropeanService(code,directory/code.lower(),directory/'models',transport or ControlledTransport(fetch_document),
                archive=archive if code=='EUROLEAGUE' else None,fallback=frozen,
                previous=live_el if code=='EUROLEAGUE' and forward_el is not None else None)
            europe_services[code]=service
            extras=(legacy_service,) if code=='EUROLEAGUE' and forward_el is not None else ()
            europe_readers[code]=EuropeanReports(service,results if code=='EUROLEAGUE' else None,extras)
        previous_service=app.bot_data['verified_analysis_service']
        class EuropeanDispatch:
            ledger=getattr(previous_service,'ledger',None)
            async def analyze(self,league,*args):
                code=league.upper()
                if code in europe_services:
                    return await asyncio.wait_for(europe_services[code].analyze(code,*args),timeout=45)
                return await previous_service.analyze(league,*args)
        app.bot_data['verified_analysis_service']=EuropeanDispatch()
        app.bot_data['ledger_reports']=EuropeanReportRouter(app.bot_data['ledger_reports'],europe_readers)
    app.bot_data['europe_services']=europe_services
    if europe_services and not replay_only:
        from hybrid_engine.europe_prematch import EuropeanPrematchScheduler
        app.bot_data['europe_prematch_scheduler']=EuropeanPrematchScheduler(europe_services,root/'europe-prematch')
    app.bot_data['europe_prediction_reports']=europe_readers
    if europe_services:
        from hybrid_engine.europe_data import EuropeanDataReview
        from hybrid_engine.provider_access import ProviderAccess
        from hybrid_engine.provider_bridge import ProviderBridge
        # Reuse the already configured, quota-limited isolated credentials.
        european_bridge=provider_bridge or ProviderBridge(ProviderAccess({}),root/'europe-provider-evidence')
        from hybrid_engine.europe_native_roster_source import fetch_native
        # Opt-in only: a commercial provider must NEVER be queried merely
        # because a key exists. No provider key enters bot_data or reports.
        # Security hold: do not instantiate RotoWire even if old private
        # environment variables remain set. The official roster source
        # and Telegram UI must continue to function without this provider.
        advisory_getter=None
        app.bot_data['europe_injury_advisory_setup_status']='SECURITY_HOLD_ROTOWIRE'
        app.bot_data['europe_injury_advisory_enabled']=False
        from hybrid_engine.europe_injury_public_sources import PublicEuroInjuryNewsHub
        # Anonymous public indexes only; opt-in and robots-gated, no secret.
        public_news=PublicEuroInjuryNewsHub(
            enabled=os.getenv('ZEYNAL_PUBLIC_EURO_NEWS_ENABLED','0')=='1')
        app.bot_data['europe_public_injury_news_hub']=public_news
        app.bot_data['europe_data_review']=EuropeanDataReview(europe_services,european_bridge,root/'europe-data',
            roster_store=app.bot_data['verified_roster_packets'],native_roster_getter=fetch_native,
            injury_advisory_getter=advisory_getter,public_news_hub=public_news)
    prior_market_service=app.bot_data['verified_analysis_service']
    class EuroLeagueMarketDisplay:
        ledger=getattr(prior_market_service,'ledger',None)
        async def analyze(self,league,*args):
            report=await prior_market_service.analyze(league,*args)
            if league.upper()!='EUROLEAGUE' or report.get('status') not in ('FROZEN_REPLAY_OK','FORWARD_EUROLEAGUE_OK'):
                return report
            try:
                from hybrid_engine.market_panels import euroleague_panel
                panel=await asyncio.wait_for(asyncio.to_thread(euroleague_panel,report,archive,market_store,forward_registry=forward_el),timeout=5)
                if panel:
                    from hybrid_engine.elite_render import split_blocks
                    return dict(report,html_parts=[*report['html_parts'],*split_blocks(panel.splitlines(),limit=3200)])
            except Exception as exc:
                logging.getLogger(__name__).warning('EuroLeague market panel unavailable: %s',type(exc).__name__)
            return report
    app.bot_data['verified_analysis_service']=EuroLeagueMarketDisplay()
    # Same authenticated/paginated callbacks as NBA; European engine files and
    # prepared-model pins remain unchanged. All work here is presentation-only.
    european_plain_service=app.bot_data['verified_analysis_service']
    class EuropeanPremiumDisplay:
        ledger=getattr(european_plain_service,'ledger',None)
        async def analyze(self,league,*args):
            report=await european_plain_service.analyze(league,*args)
            code=league.upper()
            from hybrid_engine.europe_premium_ui import present,SUPPORTED
            if code not in europe_services or report.get('status') not in SUPPORTED:
                return report
            try:
                cache=app.bot_data.setdefault('premium_reports',{})
                displayed=await asyncio.wait_for(asyncio.to_thread(present,report,code,cache,chat_id,
                    service=europe_services.get(code),
                    forward_service=live_el if forward_el is not None else None,
                    roster_store=app.bot_data.get('verified_roster_packets')),timeout=10)
                app.bot_data.setdefault('last_europe_presentation',{})[code]=dict(status='READY',version=displayed['presentation_version'])
                return displayed
            except Exception as exc:
                logging.getLogger(__name__).warning('European presentation unavailable: %s',type(exc).__name__)
                app.bot_data.setdefault('last_europe_presentation',{})[code]=dict(status='UNAVAILABLE',error_type=type(exc).__name__)
                return dict(report,html_parts=[*(report.get('html_parts') or [report['html']]),
                    'Detay düğmeleri hazırlanamadı; kayıtlı tahmin korunuyor. Kod: EUROPE_UI_UNAVAILABLE'])
    app.bot_data['verified_analysis_service']=EuropeanPremiumDisplay()
    app.bot_data['delivery_journal']=journal
    if decision_layer:
        from hybrid_engine.decision_integration import DecisionJournal,DecisionService,DecisionReports
        decisions=DecisionJournal(root/'decision-audit.sqlite')
        app.bot_data['verified_analysis_service']=DecisionService(app.bot_data['verified_analysis_service'],archive,decisions,nba_service=nba_service)
        app.bot_data['ledger_reports']=DecisionReports(app.bot_data['ledger_reports'],decisions,audit_report=audit_report)
        app.bot_data['decision_journal']=decisions
    if nba_replay is not None:
        base=app.bot_data['verified_analysis_service']
        class ReplayDispatch:
            ledger=getattr(base,'ledger',None)
            async def analyze(self,league,day,home,away):
                if league.upper()=='NBA':
                    if replay_only or nba_service is None:
                        return await nba_replay.analyze(league,day,home,away)
                    if nba_replay.has_pair(home,away):
                        replay=await nba_replay.analyze(league,day,home,away)
                        # The same teams may meet again on another date. A static
                        # replay's date mismatch must not hide a live original.
                        if replay.get('status')=='NBA_ARCHIVE_REPLAY_OK':return replay
                return await base.analyze(league,day,home,away)
        app.bot_data['verified_analysis_service']=ReplayDispatch()
    fetch=transport or ControlledTransport(fetch_document)
    app.bot_data['nba_fixture_loader']=nba_replay.list_nba_games if replay_only else VerifiedAnalyzeService(None,fetcher=fetch).list_nba_games
    if nba_service is not None and not replay_only:
        from hybrid_engine.nba_overnight import NBAOvernightScheduler,LiveNBAHybridService
        if isinstance(nba_service,LiveNBAHybridService):
            app.bot_data['nba_overnight_scheduler']=NBAOvernightScheduler(nba_service,app.bot_data['nba_fixture_loader'],
                root/'nba-overnight',root/'challenger-research'/'protocol',
                protocol_rollover_root=root if shared_p0_root else None,
                reader_rollover_root=root if os.getenv('ZEYNAL_TEST_CHALLENGER_READER_ROLLOVER')=='1' else None)
    if not replay_only and (europe_services or app.bot_data.get('nba_overnight_scheduler')):
        from hybrid_engine.adaptive_worker import AdaptiveWorker
        from hybrid_engine.research_protocol_namespace import namespace
        from hybrid_engine.adaptive_research import POLICY as V2_POLICY, source_pins as v2_pins
        adaptive_protocol=namespace(root,'adaptive-v2',policy=V2_POLICY,source_pins=v2_pins())
        app.bot_data['adaptive_v2_worker']=AdaptiveWorker(root/'adaptive-v2',
            nba=nba_service if app.bot_data.get('nba_overnight_scheduler') else None,europe=europe_services,
            fetcher=transport or fetch_document,research_directory=adaptive_protocol)
        if europe_services:
            app.bot_data['europe_data_review'].rotation_box_directory=app.bot_data['adaptive_v2_worker'].store.boxes
        if app.bot_data['adaptive_v2_worker'].nba is not None:
            from hybrid_engine.native_fixture_recheck import NativeFixtureRecheck
            recheck=NativeFixtureRecheck(app.bot_data['adaptive_v2_worker'].transport)
            app.bot_data['adaptive_v2_worker'].verify=recheck.verify
            app.bot_data['native_fixture_recheck']=recheck
            from hybrid_engine.issue90_research import Research, POLICY as V3_POLICY, pins as v3_pins
            from hybrid_engine.research_diagnostics import ObservedResearch
            v3_protocol=namespace(root,'nba-v3',policy=V3_POLICY,source_pins=v3_pins())
            app.bot_data['issue90_research']=ObservedResearch(Research(v3_protocol,app.bot_data['adaptive_v2_worker']))
        from hybrid_engine.current_assessment import CurrentAssessments, POLICY as ASSESS_POLICY
        from hybrid_engine.issue90_research import pins as assessment_pins
        from hybrid_engine.research_diagnostics import ResearchCycle
        # The current-assessment implementation is itself part of the
        # experiment identity; V3's inherited pins do not cover this module.
        import hashlib as _protocol_hashlib
        assessment_source_pins=dict(assessment_pins())
        for module_name in ('current_assessment','nba_score_fallback','europe_current_team','overtime_market_input','overtime_research'):
            assessment_source_pins[module_name+'_module_sha256']=_protocol_hashlib.sha256(
                (Path(__file__).parent/(module_name+'.py')).read_bytes()).hexdigest()
        assessment_protocol=namespace(root,'current-assessment',policy=ASSESS_POLICY,
                                      source_pins=assessment_source_pins)
        assessments=CurrentAssessments(assessment_protocol,app.bot_data['adaptive_v2_worker'],app.bot_data.get('issue90_research'),
            overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1')
        app.bot_data['research_protocol_directories']=dict(
            adaptive_v2=str(adaptive_protocol),nba_v3=str(v3_protocol) if app.bot_data['adaptive_v2_worker'].nba is not None else None,
            current_assessment=str(assessment_protocol))
        app.bot_data['current_assessments']=assessments
        history=None
        if app.bot_data['adaptive_v2_worker'].nba is not None:
            from hybrid_engine.player_history_review import HistoricalPlayerReview
            history=HistoricalPlayerReview(root)
            app.bot_data['historical_player_review']=history
        app.bot_data['research_cycle']=ResearchCycle(app.bot_data['adaptive_v2_worker'],app.bot_data.get('issue90_research'),assessments,history)
        # A presentation-only reader shares the already registered protocol.
        # Do not edit/hash-bump the scientific current_assessment module for
        # an indexed price read; that would create an empty new namespace.
        from hybrid_engine.current_market_lookup import IndexedMarketReader
        market_reader=IndexedMarketReader(assessments)
        for bridge in (provider_bridge,getattr(app.bot_data.get('europe_data_review'),'bridge',None)):
            if bridge is not None:bridge.assessments=market_reader
        from hybrid_engine.current_assessment_ui import install_dual_clock_display
        install_dual_clock_display(app.bot_data,assessments,provider_bridge=provider_bridge)
        if nba_service is not None and not replay_only and os.getenv('ZEYNAL_TEST_ROTATION_PREMIUM','0')=='1':
            from hybrid_engine.rotation_premium import install as install_rotation_premium
            install_rotation_premium(app.bot_data,root/'player-shadow',nba_service.ledger.path,
                                     bridge=provider_bridge,spawn=app.create_task)
    # Explicit isolated opt-in, installed outside V1/V3/premium wrappers.
    # Preserve the existing first forecast service and ledger unchanged.
    p0_root=str(p0_view.root) if p0_view is not None else os.getenv('ZEYNAL_NBA_P0_ARCHIVE_ROOT')
    if nba_service is not None and not replay_only and p0_root:
        from hybrid_engine.current_assessment import nba_p0_archive_assessment
        from hybrid_engine.production_mobile_ui import nba_p0_mobile_report
        from hybrid_engine.accuracy_delivery import release_sha
        p0_root=local_path(p0_root);p0_output=root/'nba-p0-current-assessments'
        from hybrid_engine.p0_automatic_sources import P0AutomaticSources
        p0_sources=P0AutomaticSources(p0_root,p0_shared_cache,archive_view=p0_view)
        if p0_view is not None:
            app.bot_data['p0_segment_startup']=dict(status='P0_SEGMENT_OPT_IN_ACTIVE',baseline_sha256=p0_view.baseline_sha256,real_runtime_acceptance=False,request_limit=16)
        p0_base=app.bot_data['verified_analysis_service']
        from hybrid_engine.p0_source_guard import AsyncSingleFlight
        p0_flight=AsyncSingleFlight()
        class P0CurrentDisplay:
            ledger=getattr(p0_base,'ledger',None)
            base=p0_base
            async def analyze(self,league,*args):
                if league.upper()!='NBA':return await p0_base.analyze(league,*args)
                from hybrid_engine.current_roster import team_key
                key=(league.upper(),str(args[0]),*(team_key(str(v)) for v in args[1:])) if len(args)==3 else (league.upper(),*map(str,args))
                response,candidate,blocked=await p0_flight.run(key,lambda:self._analyze(league,*args))
                response=dict(response)
                if response.get('status')!='ANALYSIS_OK' or not response.get('snapshot'):return response
                try:
                    result=nba_p0_mobile_report(response,app.bot_data,chat_id,candidate=candidate,blocked=blocked)
                    if candidate is not None:
                        result['nba_p0_assessment_path']=str(p0_output/('nba-p0-assessment-'+candidate['sha256']+'.json'))
                    return result
                except (ValueError,KeyError,TypeError,OSError,RuntimeError,sqlite3.Error) as exc:
                    return nba_p0_mobile_report(response,app.bot_data,chat_id,blocked=str(exc))
            async def _analyze(self,league,*args):
                response=await p0_base.analyze(league,*args)
                original=response.get('snapshot')
                if league.upper()!='NBA' or response.get('status')!='ANALYSIS_OK' or not original:
                    return response,None,None
                def assess():
                    from hybrid_engine.data import Abstain
                    stored=nba_service.ledger.get('NBA',original['fixture_id'],original['model_digest'])
                    if stored is None or digest(stored)!=digest(original):
                        raise Abstain('P0_ORIGINAL_LEDGER_BINDING')
                    def prepare(force=False):
                        observed=p0_sources.prepare(stored,force=force)
                        response['p0_auto_source']={k:observed.get(k) for k in
                            ('status','actual_cycle_requests','request_limit','next_attempt_utc','review_sha256','reason','fallback_review_sha256','fallback_display_only','source_failure','source_status_counts','display_review_sha256','display_directory_sha256')}
                        pin=observed.get('review_sha256')
                        if not pin:
                            retry=observed.get('next_attempt_utc')
                            label=observed['status']
                            if observed.get('reason') and observed['reason']!=label:label+=': '+observed['reason']
                            failure=observed.get('source_failure') or {}
                            if failure:
                                from urllib.parse import urlsplit
                                host=urlsplit(failure.get('url') or '').hostname or 'kaynak belirsiz'
                                code='HTTP '+str(failure['http_status']) if type(failure.get('http_status')) is int else str(failure.get('status') or 'hata kodu belirsiz')
                                label+=' · '+host+' · '+code
                            if type(retry) is int and retry>int(time.time()):
                                from hybrid_engine.current_roster import tsi
                                label+=' · Sonraki kaynak döngüsü: '+tsi(retry)
                            raise Abstain(label)
                        if not 900<stored['fixture_start_utc']-int(time.time())<=5400:
                            raise Abstain('P0_LIVE_90_TO_15_MINUTE_WINDOW_REQUIRED')
                        return pin
                    pin=prepare()
                    # Re-admit the actual native price receipts; never reuse
                    # V3 probabilities or reconstruct quotes from display text.
                    quotes=[];price_status='NO_NATIVE_PRICE_RECEIPTS'
                    pins=response.get('native_price_pins')
                    if provider_bridge is not None and pins and len(pins)==2 and all(pins):
                        try:
                            from hybrid_engine.provider_bridge import odds_observations
                            from hybrid_engine.current_market_review import admit_odds_batch
                            discovery=provider_bridge.read_receipt(pins[0])
                            detail=provider_bridge.read_receipt(pins[1])
                            observations,_=odds_observations(detail,stored,discovery=discovery)
                            batches=admit_odds_batch(observations,stored,discovery,detail)
                            for batch in batches:
                                for quote in batch:
                                    native=quote.payload
                                    if digest(native)!=quote.sha256:raise ValueError('P0_NATIVE_PRICE_PIN')
                                    payload=dict(native,fixture_start_utc=native['tipoff_utc'],
                                        source_provider='THE_ODDS_API',publisher_price_time_verified=True,
                                        handicap_orientation_verified=True,settlement_scope='UNKNOWN',
                                        native_quote_evidence_sha256=quote.sha256)
                                    quotes.append(dict(payload=payload,sha256=digest(payload)))
                            price_status='NATIVE_RECEIPTS_READMITTED' if quotes else 'NO_ADMITTED_NATIVE_LINES'
                        except (ValueError,KeyError,TypeError,OSError,RuntimeError,AttributeError):
                            quotes=[];price_status='P0_NATIVE_PRICE_READMISSION_FAILED'
                    def calculate(review_pin):
                        def run():
                            return nba_p0_archive_assessment(p0_root,review_pin,original=stored,
                                live=True,release_sha=release_sha(),output=p0_output,
                                quotes=quotes,price_status=price_status)
                        if p0_view is None:return run()
                        with p0_view.cycle():return run()
                    try:
                        candidate=calculate(pin)
                    except Abstain as exc:
                        # Only retry a cache-reuse failure once through the existing
                        # cycle lock; never waive a gate or silently extend clocks.
                        retryable=('P0_LIVE_FIXTURE_WITNESS_STALE','P0_REVIEW_EXPIRED_OR_CLOCK_INVALID',
                            'P0_CURRENT_CANDIDATE_EXPIRED_BEFORE_PUBLICATION','CONDITIONAL_ROTATION_HISTORY_INCOMPLETE',
                            'INSUFFICIENT_MATCHED_TEAM_PLAYER_HISTORY','P0_TARGET_NOT_ARCHIVED',
                            'P0_PAIRED_SCENARIO_UNAVAILABLE:')
                        if (response['p0_auto_source']['status']!='P0_AUTO_FRESH_REVIEW_REUSED'
                                or not str(exc).startswith(retryable)):
                            raise
                        candidate=calculate(prepare(force=True))
                    after=nba_service.ledger.get('NBA',original['fixture_id'],original['model_digest'])
                    if after is None or digest(after)!=digest(original):
                        raise Abstain('P0_ORIGINAL_LEDGER_BINDING')
                    return candidate
                try:
                    candidate=await asyncio.to_thread(assess)
                    return response,candidate,None
                except (ValueError,KeyError,TypeError,OSError,RuntimeError,sqlite3.Error) as exc:
                    from hybrid_engine.fail_closed_reason import exception_codes
                    response['p0_diagnostic_exception_codes']=list(exception_codes(exc))
                    return response,None,str(exc)
        app.bot_data['verified_analysis_service']=P0CurrentDisplay()
        app.bot_data['nba_p0_archive_root']=str(p0_root)
        from hybrid_engine.p0_background import P0Background
        def background_calculate(original,pin):
            def run():
                return nba_p0_archive_assessment(p0_root,pin,original=original,
                    live=True,release_sha=release_sha(),output=p0_output,quotes=(),
                    price_status='P0_BACKGROUND_NO_PRICE_REQUEST')
            if p0_view is None:return run()
            with p0_view.cycle():return run()
        app.bot_data['nba_p0_background']=P0Background(nba_service.ledger,p0_sources,background_calculate,release_sha)

    async def journal_write(key,event):
        request=app.bot.request
        if isinstance(request,AuditedRequest):return await request.append_journal(journal,key,event)
        await asyncio.to_thread(journal.append,key,event)
        return True

    async def authorized(update,context):
        if update.effective_chat is None or update.effective_chat.id!=chat_id:raise ApplicationHandlerStop
        _update.set(update.update_id)
        message=update.effective_message
        if message and message.text:
            try:command_bot_id=getattr(getattr(context,'bot',None),'id',None)
            except RuntimeError:command_bot_id=None
            await journal_write('received:'+str(update.update_id),dict(kind='COMMAND_RECEIVED',update_id=update.update_id,
                command=message.text.split()[0].split('@')[0],chat_id=update.effective_chat.id,
                bot_id=command_bot_id,
                request_sha256=digest(message.text),
                is_bot=getattr(update.effective_user,'is_bot',None),
                user_message_at_utc=int(message.date.timestamp()),received_at_utc=int(time.time())))
    async def error(update,context):
        await journal_write(digest(dict(update=getattr(update,'update_id',None),kind='HANDLER_ERROR')),
            dict(kind='HANDLER_ERROR',update_id=getattr(update,'update_id',None),error_type=type(context.error).__name__,observed_at_utc=int(time.time())))
    async def self_test(update,context):
        """Read-only diagnostics, available only in the authorized test chat."""
        if update.effective_chat is None or update.effective_chat.id!=chat_id:
            return
        message=update.effective_message
        if message is None:
            return
        args=(message.text or '').split()
        mode=args[1].lower() if len(args)>1 else 'all'
        if mode=='overtime':
            from hybrid_engine.overtime_archive_audit import audit,render
            from hybrid_engine.runtime_reports import REPORT_ERRORS,failure
            worker=app.bot_data.get('adaptive_v2_worker')
            if len(args)!=4 or args[2].upper() not in ('NBA','EUROLEAGUE','EUROCUP') or not args[3].isascii() or not args[3].isdigit() or len(args[3])!=4:
                await message.reply_text('Kullanım: /test overtime NBA 2026 (veya EUROLEAGUE / EUROCUP)')
            elif worker is None:
                await message.reply_text('OVERTIME_NATIVE_ARCHIVE_UNAVAILABLE')
            else:
                try:
                    value=await asyncio.wait_for(optional_source_thread(audit,worker.store,args[2].upper(),int(args[3])),timeout=30)
                    await message.reply_text(render(value),parse_mode=None)
                except (REPORT_ERRORS + (asyncio.TimeoutError,)) as exc:
                    await message.reply_text('Uzatma arşivi denetlenemedi · '+failure(exc),parse_mode=None)
            raise ApplicationHandlerStop
        if mode in ('europlayer','eurocalibration') and len(args)==2:
            from hybrid_engine.predictions_command import split_plain
            worker=app.bot_data.get('euroleague_forward_players')
            try:
                if worker is None:raise ValueError('EURO_FORWARD_SERVICE_UNAVAILABLE')
                report=await optional_source_thread(worker.report,probability=mode=='eurocalibration')
                value=json.dumps(dict(report,latest_cycle=worker.last),ensure_ascii=False,indent=2,allow_nan=False)
            except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                value='EuroLeague aday denetimi doğrulanamadı · '+type(exc).__name__
            for part in split_plain(value,limit=3200):await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='agents' and len(args)==2:
            from hybrid_engine.predictions_command import split_plain
            orchestrator=app.bot_data.get('pipeline_orchestrator')
            if orchestrator is not None and not orchestrator.claim_delivery(update.update_id):raise ApplicationHandlerStop
            try:
                value=await asyncio.to_thread(orchestrator.render_safe) if orchestrator else '4 ajan: WAITING · Staging orkestratörü yüklenmedi.'
            except (ValueError,KeyError,TypeError,OSError,RuntimeError) as exc:
                value='4 ajan: FALLBACK · AGENT_COMMAND_READ_FAILED · '+type(exc).__name__
            for part in split_plain(value,limit=3200):await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='eurocalc' and len(args) in (2,3):
            from hybrid_engine.europe_calculation_diagnostics import probe,render_probe
            from hybrid_engine.predictions_command import split_plain
            from hybrid_engine.runtime_reports import REPORT_ERRORS
            try:
                service=europe_services.get('EUROLEAGUE')
                if service is None:raise ValueError('EUROPE_AUDIT_SERVICE_UNAVAILABLE')
                result=await probe(service,args[2] if len(args)==3 else None)
                value=render_probe(result)
            except REPORT_ERRORS as exc:
                value='EuroLeague hesaplama denetimi doğrulanamadı · '+failure(exc)
            for part in split_plain(value,limit=3200):
                await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='v3ratecap' and len(args)==2:
            from hybrid_engine.v3_rate_cap_experiment import evaluate,render
            from hybrid_engine.predictions_command import split_plain
            from hybrid_engine.runtime_reports import REPORT_ERRORS
            assessments=app.bot_data.get('current_assessments')
            try:
                if assessments is None or nba_service is None:raise ValueError('RATE_CAP_ACTIVE_PROTOCOL_REQUIRED')
                result=await optional_source_thread(evaluate,assessments.root,nba_service.ledger.path)
                value=render(result)
            except REPORT_ERRORS as exc:
                value='V3 rate-cap deneyi doğrulanamadı · '+failure(exc)
            for part in split_plain(value,limit=3200):
                await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='v3shrink' and len(args)==2:
            from hybrid_engine.v3_shrink_experiment import experiment,render
            from hybrid_engine.predictions_command import split_plain
            from hybrid_engine.runtime_reports import REPORT_ERRORS
            assessments=app.bot_data.get('current_assessments')
            try:
                if assessments is None or nba_service is None:raise ValueError('SHRINK_ACTIVE_PROTOCOL_REQUIRED')
                result=await optional_source_thread(experiment,assessments.root,nba_service.ledger.path)
                value=render(result)
            except REPORT_ERRORS as exc:
                value='V3 shrinkage deneyi doğrulanamadı · '+failure(exc)
            for part in split_plain(value,limit=3200):
                await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='modelaudit' and len(args)==2:
            from hybrid_engine.paired_archive_audit import audit, render
            from hybrid_engine.predictions_command import split_plain
            from hybrid_engine.runtime_reports import REPORT_ERRORS
            try:
                result=await optional_source_thread(audit,root,app.bot_data['ledger_reports'])
                value=render(result)
            except REPORT_ERRORS as exc:
                value='Aday arşivi denetlenemedi · '+failure(exc)
            for part in split_plain(value,limit=3200):
                await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='acceptance' and len(args)==2:
            from hybrid_engine.accuracy_delivery import read_accuracy, read_analysis, release_sha
            from hybrid_engine.runtime_reports import REPORT_ERRORS
            try:
                status=await asyncio.to_thread(read_accuracy,journal,app.bot_data.get('last_accuracy_all_update'))
            except REPORT_ERRORS as exc:
                status=dict(status='JOURNAL_READ_FAILED', error=failure(exc))
            try:
                analyses=await asyncio.to_thread(read_analysis,journal,
                    dict(app.bot_data.get('last_analysis_delivery_updates',{})),chat_id)
            except REPORT_ERRORS as exc:
                analyses=dict(status='JOURNAL_READ_FAILED',error=failure(exc))
            report=dict(format='ISOLATED_ACCURACY_ACCEPTANCE_V1',running_release_sha=release_sha(),
                        entry_profile=app.bot_data.get('entry_profile'),accuracy=status,analysis_by_league=analyses)
            await message.reply_text(json.dumps(report,ensure_ascii=False,indent=2))
            raise ApplicationHandlerStop
        if mode not in ('all','nba','euroleague','eurocup','roster','research','data','providers','runtime','integrations','engines','predictions','playerimpact'):
            await message.reply_text('Kullanım: /test, /test nba, /test euroleague, /test eurocup, /test roster, /test research, /test data, /test providers [check], /test runtime, /test integrations, /test predictions, /test acceptance, /test modelaudit, /test agents, /test overtime NBA 2026, /test all')
            raise ApplicationHandlerStop
        lines=['ZEYNAL | İZOLE TEST BOTU | ÜRETİM DEĞİL',
            'Telegram komut alımı: OK',
            'Yetkili sohbet: OK',
            'Bu yanıtın teslimi Telegram üzerinden kontrol edilmelidir.']
        from hybrid_engine.integrated_features import RELEASE
        lines.extend(['İşlev sürümü: '+RELEASE,'Etkin bileşenler: /features · Ayrı model skorları: /models NBA MAÇ_KİMLİĞİ'])
        if mode=='predictions':
            command=app.bot_data.get('predictions_command');last=getattr(command,'last_send',None) or {}
            read=getattr(command,'last_read',None) or {};kind=getattr(command,'last_response_kind',None)
            kinds={'PREDICTION_LIST':'TAHMİN LİSTESİ','ERROR_NOTICE':'HATA BİLDİRİMİ','USAGE':'KULLANIM BİLGİSİ'}
            lines.extend(['Arşiv okuma durumu: '+read.get('status','HENÜZ_GÖZLENMEDİ'),
                'Arşiv okuma hata kodu: '+str(read.get('error_code') or 'YOK'),
                'Okuma sınırı (sn): '+str(read.get('deadline_seconds','?')),
                'Gönderilen yanıt: '+kinds.get(kind,'HENÜZ_GÖZLENMEDİ'),
                'Tahmin listesi teslimi: '+('GÖNDERİLDİ' if kind=='PREDICTION_LIST' and last.get('status')=='SENT' else 'DOĞRULANMADI'),
                'Yanıt mesajı gönderimi: '+last.get('status','HENÜZ_GÖZLENMEDİ'),
                'Tamamlanan bölüm: '+str(last.get('sent',0))+'/'+str(last.get('parts',0)),
                'Gönderim sınıfı: '+str(last.get('error_code') or 'YOK'),
                'Teslim kayıt durumu: '+getattr(app.bot.request,'journal_status','BU_TAŞIMADA_İZLENMİYOR')])
            if read:
                now=time.monotonic();started=read.get('started_at')
                queue=(started or now)-read['queued_at']
                lines.append(f'İşçi kuyruğunda bekleme (sn): {max(0,queue):.2f}')
                lines.append('Arşiv doğrulama süresi (sn): '+
                    ('henüz başlamadı' if started is None else f"{max(0,(read.get('finished_at') or now)-started):.2f}"))
        if mode=='playerimpact':
            from hybrid_engine.predictions_command import split_plain
            path=root/'player-effect-smoke.json'
            record=dict(format='NBA_PLAYER_IMPACT_TEST_STATUS_V1',
                mode='SYNTHETIC_AND_LIVE_ARE_SEPARATE',
                training_in_telegram=False,production_changed=False,
                original_forecasts_changed=False,
                live_fixture_player_model_status='BLOCKED_UNLESS_PROSPECTIVE_EVIDENCE_EXISTS')
            worker=app.bot_data.get('adaptive_v2_worker')
            progress=getattr(worker,'progress',{}) if worker else {}
            # Actual /analyze automation is NOT the old adaptive research
            # worker. Report both independently rather than masking a real
            # execution with the worker's NO_ATTEMPT_OBSERVED default.
            automatic=app.bot_data.get('auto_nba_last_attempt')
            record['automatic_nba_data_collection']=(
                dict(automatic) if isinstance(automatic,dict)
                else dict(status='NO_ANALYZE_TRIGGER_OBSERVED_IN_THIS_BOT_PROCESS'))
            record['live_player_minutes_status']=(
                automatic.get('player_input_status','NOT_STARTED')
                if isinstance(automatic,dict) else 'NO_AUTOMATIC_ANALYZE_TRIGGER_OBSERVED')
            record['legacy_worker_player_input_status']=(
                progress.get('player_input_status','NO_ATTEMPT_OBSERVED')
                if isinstance(progress,dict) else 'NOT_OBSERVED')
            record['live_player_model_coefficients_applied']=False
            history=app.bot_data.get('historical_player_review')
            record['historical_player_box_diagnostic']=(history.snapshot() if history else
                dict(status='NOT_LOADED_NO_LIVE_EFFECT_CLAIM'))
            # Verify the REAL archived inputs separately from the synthetic
            # smoke. A roster row or a made-up injury never counts as a
            # prospective training example.
            try:
                from hybrid_engine.player_shadow import readiness as player_readiness
                actual=await asyncio.wait_for(asyncio.to_thread(
                    player_readiness,root/'player-shadow'),timeout=5)
                record['real_player_inputs']=dict(
                    status=actual['status'],
                    prospective_minutes_games=actual['prospective_minutes_games'],
                    rejected_inputs=actual['rejected_inputs'],
                    prepared_artifacts=actual['prepared_artifacts'],
                    offline_fit_target_games=actual['minimum_fit_games'],
                    calibration_status=actual['calibration_status'],
                    production_enabled=actual['production_enabled'])
            except (ValueError,KeyError,TypeError,OSError,asyncio.TimeoutError):
                record['real_player_inputs']=dict(status='READ_UNAVAILABLE_NOT_VERIFIED')
            # Source-attempt evidence is kept separate from synthetic smoke and
            # only names the actual rejected constraints, never player diagnoses.
            try:
                from hybrid_engine.player_inputs import recent_collection_diagnostics
                record['latest_real_collection_attempts']=await asyncio.wait_for(
                    asyncio.to_thread(recent_collection_diagnostics,root/'player-shadow'),timeout=3)
            except (ValueError,KeyError,TypeError,OSError,asyncio.TimeoutError):
                record['latest_real_collection_attempts']=dict(
                    status='READ_UNAVAILABLE_NOT_VERIFIED',read_only=True)
            record['europe_player_score_models']='NOT_VERIFIED_BY_NBA_SYNTHETIC_SMOKE'
            if not path.is_file() or path.is_symlink() or path.stat().st_size>18000:
                record['synthetic_demo']='NOT_RUN'
                record['next_step']='UserLAnd: bash scripts/run_isolated_test_bot.sh --player-effect-smoke'
            else:
                try:
                    wrapped=json.loads(path.read_text())
                    p=wrapped['payload']
                    if (wrapped['sha256']!=digest(p) or
                            p['format']!='NBA_SYNTHETIC_PLAYER_EFFECT_SMOKE_V1' or
                            p['input_classification']!='FULLY_MANUFACTURED_TEST_GAMES_AND_INJURY' or
                            p['original_forecasts_changed'] is not False or
                            p['production_enabled'] is not False or
                            p['network_requests_made']!=0 or
                            p['evidence_is_real_game'] is not False or
                            p['player_effect_is_live'] is not False):
                        raise ValueError('SYNTHETIC_PLAYER_REPORT_PIN_OR_SCOPE')
                    record.update(synthetic_demo=p['status'],
                        synthetic_fit_games=p['synthetic_fit_games'],
                        fake_missing_player=p['simulated_injury'],
                        minute_conservation=dict(before=p['home_rotation_minutes_before'],
                            after=p['home_rotation_minutes_after']),
                        missing_player_minutes=dict(before=p['missing_player_minutes_before'],
                            after=p['missing_player_minutes_after']),
                        replacement_minutes=p['replacement_minutes_top4'],
                        team_control=p['TEAM_BAYES_CONTROL'],
                        player_bayes_before=p['PLAYER_BAYES_BEFORE'],
                        player_bayes_after=p['PLAYER_BAYES_AFTER'],
                        player_bayes_delta=p['PLAYER_BAYES_DELTA'],
                        score_sensitivity_observed=p['score_sensitivity_observed'],
                        warning='SENTETIK_TEST; GERCEK_MAC_OYUNCU_ETKISI_DEGIL')
                except (ValueError,KeyError,TypeError,UnicodeError,OSError):
                    record['synthetic_demo']='INVALID_OR_UNVERIFIED_TEST_REPORT'
            for part in split_plain(json.dumps(record,ensure_ascii=False,indent=2),limit=3200):
                await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='engines':
            from hybrid_engine.active_engine_status import describe as engine_status
            from hybrid_engine.predictions_command import split_plain
            report=await asyncio.to_thread(engine_status,app.bot_data,root)
            for part in split_plain(json.dumps(report,ensure_ascii=False,indent=2),limit=3200):
                await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='integrations':
            from hybrid_engine.production_parity import runtime_command
            await runtime_command(update,context)
            raise ApplicationHandlerStop
        if mode=='runtime':
            from hybrid_engine.runtime_identity import describe
            from hybrid_engine.elite_render import split_blocks
            value=json.dumps(describe(app.bot_data,private=True),ensure_ascii=False,indent=2)
            for part in split_blocks(value.splitlines(),limit=3200):await message.reply_text(part,parse_mode=None)
            raise ApplicationHandlerStop
        if mode=='providers' and (len(args)>3 or len(args)==3 and args[2].lower()!='check'):
            await message.reply_text('Kullanım: /test providers veya /test providers check')
            raise ApplicationHandlerStop
        if mode in ('all','data','providers'):
            from hybrid_engine.provider_health import inspect as inspect_providers,render as render_providers
            bridge=provider_bridge or getattr(app.bot_data.get('europe_data_review'),'bridge',None)
            check=mode=='providers' and len(args)==3
            if check:
                await message.reply_text('Temel sağlayıcı kontrolü başladı. Mevcut anahtarlarla katalog/hesap durumuna bakılıyor; tahmin değiştirilmiyor.')
            health=await inspect_providers(bridge,include_storage=mode in ('all','data'),check=check)
            app.bot_data['last_provider_health']=health
            lines.extend(render_providers(health))
        if mode in ('all','data'):
            lines.extend(['VERİ / MODEL BAĞLANTISI',
                'Ana görünüm: güncel aday varsa ayrı skor; yoksa ilk tahmin açıkça arşiv olarak gösterilir.',
                'V2/V3 adayları ayrı araştırmadır; otomatik model terfisi yok.',
                'Piyasa ve Kadro düğmeleri mevcut skor hesabını güncellemez.',
                'Avrupa kadro kaynağı: resmî haber metni; doğrulanmış oyuncu durum akışı değil.'])
        if mode in ('all','research') and app.bot_data.get('operational_identity'):
            from hybrid_engine.operational_identity import research_lines
            lines.extend(research_lines(app.bot_data))
        worker=app.bot_data.get('adaptive_v2_worker')
        if worker and mode in ('all','research'):
            operational=bool(app.bot_data.get('operational_identity'))
            if not operational or worker.last_report is not None:lines.extend(worker.render().splitlines())
            recheck=app.bot_data.get('native_fixture_recheck')
            if recheck:
                info=recheck.identity()
                lines.extend(['NBA fikstür yeniden kontrolü: ESPN · '+info['calendar'],
                    'Kaynak adaptörü: '+info['format']+' · '+info['policy_sha256'][:12],
                    'UTC maç saati ve tam native kimlik/durum kontrolleri korunur.'])
            study=app.bot_data.get('issue90_research')
            if study:lines.extend(study.render().splitlines())
            p0_worker=app.bot_data.get('nba_p0_background')
            if p0_worker:lines.extend(p0_worker.render())
            segment=app.bot_data.get('p0_segment_startup')
            if segment:lines.append('P0 depolama: '+segment['status']+' · Baseline SHA '+segment['baseline_sha256'][:16]+' · canlı kabul ayrı')
            cycle=app.bot_data.get('research_cycle')
            if cycle and not operational:lines.extend(cycle.render().splitlines())
            history=app.bot_data.get('historical_player_review')
            if history and (not operational or history.last_report is not None):lines.extend(history.render().splitlines())
            assessments=app.bot_data.get('current_assessments')
            if assessments:
                last=assessments.last_report or {}
                lines.append('Güncel analiz zinciri: '+last.get('status','WAITING_UPSTREAM'))
                lines.append('Son turda yeni aday yayınlama: '+str(last.get('candidate_published_count','NOT_REPORTED_BY_STAGE'))+
                    ' · Denenen '+str(last.get('capture_attempt_count','NOT_REPORTED_BY_STAGE'))+
                    ' · Uygun sırada '+str(last.get('eligible_not_yet_saved_count','NOT_REPORTED_BY_STAGE')))
                if last.get('requested_fixture_id'):
                    lines.append('Talep edilen maç kimliği: '+str(last['requested_fixture_id'])[:100])
                    lines.append('Talep edilen maçın üretim sonucu: '+
                        str(last.get('requested_fixture_status','BİLİNMİYOR')))
                for capture in (last.get('captures') or [])[:3]:
                    lines.append('Aday kaydı: '+str(capture.get('fixture_id','KİMLİK_YOK'))[:100]+
                        ' · '+str(capture.get('status','BİLİNMİYOR'))+
                        (' · Engeli: '+str(capture.get('reason','BELİRTİLMEDİ'))[:90]
                         if capture.get('status')=='ABSTAIN' else ''))
                if cycle:
                    lines.append('Gelecek tur öncelikli maç: '+
                        (', '.join(cycle.requested_fixtures[:3]) if cycle.requested_fixtures else 'YOK'))
                if not operational or last:lines.extend(assessments.render_performance().splitlines())
                from hybrid_engine.research_progress_view import paired_details
                lines.extend(paired_details(last))
            bridge=provider_bridge or getattr(app.bot_data.get('europe_data_review'),'bridge',None)
            if bridge is not None and getattr(bridge,'rule_book',None):
                lines.append('Piyasa ödeme kuralı makbuzları: '+bridge.rule_book.status())
            market_capture=app.bot_data.get('prematch_market_capture')
            if market_capture:
                from hybrid_engine.prematch_market_capture import status_text
                lines.extend(league+' otomatik ML / Alt-Üst · '+status_text(status)
                             for league,status in market_capture.league_status.items())
            overtime_warmup=app.bot_data.get('nba_overtime_warmup')
            if overtime_warmup:lines.append(overtime_warmup.render())
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if mode in ('all','nba') and overnight:
            lines.append('NBA otomatik PREMATCH: AÇIK · gelecek 36 saat · son 5 dk yeni kayıt yok')
            lines.append('Kabul deneyi kaydı otomatik; gece komut vermek veya botu durdurmak gerekmez.')
            last=app.bot_data.get('last_nba_overnight_poll') or overnight.last_report or {}
            lines.append('Son NBA otomatik kontrol: '+str(last.get('status','HENÜZ_ÇALIŞMADI')))
            for issue in last.get('stage_errors',[])[:12]:
                lines.append('NBA otomatik aşama: '+issue['stage']+' · '+issue['error']+' · '+issue['error_type'])
            for key in ('acceptance','progress'):
                state=last.get(key) or {}
                if state.get('retry_at_utc'):
                    lines.append(key+' yeniden deneme UTC: '+str(state['retry_at_utc']))
            progress=last.get('progress') or {}
            lines.append('İleri deney: '+str(progress.get('status','HENÜZ_DOĞRULANMADI'))+
                ' · Sonuçlu '+str(progress.get('settled','?'))+' · Bekleyen '+str(progress.get('pending','?')))
            if progress.get('protocol_sha256'):lines.append('Korunan plan SHA: '+progress['protocol_sha256'][:12])
            if progress.get('operational_status'):
                lines.append('İleri deney: '+progress['operational_status']+' · resmî istatistik kapısı '+str(progress.get('official_statistical_gate')))
            skipped=(last.get('acceptance') or {}).get('skipped',{})
            if skipped.get('ORIGINAL_INPUTS_TOO_OLD_FOR_PROTOCOL'):
                lines.append('Eski girdili '+str(skipped['ORIGINAL_INPUTS_TOO_OLD_FOR_PROTOCOL'])+' tahmin kabul deneyine alınmadı; ilk kayıtlar korundu.')
            for group in progress.get('groups',[]):
                lines.append('Aynı kohortta eşleşmiş maç: '+str(group['matched'])+'/100 · Farklı maç günü: '+str(group['day_clusters'])+'/20')
        for code in ('EUROLEAGUE','EUROCUP'):
            if mode in ('all',code.lower()):
                lines.append(code+' yeni tahmin servisi: '+('AÇIK; model ve kaynak her istekte doğrulanır' if code in europe_services else 'DEVRE DIŞI; arşiv listeleme açıktır'))
                if code in europe_services:
                    from hybrid_engine.europe_command_identity import VERSION as alias_version
                    from hybrid_engine.europe_premium_ui import VERSION as ui_version
                    lines.append('Takım adı adaptörü: '+alias_version)
                    lines.append('Düğmeli arşiv görünümü: '+ui_version)
                    last=app.bot_data.get('last_europe_presentation',{}).get(code,{})
                    lines.append('Son görünüm kontrolü: '+last.get('status','HENÜZ_ÇALIŞMADI')+
                                 (' · '+last['error_type'] if last.get('error_type') else ''))
        if mode in ('all','euroleague','eurocup') and app.bot_data.get('europe_prematch_scheduler'):
            lines.append('Avrupa otomatik PREMATCH: AÇIK · gelecek 36 saat · son 5 dk yeni kayıt yok')
            lines.append('EuroLeague / EuroCup için maç saatinde ek komut gerekmiyor.')
            last=app.bot_data.get('last_europe_prematch_poll',{})
            lines.append('Son otomatik kontrol: '+str(last.get('status','HENÜZ_ÇALIŞMADI')))
            for code,data in (last.get('leagues') or {}).items():
                if mode not in ('all',code.lower()):continue
                for row in data.get('results',[])[:4]:
                    d=row.get('diagnostic') or {};trace=row.get('trace') or {}
                    lines.append(code+' · '+row['fixture_id'][:12]+' · '+str(row['status'])+' · '+str(row.get('stage'))+' · '+str(row.get('reason')))
                    if d.get('detail_code'):lines.append('Ayrıntı: '+d['detail_code'])
                    if d.get('model_findings'):lines.append('Model: '+', '.join(d['model_findings']))
                    if trace:lines.append('Aşama süresi: '+str(trace['stage_seconds'])+' sn · toplam '+str(trace['elapsed_seconds'])+' sn')
            if mode=='euroleague':lines.append('Piyasa API kullanmadan tek maç gerçek hesaplama: /test eurocalc')
        if mode in ('all','euroleague','research'):
            maintenance=app.bot_data.get('euroleague_model_renewal')
            if maintenance:lines.extend(maintenance.render())
            euro_player=app.bot_data.get('euroleague_forward_players')
            if euro_player:lines.extend(euro_player.render())
        if mode in ('all','euroleague'):
            try:
                count=len(archive.records)
                lines.append(f'EuroLeague doğrulanmış arşiv kaydı: {count}')
                lines.append('EuroLeague arşiv: OK' if count else 'EuroLeague arşiv: BOŞ')
            except (AttributeError,TypeError,ValueError,OSError) as exc:
                lines.append('EuroLeague arşiv: HATA ('+type(exc).__name__+')')
        if mode in ('all','nba'):
            try:
                if nba_service is not None:
                    from hybrid_engine.results_health import inspect as inspect_results,render as render_results
                    health=await asyncio.to_thread(inspect_results,nba_service.ledger.path)
                    lines.extend(render_results(health,app.bot_data.get('last_result_poll')).splitlines())
                if nba_replay is not None:
                    cases=nba_replay.cases()
                    lines.append(f'NBA replay kayıtları: {len(cases)}')
                    lines.append('NBA replay: OK' if cases else 'NBA replay: BOŞ')
                else:
                    lines.append('NBA replay: YAPILANDIRILMADI')
                lines.append('Canlı NBA hibrit motoru: '+('YÜKLÜ (analiz henüz doğrulanmadı)' if nba_service is not None else 'DEVRE DIŞI'))
            except (TypeError,ValueError,OSError,KeyError) as exc:
                lines.append('NBA replay: HATA ('+type(exc).__name__+')')
        if mode in ('all','roster'):
            packets=app.bot_data.get('verified_roster_packets')
            reports=app.bot_data.get('premium_reports')
            lines.append('Kadro kanıt paketleri (bellek): '+str(len(packets) if isinstance(packets,dict) else 0))
            lines.append('Premium analiz oturumları (bellek): '+str(len(reports) if isinstance(reports,dict) else 0))
            lines.append('Oyuncu kimliği / rapor içeriği / Telegram kadro teslimi: bu komutla doğrulanmaz.')
        registered=[group for group,handlers in app.handlers.items() for handler in handlers if 'predictions' in getattr(handler,'commands',())]
        lines.append('/predictions handler grupları: '+str(registered))
        lines.append('Listeleyici sürümü: '+getattr(app.bot_data.get('predictions_command'),'version','YAPILANDIRILMADI'))
        lines.append('Bu kontrol maç tahmini, gerçek fikstür veya Fly.io dağıtımını doğrulamaz.')
        from hybrid_engine.elite_render import split_blocks
        for part in split_blocks(lines,limit=3200):await message.reply_text(part.replace('\n\n','\n'),parse_mode=None)
        raise ApplicationHandlerStop
    from telegram.ext import CommandHandler, CallbackQueryHandler
    from hybrid_engine.iddaa_bulletin import Bulletin, LEAGUES as bulletin_leagues
    bulletin = Bulletin(root/'iddaa-bulletin')

    async def read_bulletin(league, fixture=None, *, return_observation=False):
        try:
            options={'return_observation': True} if return_observation else {}
            return await asyncio.wait_for(optional_source_thread(bulletin.review, league, fixture, **options), timeout=12)
        except (asyncio.TimeoutError,TimeoutError):
            return 'İddaa · Bülten okuma süresi doldu.'

    async def bulletin_command(update, context):
        league = context.args[0].upper() if len(context.args)==1 else ''
        body = (await read_bulletin(league) if league in bulletin_leagues else
                'Kullanım: /barem NBA, /barem EUROLEAGUE veya /barem EUROCUP')
        await update.effective_message.reply_text(body, parse_mode='HTML')
        raise ApplicationHandlerStop

    if not replay_only:
        app.bot_data['iddaa_bulletin'] = bulletin
        app.add_handler(CommandHandler('barem', bulletin_command), group=-50)
    async def research_command(update,context):
        args=context.args or [];worker=app.bot_data.get('adaptive_v2_worker')
        if not worker or len(args)>2 or (args and args[0].upper() not in ('NBA','EUROLEAGUE','EUROCUP')):
            await update.effective_message.reply_text('Kullanım: /research [NBA|EUROLEAGUE|EUROCUP] [maç_kimliği]. İzole V2 araştırma servisi gerekli.')
        else:
            try:
                value=await asyncio.to_thread(worker.render,args[0].upper() if args else None,args[1] if len(args)>1 else None)
                from hybrid_engine.elite_render import split_blocks
                for part in split_blocks(value.splitlines(),limit=3200):await update.effective_message.reply_text(part,parse_mode=None)
            except (ValueError,KeyError,TypeError,OSError):
                await update.effective_message.reply_text('V2 araştırma arşivi doğrulanamadı. Eski tahminler korunuyor.')
        raise ApplicationHandlerStop
    app.add_handler(CommandHandler('research',research_command),group=-50)
    if nba_service is not None and not replay_only:
        async def rotation_command(update,context):
            try:
                from hybrid_engine.rotation_report import render
                if list(context.args or [])==['status']:
                    cycle=app.bot_data.get('rotation_cycle')
                    parts=[cycle.render_status() if cycle else 'Otomatik rotasyon araştırması kapalı.']
                else:
                    await update.effective_message.reply_text('Rotasyon arşiv denetimi başladı. Bu komut yeni tahmin üretmez.',parse_mode=None)
                    parts=await asyncio.to_thread(render,root/'player-shadow',nba_service.ledger.path,context.args)
                if not parts:raise ValueError('ROTATION_EMPTY_REPLY')
                for part in parts:
                    await update.effective_message.reply_text(part,parse_mode=None)
            except Exception as exc:
                import logging
                from hybrid_engine.sqlite_read_guard import error_reason
                safe=error_reason(exc)
                logging.getLogger(__name__).warning('Rotation command failed: %s',safe)
                await update.effective_message.reply_text('Oyuncu araştırma kaydı doğrulanamadı. Yeni tahmin üretilmedi. Engel: '+safe,parse_mode=None)
            raise ApplicationHandlerStop
        app.add_handler(CommandHandler('rotation',rotation_command),group=-50)
    async def feature_command(update,context):
        if update.effective_chat is None or update.effective_chat.id!=chat_id:return
        from hybrid_engine.integrated_features import features
        from hybrid_engine.predictions_command import split_plain
        for part in split_plain(features(app.bot_data),limit=3200):
            await update.effective_message.reply_text(part,parse_mode=None)
        raise ApplicationHandlerStop
    async def model_command(update,context):
        if update.effective_chat is None or update.effective_chat.id!=chat_id:return
        from hybrid_engine.integrated_features import models
        from hybrid_engine.predictions_command import split_plain
        args=context.args or []
        if len(args)!=2 or args[0].upper() not in ('NBA','EUROLEAGUE','EUROCUP'):
            value='Kullanım: /models NBA|EUROLEAGUE|EUROCUP MAÇ_KİMLİĞİ'
        else:
            try:value=await asyncio.to_thread(models,app.bot_data,args[0].upper(),args[1])
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):
                value='Ayrı model kaydı doğrulanamadı. Kayıtlı ana tahmin korunuyor; /test research ile kaynak durumunu kontrol edin.'
        for part in split_plain(value,limit=3200):await update.effective_message.reply_text(part,parse_mode=None)
        raise ApplicationHandlerStop
    from hybrid_engine.europe_native_roster_source import command_handler as player_source_handler
    app.add_handler(player_source_handler(),group=-50)
    app.add_handler(CommandHandler('features',feature_command),group=-50)
    # Same on-demand read-only public club/news command on test and production.
    from hybrid_engine.production_parity import injurynews_command
    app.add_handler(CommandHandler('injurynews',injurynews_command),group=-50)
    app.add_handler(CommandHandler('models',model_command),group=-50)
    from hybrid_engine.runtime_identity import install as observe_analysis
    observe_analysis(app.bot_data)
    from hybrid_engine.analyze_input import AnalyzeInputGuard
    app.add_handler(CommandHandler('analyze',AnalyzeInputGuard(chat_id).handle),group=-60)
    async def isolated_fixtures(update,context):
        from nba_command import parse_nba_date
        from hybrid_engine.fixture_menu import nba_blocks,euroleague_blocks
        from datetime import datetime,timezone
        command=(update.effective_message.text or '').split()[0].split('@')[0].lower()
        try:
            day=parse_nba_date(context.args or [],datetime.now(timezone.utc))
            code=command[1:].upper()
            if code in europe_services:
                parts=await asyncio.to_thread(europe_services[code].fixture_blocks,day)
            elif command=='/euroleague':
                receipt=await asyncio.to_thread(fetch,'EUROLEAGUE_LIVE',OFFICIAL)
                parts=euroleague_blocks(receipt,day)
            else:
                games=await app.bot_data['nba_fixture_loader'](day)
                parts=nba_blocks(games,day)
            for part in parts:await update.effective_message.reply_text(part,parse_mode='HTML',disable_web_page_preview=True)
        except (ValueError,KeyError,TypeError,OSError):
            await update.effective_message.reply_text('Fikstür kaynağı doğrulanamadı veya tarih geçersiz. Kullanım: '+command+' YYYY-MM-DD. Tahmin üretilmedi.')
        raise ApplicationHandlerStop
    from hybrid_engine.predictions_command import PredictionsCommand
    predictions=PredictionsCommand(RuntimeLedgerReports(nba_service.ledger.path) if nba_service is not None else None,journal,chat_id,
        league_reports=europe_readers,journal_writer=journal_write)
    app.bot_data['predictions_command']=predictions
    app.add_handler(CommandHandler('predictions',predictions.handle),group=-50)
    from hybrid_engine.unified_results_view import LEAGUES,render_all
    from hybrid_engine.predictions_command import split_plain
    async def _three_league_reports():
        reader=app.bot_data['ledger_reports']
        result={}
        for code in LEAGUES:
            result[code]=await asyncio.to_thread(reader.read,code,None)
        return result
    async def results_all_command(update,context):
        """All archived fixtures; never fetches or settles results on demand."""
        if update.effective_chat is None or update.effective_chat.id!=chat_id:
            return
        args=[x.lower() for x in (context.args or [])]
        if args not in ([],['all']):
            await update.effective_message.reply_text('Kullanım: /results all')
            raise ApplicationHandlerStop
        try:
            reports=await _three_league_reports()
            value=await asyncio.to_thread(render_all,reports,now=int(time.time()),detail=True)
        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,RuntimeError) as exc:
            logging.getLogger(__name__).warning('Three-league results unavailable: %s',type(exc).__name__)
            value='Üç lig arşivinden biri doğrulanamadı. Eksik veya hatalı kayıtlar sonuçlanmış sayılmadı.'
        for part in split_plain(value,limit=3200):
            await update.effective_message.reply_text(part,parse_mode=None,disable_web_page_preview=True)
        raise ApplicationHandlerStop
    async def accuracy_all_command(update,context):
        if update.effective_chat is None or update.effective_chat.id!=chat_id:
            return
        args = [x.lower() for x in (context.args or [])]
        candidate=app.bot_data.get('current_assessments')
        reader=app.bot_data['ledger_reports']
        from hybrid_engine.runtime_reports import REPORT_ERRORS
        bridge=provider_bridge or getattr(app.bot_data.get('europe_data_review'),'bridge',None)
        rotation_root=root/'player-shadow'
        has_rotation=nba_service is not None and rotation_root.is_dir()

        def review_market_directions(reports):
            from hybrid_engine.market_direction_results import render
            return render(root,reports,bridge=bridge,assessments=candidate)

        def review_rotation_directions():
            from hybrid_engine.rotation_direction_evidence import render_market_rates
            return render_market_rates(rotation_root,nba_service.ledger.path,bridge)

        if args and args[0]=='market':
            if len(args)>2 or len(args)==2 and args[1].upper() not in LEAGUES:
                await update.effective_message.reply_text('Kullanım · /accuracy market [NBA | EUROLEAGUE | EUROCUP]')
                raise ApplicationHandlerStop
            leagues=(args[1].upper(),) if len(args)==2 else LEAGUES
            def team_market_report():
                reports, errors = {}, []
                for league in leagues:
                    try:
                        reports[league]=reader.read(league,None)
                    except REPORT_ERRORS as exc:
                        errors.append(f'{league} · Arşiv okunamadı · {failure(exc)}')
                try:
                    base=review_market_directions(reports)
                except REPORT_ERRORS as exc:
                    base='Takım modeli piyasa arşivi okunamadı · '+failure(exc)
                return '\n\n'.join([base,*errors])

            async def report_section(render,label):
                try:
                    return await optional_source_thread(render)
                except REPORT_ERRORS as exc:
                    return label+' · Okunamadı · '+failure(exc)

            sections=[report_section(team_market_report,'Takım modeli piyasa yönü denetimi')]
            if 'NBA' in leagues and has_rotation:
                sections.append(report_section(review_rotation_directions,'NBA rotasyon piyasa yönü denetimi'))
            value='\n\n'.join(await asyncio.gather(*sections))
            from hybrid_engine.accuracy_delivery import release_sha
            release=release_sha()
            if release:
                first,_,body=value.partition('\n')
                value=first+'\nStaging sürümü · '+release+'\n'+body
            for part in split_plain(value,limit=3200):
                await update.effective_message.reply_text(part,parse_mode=None,disable_web_page_preview=True)
            raise ApplicationHandlerStop
        if args!=['all']:
            return  # Preserve the existing single-league handlers.
        from hybrid_engine.unified_results_view import accuracy_sections
        def review_iddaa(reports):
            from hybrid_engine.iddaa_comparison import render_comparison
            return render_comparison(bulletin.root,reports)
        from hybrid_engine.accuracy_delivery import send_accuracy
        receipt={}
        value=await asyncio.to_thread(accuracy_sections,reader,
            candidate=candidate.render_performance if candidate else None,
            market=review_iddaa if (bulletin.root/'first-half').is_dir() else None,
            market_directions=review_market_directions,
            rotation_directions=review_rotation_directions if has_rotation else None, receipt=receipt)
        app.bot_data['last_accuracy_all_update']=update.update_id
        await send_accuracy(update,update.effective_message,list(split_plain(value,limit=3200)),receipt,journal_write)
        raise ApplicationHandlerStop
    app.add_handler(CommandHandler('results',results_all_command),group=-50)
    app.add_handler(CommandHandler('accuracy',accuracy_all_command),group=-50)
    from hybrid_engine.health_command import HealthCommand
    health_command=HealthCommand(predictions.reports,journal,chat_id)
    app.bot_data['health_command']=health_command
    app.add_handler(CommandHandler('health',health_command.handle),group=-50)
    if nba_service is not None:app.add_handler(CommandHandler('nba',isolated_fixtures),group=-50)
    if forward_el is not None or 'EUROLEAGUE' in europe_services:app.add_handler(CommandHandler('euroleague',isolated_fixtures),group=-50)
    if 'EUROCUP' in europe_services:app.add_handler(CommandHandler('eurocup',isolated_fixtures),group=-50)
    # A single optional review may run independently of PTB's serial update
    # handler. Never edit a Telegram message from a late background result.
    # The next click reads the refreshed, exact-bound cache.
    europe_review_tasks={}
    europe_review_retry={}
    app.bot_data['europe_review_tasks']=europe_review_tasks

    async def refresh_europe_entry(entry,section,cache,token,timeout,*,deadline=None):
        reviewer=app.bot_data['europe_data_review']
        # First market review may retrieve two bounded official club
        # catalog receipts before the provider's 12s admission window.
        binding=({'assessment_reference':entry['assessment_reference']}
                 if section=='market' and 'assessment_reference' in entry else {})
        def read_review():
            # A queued source job must still be within its admission window
            # when the underlying blocking worker actually starts.
            if deadline is not None and time.time()>=deadline:
                raise ValueError('EUROPE_SOURCE_REVIEW_WINDOW_CLOSED')
            return reviewer.review(entry['europe_context'],section,**binding)
        review=await asyncio.wait_for(optional_source_thread(read_review),timeout=timeout)
        if deadline is not None and time.time()>=deadline:
            raise ValueError('EUROPE_SOURCE_REVIEW_WINDOW_CLOSED')
        if review['original_forecast_sha256']!=entry['europe_forecast_sha256'] or review['section']!=section:
            raise ValueError('EUROPE_SOURCE_REVIEW_BINDING')
        latest=cache.get(token)
        if (latest is None or latest.get('europe_context')!=entry['europe_context']
                or latest.get('europe_forecast_sha256')!=entry['europe_forecast_sha256']
                or latest.get('assessment_reference')!=entry.get('assessment_reference')
                or latest.get('restored_archive_session')):
            raise ValueError('EUROPE_SOURCE_REVIEW_SESSION_CHANGED')
        if review.get('fixture_id',entry['europe_context']['fixture_id'])!=entry['europe_context']['fixture_id']:
            raise ValueError('EUROPE_SOURCE_REVIEW_FIXTURE_BINDING')
        entry=latest
        from hybrid_engine.elite_render import split_blocks
        from hybrid_engine.telegram_premium_ui import cache_report
        entry=dict(entry,sections=dict(entry['sections']),section_pages=dict(entry['section_pages']))
        original=entry.get('europe_original_sections',{}).get(section,'')
        entry['sections'][section]=review['html']
        if section=='roster' or 'archive' not in entry['sections']:
            entry['sections'][section]+='\n\n<b>İLK TAHMİN / ARŞİV KANITI</b>\n'+original
        entry['section_pages'][section]=split_blocks(entry['sections'][section].splitlines(),limit=3200)
        if section=='market':
            details=review.get('details',{})
            reference=binding.get('assessment_reference')
            reported=details.get('current_assessment_sha256')
            if binding and reported is not None and (reference is None or reference.sha256!=reported):
                raise ValueError('EUROPE_MARKET_ASSESSMENT_BINDING')
            # 120-second review cache TTL is not the native price expiry.
            entry['quote_valid_until_utc']=details.get('quote_valid_until_utc',review['valid_until_utc'])
            if details.get('admitted_observations'):
                entry['summary']=entry['summary'].replace('Güncel doğrulanmış barem yok; piyasa ayrıntıları butonda.',
                    'Güncel piyasa kaynak gözlemleri Piyasa düğmesinde; kapsam ve kalibrasyon durumuna bakın.')
        if section=='roster':
            entry['roster_review_at_utc']=review['observed_at_utc']
            entry['roster_valid_until_utc']=review['valid_until_utc']
        cache_report(cache,token,entry)
        return entry

    async def premium_callback(update,context):
        from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
        query=update.callback_query
        if query is None or update.effective_chat is None or update.effective_chat.id!=chat_id:
            return
        data=query.data or ''
        parts=data.split(':')
        if len(parts) not in (3,4) or parts[0]!='zui':
            return
        _,token,section=parts[:3]
        page=int(parts[3]) if len(parts)==4 and parts[3].isascii() and parts[3].isdigit() else 0
        cache=app.bot_data.get('premium_reports',{})
        entry=cache.get(token)
        if entry is None or entry['chat_id']!=chat_id:
            await query.answer('Bu raporun oturumu sona erdi. /analyze ile tekrar açın.',show_alert=True)
            return
        if section=='iddaa':
            from hybrid_engine.iddaa_bulletin import fixture_pages
            from hybrid_engine.telegram_premium_ui import cache_report, keyboard
            fixture = entry.get('europe_context') or entry.get('roster_context')
            pages = entry.get('section_pages',{}).get('iddaa',[])
            expires = entry.get('iddaa_bulletin_expires_at_utc',0)
            now = int(time.time())
            await query.answer()
            if (page==0 and not replay_only and fixture and not entry.get('restored_archive_session')
                    and now<fixture['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS and (not pages or now>=expires)):
                observed = await read_bulletin(fixture['league'],fixture,return_observation=True)
                if isinstance(observed,dict):
                    pages = fixture_pages(observed)
                    expires = min(observed['observed_at_utc']+60,fixture['fixture_start_utc'])
                    if entry.get('rotation_research_receipt_sha256') and nba_service is not None:
                        try:
                            from hybrid_engine.rotation_premium import bound_iddaa_pages
                            bound=await asyncio.wait_for(optional_source_thread(bound_iddaa_pages,
                                root/'player-shadow',nba_service.ledger.path,fixture,
                                entry['rotation_research_receipt_sha256'],observed),timeout=15)
                        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,asyncio.TimeoutError,TimeoutError):
                            bound=None
                        if bound:
                            pages,expires=bound
                        else:
                            pages=['Bu kartın seçili modeline bağlı hesap doğrulanamadı; yalnız kaynak gözlemi.\n\n'+p for p in pages]
                    elif entry.get('nba_market_binding') or entry.get('assessment_reference') is not None:
                        try:
                            from hybrid_engine.current_market_lookup import IndexedMarketReader,bound_iddaa_assessment_pages
                            from hybrid_engine.player_inputs import load_snapshot
                            reader=IndexedMarketReader(app.bot_data['current_assessments'])
                            selected_context=fixture
                            reference=entry.get('assessment_reference')
                            if entry.get('nba_market_binding'):
                                row,reference=entry['nba_market_binding']
                                selected_context=await asyncio.wait_for(optional_source_thread(
                                    load_snapshot,nba_service.ledger.path,row['fixture_id'],verified_row=row),timeout=5)
                            bound=await asyncio.wait_for(optional_source_thread(
                                bound_iddaa_assessment_pages,reader,selected_context,reference,observed,
                                model_expiry=entry.get('current_assessment_valid_until_utc')),timeout=15)
                        except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,asyncio.TimeoutError,TimeoutError):
                            bound=None
                        if bound:
                            pages,expires=bound
                        else:
                            pages=['Seçili model ve bülten eşleşmedi; yalnız kaynak gözlemi.\n\n'+p for p in pages]
                    if pages:
                        entry=dict(entry,section_pages=dict(entry['section_pages'],iddaa=pages),
                                   iddaa_bulletin_expires_at_utc=expires)
                        cache_report(cache,token,entry)
                elif not pages:
                    pages=[observed]
            if not pages:
                pages=['Bu kart için doğrulanmış bülten satırı yok.']
            if page>=len(pages):
                await query.edit_message_text('Sayfa bulunamadı. İddaa düğmesini yeniden açın.',
                    reply_markup=keyboard(token,include_iddaa=True,include_archive='archive' in entry['sections']))
                return
            body=pages[page]
            if entry.get('restored_archive_session') or (expires and int(time.time())>=expires):
                body='Arşiv bülteni · Fiyatlar önceki okumaya ait.\n\n'+body
            try:
                await query.edit_message_text(body, parse_mode='HTML',
                    reply_markup=keyboard(token,section='iddaa',page=page,pages=len(pages),
                        include_iddaa=True,include_archive='archive' in entry['sections']))
            except Exception as exc:
                if 'Message is not modified' not in str(exc):
                    raise
            return
        if section!='summary' and section not in entry['sections']:
            await query.answer('Bölüm bulunamadı.',show_alert=True)
            return
        from hybrid_engine.telegram_premium_ui import keyboard,page_view
        iddaa_available = (section=='market' and not replay_only and (entry.get('tipoff_utc') or 0)>int(time.time())
                           and bool(entry.get('europe_context') or entry.get('roster_context')))
        answered=False
        rotation_refresh=app.bot_data.get('rotation_market_refresh')
        stamp=int(time.time())
        if (section=='market' and page==0 and callable(rotation_refresh)
                and entry.get('rotation_research_receipt_sha256') and entry.get('roster_context')
                and not replay_only
                and not entry.get('restored_archive_session')
                and stamp<min((entry.get('tipoff_utc') or 0)-PREMATCH_MINIMUM_LEAD_SECONDS,
                              entry.get('current_assessment_valid_until_utc') or 0)
                and stamp>=max(entry.get('rotation_market_refresh_expires_at_utc') or 0,
                               entry.get('rotation_native_valid_until_utc') or 0,
                               entry.get('rotation_market_retry_at_utc') or 0)):
            from hybrid_engine.telegram_premium_ui import cache_report
            await query.answer('Bu modelin piyasa fiyatları kontrol ediliyor…')
            answered=True
            try:
                fresh=await asyncio.wait_for(optional_source_thread(
                    rotation_refresh,entry['roster_context'],entry['rotation_research_receipt_sha256']),timeout=28)
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,asyncio.TimeoutError,TimeoutError) as exc:
                logging.getLogger(__name__).warning('Rotation market refresh unavailable: %s',failure(exc))
                fresh=None
            if fresh:
                pages,expiry=fresh
                pages=[*pages,*entry.get('rotation_market_fixed_pages',[])]
                entry=dict(entry,sections=dict(entry['sections'],market='\n\n'.join(pages)),
                           section_pages=dict(entry['section_pages'],market=pages),
                           rotation_market_refresh_expires_at_utc=expiry)
            else:
                entry=dict(entry,rotation_market_retry_at_utc=int(time.time())+60)
            cache_report(cache,token,entry)
        if (section=='market' and len(parts)==3 and not replay_only and provider_bridge is not None
                and nba_service is not None and entry.get('nba_market_binding')
                and not entry.get('restored_archive_session')):
            expiries=entry.get('market_page_valid_until_utc') or []
            deadline=min(entry['current_assessment_valid_until_utc'],
                         entry['tipoff_utc']-PREMATCH_MINIMUM_LEAD_SECONDS)
            if (stamp<deadline and stamp>=entry.get('nba_market_retry_at_utc',0)
                    and (not expiries or any(expiry is None or stamp>=expiry for expiry in expiries))):
                entry['nba_market_retry_at_utc']=stamp+60
                await query.answer('Bu modelin piyasa fiyatları kontrol ediliyor…')
                answered=True
                try:
                    fresh,note=await asyncio.wait_for(
                        _refresh_open_nba_market(entry,nba_service,provider_bridge,deadline),
                        timeout=min(28,max(0,deadline-time.time())))
                except (asyncio.TimeoutError,TimeoutError):
                    fresh,note=None,'Piyasa kontrolü süre sınırına ulaştı.'
                except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
                    logging.getLogger(__name__).warning('NBA market refresh unavailable: %s',type(exc).__name__)
                    fresh,note=None,'Bu kartın tahmin veya fiyat kaydı doğrulanamadı.'
                latest=cache.get(token)
                if latest is not None and latest.get('nba_market_binding')==entry['nba_market_binding']:
                    entry=latest
                    if fresh:
                        from hybrid_engine.telegram_premium_ui import cache_report
                        pages,expiries=fresh
                        entry=dict(entry,sections=dict(entry['sections'],market='\n\n'.join(pages)),
                                   section_pages=dict(entry['section_pages'],market=pages),
                                   market_page_valid_until_utc=expiries)
                        entry.pop('nba_market_refresh_note',None)
                        cache_report(cache,token,entry)
                    else:
                        entry['nba_market_refresh_note']=note
        if section in ('market','roster') and page==0 and entry.get('europe_context'):
            if app.running:
                ctx=entry['europe_context'];now=int(time.time())
                deadline=ctx['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS
                key=(token,section)
                note=None
                expires=entry.get('quote_valid_until_utc' if section=='market' else 'roster_valid_until_utc')
                if replay_only or entry.get('restored_archive_session') or ctx.get('prediction_generated_at_utc') is None or now>=deadline:
                    note='Maç önü kaynak kontrol penceresi kapalı; yalnız kayıtlı gözlem.'
                elif type(expires) is int and now<expires:
                    pass
                elif europe_review_tasks or getattr(app.bot_data['europe_data_review'],'lock',None) is not None and app.bot_data['europe_data_review'].lock.locked():
                    note='Kaynak kontrolü sürüyor; mevcut kayıt gösteriliyor. Sonucu bu düğmeden tekrar açın.'
                elif now<europe_review_retry.get(key,(0,None))[0]:
                    note='Kaynak kontrolü tamamlanamadı: '+europe_review_retry[key][1]+'. Önceki gözlem güncel kabul edilmez.'
                else:
                    note='Kaynak kontrolü arka planda başladı. Sonucu bu düğmeden tekrar açın.'
                    async def background_review():
                        try:
                            await refresh_europe_entry(entry,section,cache,token,
                                min(45 if section=='market' else 20,max(0,deadline-time.time())),deadline=deadline)
                        except Exception as exc:
                            logging.getLogger(__name__).warning('European source review unavailable: %s',type(exc).__name__)
                            europe_review_retry[key]=(int(time.time())+60, failure(exc))
                        finally:
                            europe_review_tasks.pop(key,None)
                    # Bounded retry bookkeeping, not a forecast/source clock.
                    for old_key,(until,_) in list(europe_review_retry.items()):
                        if until<=now:europe_review_retry.pop(old_key,None)
                    europe_review_tasks[key]=app.create_task(background_review(),update=update)
                await query.answer()
                try:
                    view=entry
                    if note:
                        # Do not label an older observation as current while
                        # a refresh is pending/refused.
                        view=dict(entry)
                        view['quote_valid_until_utc' if section=='market' else 'roster_valid_until_utc']=0
                    body,count=page_view(view,section,page,now=now)
                    if note:body=note+'\n\n'+body
                    await query.edit_message_text(body,parse_mode='HTML',disable_web_page_preview=True,
                        reply_markup=keyboard(token,section=section,page=page,pages=count,
                            include_iddaa=iddaa_available,include_archive='archive' in entry.get('sections',{})))
                except ValueError:
                    return
                except Exception as exc:
                    if 'Message is not modified' not in str(exc):raise
                return
            # Direct/offline handler invocation has no running Application
            # lifecycle. Await the same bound review for deterministic callers.
            await query.answer('Güncel Avrupa kaynakları kontrol ediliyor…')
            answered=True
            try:
                entry=await refresh_europe_entry(entry,section,cache,token,45 if section=='market' else 20)
            except Exception as exc:
                logging.getLogger(__name__).warning('European source review unavailable: %s',type(exc).__name__)
                await query.edit_message_text('Avrupa veri kaynağı denetlenemedi veya süre aşıldı. '
                    'Veri yokluğu tam kadro/NO EDGE anlamına gelmez. İlk tahmin korunuyor. Kod: EUROPE_SOURCE_REVIEW_UNAVAILABLE',
                    reply_markup=keyboard(token,include_iddaa=iddaa_available,include_archive='archive' in entry.get('sections',{})))
                return
        if section=='roster' and entry.get('section_pages',{}).get('p0_roster'):
            # Display candidate-bound archived minutes first, not a newer
            # optional observation that could overwrite the P0 evidence tab.
            fixed=entry['section_pages']['p0_roster']
            additional=entry['section_pages'].get('roster',[])
            entry=dict(entry,sections=dict(entry['sections']),section_pages=dict(entry['section_pages']))
            entry['section_pages']['roster']=[*fixed,*(['<b>AYRI KADRO GÖZLEMİ — P0 ROTASYON GİRDİSİ DEĞİL</b>'] if additional else []),*additional]
            entry['sections']['roster']='\n\n'.join(entry['section_pages']['roster'])
        elif section=='roster' and page==0 and entry.get('roster_auto_ready') and (
                int(time.time())<entry.get('roster_valid_until_utc',0)):
            # Already collected in the same /analyze request: no duplicate
            # fetch, no new Telegram message, one in-place paginated card.
            pass
        elif section=='roster' and page==0 and entry.get('roster_context'):
            await query.answer('Güncel kaynaklar kontrol ediliyor…')
            answered=True
            reviewer=app.bot_data.get('current_roster_review')
            if reviewer is not None:
                try:
                    from hybrid_engine.auto_nba_evidence import refresh_for_context,render_auto
                    config=app.bot_data.get('auto_nba_player_pipeline')
                    context=entry['roster_context']
                    if config is not None and nba_service is not None:
                        result=await refresh_for_context(context,nba_service.ledger.path,
                            config,app.bot_data.get('rotation_cycle'))
                        current=render_auto(result)
                        if result.get('roster_report'):
                            current+='\n\n'+result['roster_report']
                    else:
                        # A read-only roster card does not require the optional
                        # minutes pipeline or a live NBA ledger.
                        from hybrid_engine.current_roster import render_review
                        review=await asyncio.wait_for(optional_source_thread(reviewer.review,context),timeout=25)
                        if (review.get('fixture_id')!=context['fixture_id'] or
                            review.get('original_snapshot_sha256')!=context['original_snapshot_sha256']):
                            raise ValueError('ROSTER_REVIEW_CONTEXT_CONFLICT')
                        result=dict(roster_observed_at_utc=review['observed_at_utc'],
                            roster_valid_until_utc=review.get('valid_until_utc'))
                        current=render_review(review)+'\n\n<b>KADRO ETKİLİ MODEL | AYRI ARAŞTIRMA</b>\nOyuncu etkisi aktif skor modeline uygulanmadı (bu salt okunur kadro kontrolünde).'
                    from hybrid_engine.elite_render import split_blocks
                    from hybrid_engine.telegram_premium_ui import cache_report
                    # Preserve any concurrent market-page update made during collection.
                    entry=cache.get(token,entry)
                    entry=dict(entry,sections=dict(entry['sections']),section_pages=dict(entry['section_pages']))
                    entry['sections']['roster']=current+'\n\n'+entry['original_roster_html']
                    entry['section_pages']['roster']=split_blocks(entry['sections']['roster'].splitlines(),limit=3200)
                    now=int(time.time())
                    entry['roster_review_at_utc']=result.get('roster_observed_at_utc',now)
                    valid=result.get('roster_valid_until_utc')
                    entry['roster_valid_until_utc']=min(valid,entry['tipoff_utc']) if type(valid) is int else now
                    entry['roster_auto_ready']=True
                    cache_report(cache,token,entry)
                except Exception as exc:
                    logging.getLogger(__name__).warning('Current roster review unavailable: %s',type(exc).__name__)
                    await query.edit_message_text('Güncel kadro kaynağı denetlenemedi veya süre aşıldı. '
                        'Bu, sakat/cezalı oyuncu yok demek değildir. İlk tahmin değiştirilmedi.',
                        reply_markup=keyboard(token,include_archive='archive' in entry.get('sections',{})))
                    return
        try:
            view_entry=entry
            if entry.get('p0_candidate_sha256') and section in ('summary','period'):
                # Do not apply the independent V3 freshness clock to P0.
                view_entry=dict(entry,current_assessment_panels=True,
                    current_assessment_valid_until_utc=entry['p0_candidate_valid_until_utc'])
            if (section=='roster' and entry.get('p0_candidate_sha256') and
                    page<len(entry.get('section_pages',{}).get('p0_roster',[]))):
                view_entry=dict(entry,roster_review_at_utc=entry['p0_candidate_source_cutoff_utc'],
                    roster_valid_until_utc=entry['p0_candidate_valid_until_utc'])
            body,page_count=page_view(view_entry,section,page,now=int(time.time()))
        except ValueError:
            if not answered:await query.answer('Sayfa bulunamadı. Bölümü yeniden açın.',show_alert=True)
            return
        if entry.get('p0_candidate_sha256') and section=='audit':
            if int(time.time())>=min(entry.get('p0_candidate_valid_until_utc',0),entry['tipoff_utc']-900):
                body='⚠️ P0 adayının kaynak süresi doldu; aşağıdaki değerler arşivdir.\n\n'+body
        if section=='market' and page==0 and entry.get('nba_market_refresh_note'):
            from html import escape
            body=escape(entry['nba_market_refresh_note'])+'\n\n'+body
        if not answered:await query.answer()
        try:
            sent=await query.edit_message_text(body,parse_mode='HTML',
                disable_web_page_preview=True,reply_markup=keyboard(token,section=section,page=page,pages=page_count,include_iddaa=iddaa_available,
                    include_archive='archive' in entry.get('sections',{})))
            if section=='audit' and page==0 and entry.get('p0_initial_delivery_key'):
                from telegram_delivery import record_nba_p0_detail_delivery
                try:
                    await asyncio.to_thread(record_nba_p0_detail_delivery,journal,entry,token,body,sent,
                        getattr(query.message,'message_id',None),getattr(update,'update_id',None))
                except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
                    logging.getLogger(__name__).warning('P0 detail delivery unconfirmed: %s',type(exc).__name__)
        except Exception as exc:
            if 'Message is not modified' not in str(exc):
                raise
    async def decision_cached_callback(update,context):
        # The decision keyboard already emits zdec IDs. This separate handler
        # is deliberately cache-only; no provider refresh or score generation.
        query=update.callback_query
        if query is None or update.effective_chat is None or update.effective_chat.id!=chat_id:
            return
        parts=(query.data or '').split(':')
        if len(parts) not in (3,4) or parts[0]!='zdec':
            return
        _,token,section=parts[:3]
        page=int(parts[3]) if len(parts)==4 else 0
        cache=app.bot_data.get('premium_reports',{})
        entry=cache.get(token)
        if not entry or entry.get('chat_id')!=chat_id or entry.get('decision_card') is not True:
            await query.answer('Bu raporun oturumu sona erdi. /analyze ile tekrar açın.',show_alert=True)
            return
        from hybrid_engine.production_mobile_ui import decision_keyboard,decision_three_market_pages,decision_expiry_note
        from hybrid_engine.iddaa_v3_references import with_cached_pages,period_view
        from hybrid_engine.telegram_premium_ui import page_view
        now=int(time.time())
        if section in ('market','period','refresh'):
            entry=await asyncio.to_thread(with_cached_pages,entry,bulletin.root,now)
        if section=='refresh':
            section='summary';page=0
            await query.answer('Mevcut kayıtlar okundu. Yeni skor için /analyze kullanın.')
        else:
            await query.answer()
        if section=='roster' and entry.get('section_pages',{}).get('p0_roster'):
            fixed=entry['section_pages']['p0_roster']
            additional=entry['section_pages'].get('roster',[])
            values=[*fixed,*(['<b>AYRI KADRO GÖZLEMİ — P0 ROTASYON GİRDİSİ DEĞİL</b>'] if additional else []),*additional]
            entry=dict(entry,sections=dict(entry['sections'],roster='\n\n'.join(values)),
                       section_pages=dict(entry['section_pages'],roster=values))
        try:
            if section=='market':
                values=decision_three_market_pages(entry,now)
                if not 0<=page<len(values):return
                body,count=values[page],len(values)
            else:
                body,count=page_view(entry,section,page,now=now)
                if section=='period' and page==0:
                    body=period_view(entry,body,now)
                body=decision_expiry_note(entry,section,body,now)
                if section=='audit' and entry.get('p0_candidate_sha256') and now>=min(entry.get('p0_candidate_valid_until_utc',0),entry['tipoff_utc']-900):
                    body='⚠️ P0 adayının kaynak süresi doldu; aşağıdaki değerler arşivdir.\n\n'+body
        except (ValueError,KeyError,TypeError):
            return
        try:
            sent=await query.edit_message_text(body,parse_mode='HTML',disable_web_page_preview=True,
                reply_markup=decision_keyboard(token,section=section,page=page,pages=count))
            if section=='audit' and page==0 and entry.get('p0_initial_delivery_key'):
                from telegram_delivery import record_nba_p0_detail_delivery
                try:
                    await asyncio.to_thread(record_nba_p0_detail_delivery,journal,entry,token,body,sent,
                        getattr(query.message,'message_id',None),getattr(update,'update_id',None))
                except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
                    logging.getLogger(__name__).warning('P0 detail delivery unconfirmed: %s',type(exc).__name__)
        except Exception as exc:
            if 'Message is not modified' not in str(exc):raise

    # Register the zui handler first: the first matching callback handler is
    # also used by deterministic staging probes. The patterns remain disjoint.
    app.add_handler(CallbackQueryHandler(premium_callback,
        pattern=r'^zui:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|iddaa)(?::[0-9]{1,3})?$'),group=-50)
    app.add_handler(CallbackQueryHandler(decision_cached_callback,
        pattern=r'^zdec:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|refresh)(?::[0-9]{1,3})?$'),group=-50)
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CallbackQueryHandler(decision_cached_callback,
        pattern=r'^zdec:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|refresh)(?::[0-9]{1,3})?
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CallbackQueryHandler(decision_cached_callback,
        pattern=r'^zdec:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|refresh)(?::[0-9]{1,3})?    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CallbackQueryHandler(decision_cached_callback,
        pattern=r'^zdec:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|refresh)(?::[0-9]{1,3})?
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CallbackQueryHandler(decision_cached_callback,
        pattern=r'^zdec:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive|refresh)(?::[0-9]{1,3})?
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
),group=-50)
    app.add_handler(CommandHandler('test',self_test),group=-50)
    app.add_handler(TypeHandler(Update,authorized),group=-100);app.add_error_handler(error)
    return journal,results


def candidate_args(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--preflight',action='store_true')
    parser.add_argument('--archive-directory');parser.add_argument('--data-directory');parser.add_argument('--result-poll-seconds',type=int,default=300)
    parser.add_argument('--nba-model');parser.add_argument('--nba-model-sha')
    parser.add_argument('--decision-layer',action='store_true');parser.add_argument('--decision-audit');parser.add_argument('--decision-audit-sha')
    parser.add_argument('--forward-euroleague-directory');parser.add_argument('--forward-nba-ledger')
    parser.add_argument('--europe-directory',help='Isolated EuroLeague/EuroCup registries and offline model directory')
    parser.add_argument('--nba-replay-packet');parser.add_argument('--replay-only',action='store_true')
    return parser.parse_args(argv)


def build_candidate_application(args, build_app, *, staging=False):
    """Configure a single authorized candidate process for either polling lifecycle."""
    config=configuration(os.environ)
    if staging and (config['status']=='NOT_CONFIGURED' or args.preflight or args.replay_only or not args.nba_model):
        raise ValueError('STAGING_REQUIRES_DEDICATED_BOT_AND_PINNED_NBA_MODEL')
    # Explicit controlled cutover uses the real staging entry and real Bot API,
    # but never builds production services or starts normal provider jobs.
    if os.getenv('ZEYNAL_V3_PRIVATE_CUTOVER')=='1':
        if not staging:raise ValueError('PRIVATE_CUTOVER_STAGING_ONLY')
        from hybrid_engine.runtime_v3_private_entry import build_private_application
        return build_private_application(args,config)
    # Capture dedicated data credentials before blanking the legacy production
    # bootstrap key. Never inject data keys into main.py or its scheduler.
    from hybrid_engine.provider_access import credentials,ProviderAccess
    data_access=ProviderAccess(credentials())
    if args.preflight or config['status']=='NOT_CONFIGURED':
        print(json.dumps(dict(config,data_providers=data_access.configuration())));return
    if not args.archive_directory or not args.data_directory:raise ValueError('ISOLATED_DIRECTORIES_REQUIRED')
    if args.replay_only and (args.nba_model or args.nba_model_sha or args.forward_euroleague_directory or args.forward_nba_ledger or args.europe_directory):
        raise ValueError('REPLAY_ONLY_FORBIDS_LIVE_MODELS_AND_RESULT_COLLECTION')
    from hybrid_engine.nba_replay import NBAReplayArchive,DEFAULT_PACKET
    nba_replay=NBAReplayArchive(local_path(args.nba_replay_packet) if args.nba_replay_packet else DEFAULT_PACKET)
    if args.result_poll_seconds<60:raise ValueError('BOUNDED_RESULT_POLL_INTERVAL_REQUIRED')
    if bool(args.nba_model)!=bool(args.nba_model_sha):raise ValueError('EXPLICIT_NBA_MODEL_AND_TRUSTED_PIN_REQUIRED')
    nba_model_path=local_path(args.nba_model) if args.nba_model else None
    forward_el=None
    if args.forward_euroleague_directory:
        from hybrid_engine.forward_validation import ForwardRegistry
        forward_el=ForwardRegistry(local_path(args.forward_euroleague_directory))
    forward_nba=local_path(args.forward_nba_ledger) if args.forward_nba_ledger else None
    if bool(args.decision_audit)!=bool(args.decision_audit_sha):raise ValueError('EXPLICIT_AUDIT_PATH_AND_PIN_REQUIRED')
    audit_report=None
    if args.decision_audit:
        from hybrid_engine.decision_integration import read_audit_report
        if not args.decision_layer:raise ValueError('AUDIT_REQUIRES_DECISION_LAYER')
        audit_report=read_audit_report(local_path(args.decision_audit),args.decision_audit_sha)
    archive=FrozenArchive(local_path(args.archive_directory));root=local_path(args.data_directory);root.mkdir(parents=True,exist_ok=True)
    os.environ['PREDICTION_LEDGER_DB']=str(root/'unused-live-ledger.sqlite')
    os.environ['API_SPORTS_KEY']='';os.environ['ENABLE_LEGACY_SCHEDULER']='0'
    os.chdir(root)
    journal=DeliveryJournal(root/'telegram-delivery.sqlite');transport=ControlledTransport(fetch_document,reuse_seconds=30)
    tasks=[]
    from hybrid_engine.isolated_execution import background_task
    async def ready(app):
        me=await app.bot.get_me()
        if me.id!=config['bot_id'] or me.username!=config['username']:raise ValueError('TEST_BOT_SERVER_IDENTITY_MISMATCH')
        hook=await app.bot.get_webhook_info()
        if hook.url:raise ValueError('TEST_BOT_HAS_WEBHOOK_POLLING_NOT_STARTED')
        scheduler=app.bot_data.get('europe_prematch_scheduler')
        auto_europe=os.getenv('ZEYNAL_TEST_EUROPE_AUTO_ENABLED','1')=='1'
        app.bot_data['europe_auto_scheduler_enabled']=bool(scheduler and not args.replay_only and auto_europe)
        if app.bot_data['europe_auto_scheduler_enabled']:tasks.append(background_task(scheduler.run(app)))
        if staging and not args.replay_only and app.bot_data.get('europe_services',{}).get('EUROLEAGUE') is not None:
            from hybrid_engine.euroleague_model_renewal import EuroLeagueModelRenewal
            maintenance=EuroLeagueModelRenewal(app.bot_data['europe_services']['EUROLEAGUE'].models)
            app.bot_data['euroleague_model_renewal']=maintenance
            tasks.append(asyncio.create_task(maintenance.run()))
            from hybrid_engine.euroleague_policy_history import PolicyHistoryEuroLeagueForwardPlayers
            euro_player=PolicyHistoryEuroLeagueForwardPlayers(app.bot_data['europe_services']['EUROLEAGUE'],root/'euroleague-player-forward')
            app.bot_data['euroleague_forward_players']=euro_player
            tasks.append(asyncio.create_task(euro_player.run()))
        bulletin=app.bot_data.get('iddaa_bulletin')
        if bulletin and os.getenv('ZEYNAL_TEST_IDDAA_AUTO_ENABLED','1')=='1':
            from hybrid_engine.iddaa_bulletin import collect_bulletins
            tasks.append(asyncio.create_task(collect_bulletins(bulletin)))
            app.bot_data['iddaa_auto_enabled']=True
        overnight=app.bot_data.get('nba_overnight_scheduler')
        if overnight and not args.replay_only:tasks.append(background_task(overnight.run(app)))
        p0_worker=app.bot_data.get('nba_p0_background')
        if staging and p0_worker and not args.replay_only:tasks.append(asyncio.create_task(p0_worker.run()))
        adaptive=app.bot_data.get('adaptive_v2_worker')
        if adaptive and not args.replay_only:
            cycle=app.bot_data.get('research_cycle')
            if cycle:tasks.append(background_task(cycle.run(app)))
            else:tasks.append(background_task(adaptive.run(app)))
        assessments=app.bot_data.get('current_assessments')
        prepared_rotation_cache=None
        if staging and nba_service is not None and assessments and assessments.overtime_research:
            from hybrid_engine.overtime_warmup import NBAOvertimeWarmup
            options={}
            if not args.replay_only and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
                from hybrid_engine.adaptive_data import FeatureStore
                # Exactly the existing rotation reader's native source scope.
                store=FeatureStore(root/'adaptive-v2/inputs',[root/'live-nba/assets'],
                    lambda *a,**k: (_ for _ in ()).throw(RuntimeError('NETWORK_FORBIDDEN')))
                prepared_rotation_cache={}
                options=dict(rotation_store=store,rotation_cache=prepared_rotation_cache)
            warmup=NBAOvertimeWarmup(assessments,**options)
            warmup.operational_journal=app.bot_data.get('operational_journal')
            app.bot_data['nba_overtime_warmup']=warmup
            tasks.append(asyncio.create_task(warmup.run()))
        if staging and not args.replay_only and nba_service is not None and os.getenv('ZEYNAL_TEST_ROTATION_AUTO_ENABLED','0')=='1':
            from hybrid_engine.rotation_cycle import RotationCycle
            rotation_cycle=RotationCycle(root,nba_service.ledger.path,transport,
                forward_enabled=os.getenv('ZEYNAL_TEST_ROTATION_FORWARD_CALIBRATION','0')=='1',
                selective_enabled=os.getenv('ZEYNAL_TEST_ROTATION_SELECTIVE','0')=='1',
                refresh_enabled=os.getenv('ZEYNAL_TEST_ROTATION_REFRESH','0')=='1',
                half_reference_enabled=True,
                overtime_research=os.getenv('ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH','0')=='1',
                prepared_overtime_cache=prepared_rotation_cache)
            app.bot_data['rotation_cycle']=rotation_cycle
            if adaptive is not None:
                adaptive.rotation_wakeup=lambda snapshot:rotation_cycle.request_fixture(snapshot,source_changed=True)
            tasks.append(background_task(rotation_cycle.run()))
        if (staging and nba_service is not None and provider_bridge is not None
                and os.getenv('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')=='1'):
            from hybrid_engine.prematch_market_capture import PrematchMarketCapture
            market_capture=PrematchMarketCapture(root,nba_service,provider_bridge,
                rotation_enabled='rotation_cycle' in app.bot_data,europe_review=app.bot_data.get('europe_data_review'))
            app.bot_data['prematch_market_capture']=market_capture
            tasks.append(asyncio.create_task(market_capture.run()))
        async def collect():
            while True:
                from hybrid_engine.result_poll import poll_once
                def euroleague_results():
                    receipt=transport('EUROLEAGUE_LIVE',OFFICIAL)
                    result=app.bot_data['test_results'].ingest(receipt)
                    if forward_el is not None:
                        from hybrid_engine.forward_nba_results import report_euroleague
                        forward_el.settle(receipt)
                        report_euroleague(forward_el)
                    return result
                jobs=[('EUROLEAGUE',euroleague_results)]
                if forward_nba is not None:
                    from hybrid_engine.forward_nba_results import collect as collect_forward_nba
                    jobs.append(('FORWARD_NBA',lambda:collect_forward_nba(forward_nba,root/'forward-nba-results',fetcher=transport)))
                if nba_service is not None:
                    from hybrid_engine.nba_ledger_settlement import settle as settle_hybrid_nba
                    jobs.append(('LIVE_NBA',lambda:settle_hybrid_nba(nba_service.ledger,fetcher=transport)))
                for code,service in app.bot_data.get('europe_services',{}).items():
                    jobs.append(('EUROPE_HYBRID_'+code,service.collect_results))
                app.bot_data['last_result_poll']=await poll_once(jobs,journal)
                await asyncio.sleep(args.result_poll_seconds)
        if not args.replay_only:tasks.append(background_task(collect()))
        # Explicit staging-only diagnostic switch. Default remains enabled;
        # no producer, model, archive policy or publication gate is disabled.
        central_audit_enabled=os.getenv('ZEYNAL_TEST_CENTRAL_AUDIT_ENABLED','1')!='0'
        app.bot_data['central_audit_enabled']=bool(staging and not args.replay_only and central_audit_enabled)
        if app.bot_data['central_audit_enabled']:
            from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator
            app.bot_data['_agents_data_root']=str(root)
            orchestrator=PipelineOrchestrator(root,app.bot_data)
            app.bot_data['pipeline_orchestrator']=orchestrator
            tasks.append(asyncio.create_task(orchestrator.run()))
    async def stop(app):
        for task in tasks:task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    builder=(Application.builder().request(AuditedRequest(journal,expected_identity=config))
             .post_init(ready).post_shutdown(stop))
    app=build_app(candidate_builder=builder)
    nba_service=None
    if args.nba_model:
        from hybrid_engine.live_nba import PreparedBayes,LiveNBAHybridService
        nba_service=LiveNBAHybridService(root/'live-nba',PreparedBayes(nba_model_path,trusted_sha256=args.nba_model_sha))
    provider_bridge=None
    if not args.replay_only:
        from hybrid_engine.provider_bridge import ProviderBridge
        from hybrid_engine.settlement_rules import RuleBook
        provider_bridge=ProviderBridge(data_access,root/'provider-evidence',
            rule_book=RuleBook.configured(public_directory=root/'public-nba-settlement' if staging else None),
            extended=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED','1' if staging else '0')=='1',
            extended_profile=os.getenv('ZEYNAL_TEST_ODDS_EXTENDED_PROFILE','standard' if staging else 'full'),
            regions=os.getenv('ZEYNAL_TEST_ODDS_REGIONS','us'),
            player_props=os.getenv('ZEYNAL_TEST_ODDS_PLAYER_PROPS','0')=='1',
            compare_secondary=staging)
    _,results=install_isolated_services(app,archive,root,chat_id=config['chat_id'],transport=transport,nba_service=nba_service,
        decision_layer=args.decision_layer,audit_report=audit_report,nba_replay=nba_replay,replay_only=args.replay_only,forward_el=forward_el,provider_bridge=provider_bridge,
        europe_directory=None if args.replay_only else local_path(args.europe_directory) if args.europe_directory else root/'europe')
    app.bot_data['test_results']=results
    app.bot_data['entry_profile']='MAIN_STAGING' if staging else 'ISOLATED_TEST_BOT'
    if staging:
        from hybrid_engine.operational_identity import install_runtime
        install_runtime(app.bot_data,root)
    return app


def main():
    args=candidate_args()
    from main import build_app
    app=build_candidate_application(args,build_app)
    if app is None:
        return
    from hybrid_engine.isolated_execution import IsolatedExecutor
    # Commands must arrive from the authorized HUMAN test chat; bot self-messages
    # are never counted as real command-input E2E evidence.
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    loop.set_default_executor(IsolatedExecutor())
    app.run_polling(bootstrap_retries=0,drop_pending_updates=False)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(failure_report(exc)))
        raise SystemExit(2)
