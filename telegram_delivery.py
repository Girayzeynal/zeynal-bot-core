"""UTC delivery sidecars. Forecast snapshots are never edited to look newly generated."""
import asyncio
from datetime import datetime,timezone
import html
import json
import logging
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from core.team_identity import digest
from hybrid_engine.message_fit import split_html
from projection_integrity import assert_projection

LOG=logging.getLogger(__name__)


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
    if 'timeline' in report:
        supplied=dict(report['timeline'],response_prepared_at_utc=now)
        supplied['commit_receipt_verified']=False
        supplied['snapshot_integrity_verified']=False
        supplied['archive_packet_verified']=False
        # Immutable NBA replay has its own packet + snapshot proof. It is not
        # represented as a live SQLite commit receipt.
        if report.get('status') == 'NBA_ARCHIVE_REPLAY_OK':
            snapshot=report.get('snapshot')
            from hybrid_engine.nba_replay import PACKET_SHA256
            if (not isinstance(snapshot,dict)
                    or report.get('packet_sha256') != PACKET_SHA256
                    or report.get('snapshot_sha256') != digest(snapshot)
                    or supplied.get('snapshot_sha256') != digest(snapshot)):
                raise ValueError('TIMELINE_REPLAY_ARCHIVE_PROOF_CONFLICT')
            supplied['snapshot_sha256']=digest(snapshot)
            supplied['snapshot_integrity_verified']=True
            supplied['archive_packet_verified']=True
            supplied['archive_packet_sha256']=PACKET_SHA256
            supplied['provenance']='VERIFIED_NBA_ARCHIVE_REPLAY'
        else:
            supplied['snapshot_sha256']=None
        return supplied
    p=report.get('snapshot')
    if p is None:return None
    archived=None;ledger=getattr(service,'ledger',None)
    if ledger is not None:
        path=ledger.path
        with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.2) as db:
            row=db.execute(
                'SELECT s.payload,s.sha256,r.snapshot_sha256,r.completed_utc '
                'FROM live_analysis_snapshots s JOIN live_analysis_commit_receipts r '
                'USING(league,fixture_id,model_digest) '
                'WHERE s.league=? AND s.fixture_id=? AND s.model_digest=?',
                (p['league'],p['fixture_id'],p['model_digest'])).fetchone()
        if row:
            archived_payload=json.loads(row[0])
            if digest(archived_payload)!=row[1] or row[1]!=row[2]:
                raise ValueError('TIMELINE_COMMIT_PROOF_CONFLICT')
            if digest(p) != row[1]:
                raise ValueError('TIMELINE_FULL_SNAPSHOT_MISMATCH')
            if any(archived_payload.get(k)!=p.get(k) for k in
                   ('league','fixture_id','model_digest','created_at_utc','fixture_start_utc',
                    'prediction_identity','v341_evidence','v341_publication_status')):
                raise ValueError('TIMELINE_FIXTURE_OR_ARCHIVE_IDENTITY_CONFLICT')
            archived=row[3]
            snapshot_sha=row[1]
        else:
            snapshot_sha=None
    else:
        snapshot_sha=None
    return dict(prediction_generated_at_utc=p.get('prediction_generated_at_utc'),
        snapshot_created_at_utc=p['created_at_utc'],first_archived_at_utc=archived,
        archive_published_at_utc=archived,tipoff_utc=p.get('fixture_start_utc'),telegram_reply_at_utc=None,
        response_prepared_at_utc=now,telegram_sent_at_utc=None,
        snapshot_sha256=snapshot_sha,commit_receipt_verified=snapshot_sha is not None,
        snapshot_integrity_verified=snapshot_sha is not None,archive_packet_verified=False,
        provenance='LIVE_LEDGER_COMMIT' if snapshot_sha is not None else 'UNVERIFIED',
        reused_forecast=report.get('new_record') is False)


def render_timeline(text,times):
    if times is None:return text
    text=text.replace('\nKayıt: ','\nİlk snapshot kaydı: ',1)
    lines=[text]
    if times.get('reused_forecast'):lines.append('Mevcut tahmin yeniden gösteriliyor; yeniden üretilmedi.')
    lines.extend(['Üretim: '+tsi(times.get('prediction_generated_at_utc')),
        'İlk kalıcı arşiv: '+tsi(times.get('first_archived_at_utc')),
        'Yanıt hazırlandı: '+tsi(times['response_prepared_at_utc'])])
    # The server's accepted-send time is only known AFTER sendMessage completes.
    lines.append('Telegram gönderim zamanı: başarılı API yanıtında ayrı teslim kaydına alınır.')
    value='\n'.join(lines)
    if len(value.encode('utf-16-le'))//2>4096:raise ValueError('TIMELINE_MESSAGE_BUDGET')
    return value


