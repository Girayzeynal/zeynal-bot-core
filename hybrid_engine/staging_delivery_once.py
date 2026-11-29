"""One authorized outgoing archive analysis, never a Telegram polling session."""
import argparse
import asyncio
from datetime import datetime
import logging
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from hybrid_engine.test_bot import build_candidate_application, candidate_args, configuration


async def deliver(*, dry_run=False):
    repo=Path(__file__).resolve().parents[1]
    if dry_run:
        os.environ.update(ZEYNAL_TEST_BOT_TOKEN='123456:LOCAL_ONLY',ZEYNAL_TEST_BOT_ID='123456',
                          ZEYNAL_TEST_BOT_USERNAME='LocalTestBot',ZEYNAL_TEST_CHAT_ID='17')
    identity=configuration(os.environ)
    if identity['status']!='CONFIGURED_NOT_TESTED':raise ValueError('STAGING_IDENTITY_REQUIRED')
    # Do not fabricate a human-command receipt or consume getUpdates.
    from main import build_app
    from hybrid_engine.nba_replay import NBAReplayArchive, DEFAULT_PACKET
    from hybrid_engine.telegram_evidence import plaintext
    import hashlib
    before=hashlib.sha256(DEFAULT_PACKET.read_bytes()).hexdigest()
    cwd=Path.cwd()
    with tempfile.TemporaryDirectory(prefix='zeynal-delivery-') as tmp:
        try:
            args=candidate_args(['--replay-only','--archive-directory',str(repo/'docs/prospective/euroleague-20261112'),
                                 '--data-directory',tmp])
            app=build_candidate_application(args,build_app)
            case=NBAReplayArchive().cases()[0];snapshot=case['snapshot']
            day=datetime.fromtimestamp(snapshot['fixture_start_utc'],ZoneInfo('Europe/Istanbul')).date().isoformat()
            report=await app.bot_data['verified_analysis_service'].analyze('NBA',day,case['home'],case['away'])
            if report['status']!='NBA_ARCHIVE_REPLAY_OK' or report['new_record'] is not False:
                raise ValueError('ARCHIVE_ANALYSIS_REFUSED')
            parts=list(report.get('html_parts') or [report['html']])
            parts[0]='<b>ZEYNAL | Gerçek Telegram teslimat denetimi</b>\nArşiv analizi; güncel maç tahmini değildir.\n\n'+parts[0]
            if not parts or len(parts)>8 or any(len(p.encode('utf-16-le'))//2>4096 for p in parts):raise ValueError('MESSAGE_BUDGET')
            if hashlib.sha256(DEFAULT_PACKET.read_bytes()).hexdigest()!=before:raise ValueError('ARCHIVE_MUTATED')
            print('ANALYSIS_SERVICE:',report['status'],'parts:',len(parts),flush=True)
            print('ARCHIVE_SHA256:',before,flush=True)
            if dry_run:
                print('DRY_RUN: NO_TELEGRAM_DELIVERY',flush=True)
                return
            async with app:
                me=await app.bot.get_me()
                if me.id!=identity['bot_id'] or me.username!=identity['username'] or not me.is_bot:
                    raise ValueError('STAGING_BOT_IDENTITY_MISMATCH')
                chat=await app.bot.get_chat(identity['chat_id'])
                if chat.id!=identity['chat_id'] or chat.type!='private':raise ValueError('STAGING_CHAT_MISMATCH')
                sent=[]
                for part in parts:
                    msg=await app.bot.send_message(chat_id=chat.id,text=part,parse_mode='HTML',disable_web_page_preview=True)
                    if msg.chat.id!=chat.id or msg.message_id<=0 or plaintext(part,'HTML')!=msg.text:
                        raise ValueError('TELEGRAM_RESPONSE_CONTENT_MISMATCH')
                    sent.append(msg.message_id)
                events=app.bot_data['delivery_journal'].read()
                accepted=[e for e in events if e.get('kind')=='DELIVERY_ACCEPTED' and e.get('telegram_message_id') in sent]
                if len(accepted)!=len(parts) or any(not(e.get('dedicated_bot_identity_verified') and e.get('expected_chat_matches') and e.get('response_content_matches_request') and e.get('transport')=='OFFICIAL_TELEGRAM_BOT_API') for e in accepted):
                    raise ValueError('TELEGRAM_AUDITED_RECEIPTS_INCOMPLETE')
                for e in accepted:
                    print('TELEGRAM_ACCEPTED_MESSAGE:',e['telegram_message_id'],'UTC:',e['telegram_sent_at_utc'],'SHA256:',e['message_sha256'],flush=True)
                print('TELEGRAM_OUTGOING_ARCHIVE_DELIVERY: VERIFIED',flush=True)
                print('HUMAN_COMMAND_E2E: NOT_EXERCISED; LIVE_MODEL: NOT_EXERCISED; POLLING: NOT_STARTED',flush=True)
        finally:
            os.chdir(cwd)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
    logging.getLogger('httpx').setLevel(logging.ERROR);logging.getLogger('httpcore').setLevel(logging.ERROR)
    try:asyncio.run(deliver(dry_run=args.dry_run))
    except Exception as exc:
        # Network exception strings may contain credential-bearing URLs.
        print('STAGING_DELIVERY_FAILED:',type(exc).__name__,flush=True)
        raise SystemExit(1) from None

if __name__=='__main__':main()
