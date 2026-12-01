"""One authorized outgoing archive check per league, without Telegram polling."""
import argparse
import asyncio
from datetime import datetime
import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
from zoneinfo import ZoneInfo

from hybrid_engine.test_bot import build_candidate_application, candidate_args, configuration

EUROPE_PACKET_SHA = '30fd3a08af2a1fd637889bc338b0ca25b1b13e0fe26d0ea433c74fc377c73f08'
EUROPE_ARCHIVE = {'EUROLEAGUE':'e8bf514124bb4b6c41b163564e0fff9f1a9b142352da573447d229367a49cb35',
                  'EUROCUP':'5edc1bc33080b896a49dea5373cf37752cf376cf041de44e3e8702a3d7a42755'}


def restore_europe_evidence(packet, directory):
    if hashlib.sha256(packet.read_bytes()).hexdigest() != EUROPE_PACKET_SHA:
        raise ValueError('STAGING_EUROPE_PACKET_PIN')
    with tarfile.open(packet, 'r:gz') as bundle:
        members = bundle.getmembers()
        if len(members)>32 or sum(m.size for m in members)>16*1024*1024:
            raise ValueError('STAGING_EUROPE_PACKET_BUDGET')
        seen = set()
        for member in members:
            parts = PurePosixPath(member.name).parts
            if (not member.isfile() or not parts or '..' in parts or parts[0]=='/'
                    or parts in seen or len(parts)>2 or not parts[-1].endswith('.json')):
                raise ValueError('STAGING_EUROPE_PACKET_MEMBER')
            seen.add(parts)
            path = directory.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source:
                path.write_bytes(source.read())


async def europe_summaries(app):
    summaries = []
    for league, pin in EUROPE_ARCHIVE.items():
        service = app.bot_data['europe_services'][league]
        records = service.registry.independent_records()
        if len(records)!=1 or records[0]['publication']['forecast']['sha256']!=pin:
            raise ValueError('STAGING_EUROPE_PUBLICATION_PIN')
        payload = records[0]['payload']
        home, away = service.pair(payload)
        ts = payload['fixture']['start_ts_utc']
        day = datetime.fromtimestamp(ts, ZoneInfo('Europe/Istanbul')).date().isoformat()
        if service.existing(day,home,away) is None:
            raise ValueError('STAGING_EUROPE_ARCHIVE_PAIR_REFUSED')
        report = await app.bot_data['verified_analysis_service'].analyze(league,day,home,away)
        if (report.get('status')!='EUROPE_HYBRID_OK' or report.get('forecast_sha256')!=pin
                or report.get('new_record') is not False or not report.get('reply_markup')):
            raise ValueError('STAGING_EUROPE_ANALYSIS_REFUSED')
        if service.registry.independent_records() != records:
            raise ValueError('STAGING_EUROPE_ARCHIVE_CHANGED')
        summaries.append((league, report['html']))
    return summaries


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
    before=hashlib.sha256(DEFAULT_PACKET.read_bytes()).hexdigest()
    cwd=Path.cwd()
    with tempfile.TemporaryDirectory(prefix='zeynal-delivery-') as tmp:
        try:
            europe=Path(tmp)/'europe'
            restore_europe_evidence(repo/'docs/evidence/europe-phase95-native-20261117.tar.gz',europe)
            args=candidate_args(['--archive-directory',str(repo/'docs/prospective/euroleague-20261112'),
                                 '--data-directory',tmp,'--europe-directory',str(europe)])
            app=build_candidate_application(args,build_app)
            case=NBAReplayArchive().cases()[0];snapshot=case['snapshot']
            day=datetime.fromtimestamp(snapshot['fixture_start_utc'],ZoneInfo('Europe/Istanbul')).date().isoformat()
            report=await app.bot_data['verified_analysis_service'].analyze('NBA',day,case['home'],case['away'])
            if report['status']!='NBA_ARCHIVE_REPLAY_OK' or report['new_record'] is not False:
                raise ValueError('ARCHIVE_ANALYSIS_REFUSED')
            parts=[('NBA', report['html'])]
            parts.extend(await europe_summaries(app))
            prefix='<b>ZEYNAL | Arşiv teslimat denetimi</b>\nKayıtlı tahmin · İzole test\n\n'
            parts=[(league,prefix+part) for league,part in parts]
            if any(len(p.encode('utf-16-le'))//2>4096 for _,p in parts):raise ValueError('MESSAGE_BUDGET')
            if hashlib.sha256(DEFAULT_PACKET.read_bytes()).hexdigest()!=before:raise ValueError('ARCHIVE_MUTATED')
            print('ARCHIVE_ANALYSIS_LEAGUES:',','.join(league for league,_ in parts),flush=True)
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
                for league,part in parts:
                    msg=await app.bot.send_message(chat_id=chat.id,text=part,parse_mode='HTML',disable_web_page_preview=True)
                    if msg.chat.id!=chat.id or msg.message_id<=0 or plaintext(part,'HTML')!=msg.text:
                        raise ValueError('TELEGRAM_RESPONSE_CONTENT_MISMATCH')
                    sent.append(msg.message_id)
                    print('TELEGRAM_ARCHIVE_LEAGUE_ACCEPTED:',league,flush=True)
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