SEND_RETRY_LIMIT=3
SEND_RETRY_MAX_SECONDS=60


async def _send_part(send):
    """Send one part; wait out Telegram flood control (429) instead of losing the reply.

    RetryAfter means the message was refused, so a retry cannot duplicate it. Every other
    failure (including a timeout, where the message may have arrived) is raised unchanged.
    """
    from telegram.error import RetryAfter
    for attempt in range(SEND_RETRY_LIMIT+1):
        try:return await send()
        except RetryAfter as exc:
            wait=exc.retry_after
            wait=wait.total_seconds() if hasattr(wait,'total_seconds') else float(wait)
            if attempt==SEND_RETRY_LIMIT or wait>SEND_RETRY_MAX_SECONDS:raise
            LOG.warning('Telegram flood control: retrying part in %.0f s',wait)
            await asyncio.sleep(wait+.5)


async def reply_analysis(update,context,report,service):
    now=int(time.time())
    p=report.get('snapshot',{}).get('prediction',{})
    if 'quarters' in p:assert_projection(p)
    times=await asyncio.to_thread(timeline,report,service,now)
    snapshot_for_delivery=report.get('snapshot')
    if isinstance(snapshot_for_delivery,dict) and report.get('current_assessment_readonly') is True:
        if digest(snapshot_for_delivery) != report.get('current_assessment_snapshot_sha256'):
            raise ValueError('TELEGRAM_ASSESSMENT_SNAPSHOT_MISMATCH')
    elif isinstance(snapshot_for_delivery,dict) and report.get('status') == 'ANALYSIS_OK':
        snapshot_sha=(times or {}).get('snapshot_sha256')
        if (not snapshot_sha or (times or {}).get('commit_receipt_verified') is not True
                or digest(snapshot_for_delivery) != snapshot_sha):
            raise ValueError('TELEGRAM_SNAPSHOT_COMMIT_NOT_VERIFIED')
    elif isinstance(snapshot_for_delivery,dict) and report.get('status') == 'NBA_ARCHIVE_REPLAY_OK':
        snapshot_sha=(times or {}).get('snapshot_sha256')
        if ((times or {}).get('archive_packet_verified') is not True
                or (times or {}).get('snapshot_integrity_verified') is not True
                or digest(snapshot_for_delivery) != snapshot_sha):
            raise ValueError('TELEGRAM_REPLAY_ARCHIVE_PROOF_NOT_VERIFIED')
    if (not report.get('presentation_version') and
            ((report.get('status') == 'ANALYSIS_OK' and isinstance(report.get('snapshot'),dict))
             or (context.application.bot_data.get('production_premium_ui_enabled') is True
                 and report.get('status') == 'ABSTAIN'))):
        from hybrid_engine.universal_premium_ui import present
        timeline_info = '\n'.join([
            'Üretim: ' + tsi(times.get('prediction_generated_at_utc')),
            'İlk kalıcı arşiv: ' + tsi(times.get('first_archived_at_utc')),
            'Arşiv SHA-256: ' + (str(times.get('snapshot_sha256')) if times.get('snapshot_integrity_verified') is True else 'DOĞRULANMADI'),
            'Arşiv commit makbuzu: ' + ('DOĞRULANDI' if times.get('commit_receipt_verified') is True else ('UYGULANMAZ · arşiv replay' if times.get('archive_packet_verified') is True else 'DOĞRULANMADI')),
            'Canlı commit makbuzu: ' + ('DOĞRULANDI' if times.get('commit_receipt_verified') is True else ('UYGULANMAZ · arşiv replay' if times.get('archive_packet_verified') is True else 'DOĞRULANMADI')),
            'Arşiv paket SHA-256: ' + (str(times.get('archive_packet_sha256')) if times.get('archive_packet_verified') is True else 'UYGULANMAZ'),
            'Yanıt hazırlandı: ' + tsi(times['response_prepared_at_utc']),
        ]) if times is not None else 'Zaman çizelgesi: doğrulanmış kayıt yok.'
        chat = getattr(update, 'effective_chat', None)
        chat_id = getattr(chat, 'id', None)
        if chat_id is not None:
            cache = context.application.bot_data.setdefault('premium_reports', {})
            # Kadro uyarısı: participation of warned players in the model's own games (ESPN box scores),
            # a display annotation only; never part of the seal, never a model input.
            participation = None
            if isinstance(report.get('snapshot'), dict):
                from hybrid_engine.roster_participation import collect_async, read_listing
                participation = await collect_async(report['snapshot'], getattr(service, 'fetch', None))
                participation = dict(participation, listing=read_listing(service, report['snapshot']))
            try:
                report = present(report, cache, chat_id, timeline_info, roster_participation=participation)
            except Exception as exc:
                # A card that cannot be drawn must not hide a sealed forecast: the
                # service's own text below carries the same record without buttons.
                LOG.error('premium presentation failed (%s); plain report sent',type(exc).__name__)
    parts=list(report.get('html_parts') or [report['html']])
    if not report.get('presentation_version'):
        try:
            parts[-1]=render_timeline(parts[-1],times)
        except ValueError as exc:
            if str(exc)!='TIMELINE_MESSAGE_BUDGET':raise
            # Preserve the complete analysis and deliver its verified timeline as
            # a separate Telegram message rather than exceeding the 4096-unit cap.
            parts.append(render_timeline('',times).lstrip('\n'))
    # An over-long part is divided, never dropped: the seal already exists at this point.
    parts=[piece for part in parts for piece in split_html(part)]
    journal=context.application.bot_data.get('delivery_journal')
    key=digest(dict(update_id=update.update_id,chat=update.effective_chat.id,kind='ANALYZE')) if journal else None
    for i,text in enumerate(parts):
        if len(text.encode('utf-16-le'))//2>4096:raise ValueError('TELEGRAM_MESSAGE_BUDGET')
        part_key=key+':part:'+str(i) if journal else None
        request_pin=digest(getattr(update.message,'text',''))
        snapshot=report.get('snapshot') or {}
        evidence=snapshot.get('v341_evidence') or {}
        current_snapshot_sha=(times or {}).get('snapshot_sha256')
        current_identity=snapshot.get('prediction_identity')
        current_v341_status=snapshot.get('v341_publication_status')
        prior=await asyncio.to_thread(journal.get,part_key+':result') if journal else None
        if prior:
            if prior.get('request_sha256')!=request_pin:raise ValueError('DELIVERY_UPDATE_ID_CONFLICT')
            if (prior.get('snapshot_sha256') != current_snapshot_sha
                    or prior.get('prediction_identity') != current_identity
                    or prior.get('v341_publication_status') != current_v341_status):
                raise ValueError('DELIVERY_SNAPSHOT_IDENTITY_CONFLICT')
            if prior['status']!='TELEGRAM_ACCEPTED':raise ValueError('PRIOR_DELIVERY_UNCONFIRMED_NEW_USER_COMMAND_REQUIRED')
            from types import SimpleNamespace
            sent=SimpleNamespace(date=datetime.fromtimestamp(prior['telegram_sent_at_utc'],timezone.utc),message_id=prior['telegram_message_id'])
            continue
        event=dict(record_type='TELEGRAM_ANALYSIS_DELIVERY',timeline=times,
            snapshot_sha256=current_snapshot_sha,
            prediction_identity=current_identity,
            v341_publication_status=current_v341_status,
            v341_model_input_sha256=evidence.get('model_input_sha256'),
            v341_evidence_input_sha256=evidence.get('evidence_input_sha256') or evidence.get('input_sha256'),
            v341_input_sha256=evidence.get('input_sha256'),  # Legacy journal compatibility.
            v341_evidence_payload_sha256=evidence.get('evidence_payload_sha256'),
            update_id=getattr(update,'update_id',None),
            part_index=i,part_count=len(parts),request_sha256=request_pin,message_sha256=digest(text),
            attempted_at_utc=int(time.time()),telegram_sent_at_utc=None)
        if journal:await asyncio.to_thread(journal.append,part_key+':attempt',dict(event,status='ATTEMPTED'))
        try:sent=await _send_part(lambda:update.message.reply_text(text,parse_mode='HTML',disable_web_page_preview=True,
            reply_markup=report.get('reply_markup') if i==0 else None))
        except Exception as exc:
            if journal:await asyncio.to_thread(journal.append,part_key+':result',dict(event,status='NOT_CONFIRMED',error_type=type(exc).__name__))
            raise
        if journal:
            date=getattr(sent,'date',None)
            stamp=int(date.timestamp()) if isinstance(date,datetime) and date.tzinfo is not None else None
            await asyncio.to_thread(journal.append,part_key+':result',dict(event,
                status='TELEGRAM_ACCEPTED' if stamp is not None else 'SERVER_DATE_UNAVAILABLE',
                telegram_sent_at_utc=stamp,telegram_reply_at_utc=stamp,telegram_ack_at_utc=int(time.time()),
                telegram_message_id=getattr(sent,'message_id',None)))
    # Mark delivery only after Telegram's sendMessage call returned successfully.
    marker=getattr(service,'mark_telegram_delivery',None)
    if callable(marker):
        snapshot=report.get('snapshot') or {}
        league=snapshot.get('league') or report.get('requested_league')
        if league:marker(league,delivered=True)
    return sent
