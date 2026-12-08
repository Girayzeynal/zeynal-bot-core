"""Real MAIN_STAGING private-command entry; normal publication stays closed.

The current-data worker is run in a dedicated child because its validated audit
reader uses scoped module replacement. No monkeypatch enters the polling
process. Existing audit SQLite is reused under its own exclusive lock.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.telegram_evidence import evidence_report
from telegram_delivery import DeliveryJournal

GATES={"budget_pass","cohort_reference_parity","current_clock","fit_observed",
       "full_current_audit_returned","journal_committed","ledger_unchanged",
       "publication_disabled","settled_labels_read","worker_completed"}

def write_once(path,value):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w") as f:
        json.dump(value,f,sort_keys=True,allow_nan=False);f.flush();os.fsync(f.fileno())
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)

def validate_worker(r,release,started):
    audit=r.get("audit") or {};cohort=r.get("cohort") or {};g=r.get("gates") or {}
    return bool(r.get("status")=="CURRENT_STAGING_V3_CANARY_PASS"
        and r.get("release_sha")==release and r.get("historical_replay") is False
        and r.get("current_staging_worker_integration_verified") is True
        and r.get("production_changed") is False and r.get("provider_queries")==0
        and r.get("polling_started") is False and set(g)==GATES
        and all(x is True for x in g.values())
        and r.get("calls",{}).get("audit")==1 and r.get("calls",{}).get("fit",0)>=1
        and audit.get("status")=="LIVE_AUDIT_COMPLETE"
        and type(audit.get("total_native_rows")) is int and audit["total_native_rows"]>0
        and audit.get("completed_native_rows")==audit["total_native_rows"]
        and cohort.get("reference_parity") is True
        and type(r.get("current_clock_utc")) is int
        and started<=r["current_clock_utc"]<=int(time.time())
        and type(r.get("seconds")) in (int,float) and 0<r["seconds"]<=120)

def private_command(update,chat_id,nonce,ready_at):
    m=update.effective_message;chat=update.effective_chat;who=update.effective_user
    return bool(m and chat and who and chat.id==chat_id and chat.type=="private"
        and who.id==chat_id and who.is_bot is False
        and m.text=="/v3cutover "+nonce and ready_at<=int(m.date.timestamp())<=int(time.time())+5)

def worker_env(repo):
    env={k:os.environ[k] for k in ("HOME","PATH","LANG","LC_ALL","TZ","LD_LIBRARY_PATH",
        "PYTHONHOME","VIRTUAL_ENV","TMPDIR") if k in os.environ}
    env.update(PYTHONPATH=str(repo),PYTHONDONTWRITEBYTECODE="1",OPENBLAS_NUM_THREADS="1",
               OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",TZ="Europe/Istanbul")
    return env

def run_worker(repo,release,workspace):
    p=subprocess.run([sys.executable,"-B","-m","hybrid_engine.runtime_live_v3_canary",
        "--workspace",str(workspace),"--release-sha",release,"--current-staging-canary",
        "--skip-reference-recompute","--prior-reference",str(workspace/"reference-1fa3db4.json"),
        "--auto-reference-recompute","--reuse-verified-historical-rows"],
        cwd=repo,env=worker_env(repo),capture_output=True,text=True,timeout=117)
    if len(p.stdout)>2*1024**2:raise ValueError("PRIVATE_WORKER_OUTPUT_LIMIT")
    if not p.stdout.strip():raise ValueError("PRIVATE_WORKER_NO_REPORT")
    r=json.loads(p.stdout.splitlines()[-1])
    return p.returncode,r

def build_private_application(args,config):
    from telegram.ext import Application,CommandHandler
    from hybrid_engine.test_bot import AuditedRequest,_update
    home=Path.home();repo=Path(__file__).resolve().parents[1]
    workspace=local_path(home/"zeynal-live-v3-canary")
    session=local_path(os.environ["ZEYNAL_V3_PRIVATE_SESSION"])
    release=os.environ["ZEYNAL_RELEASE_SHA"];nonce=os.environ["ZEYNAL_V3_PRIVATE_NONCE"]
    if (local_path(args.data_directory)!=home/"zeynal-test-isolated/data"
        or session.parent!=workspace/"private-cutovers" or not session.is_dir()
        or session.stat().st_mode&0o077 or not re.fullmatch("[0-9a-f]{40}",release)
        or not re.fullmatch("[0-9a-f]{24}",nonce)
        or config["status"]!="CONFIGURED_NOT_TESTED" or config["chat_id"]<=0):
        raise ValueError("PRIVATE_CUTOVER_SCOPE")
    if subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True,timeout=10).strip()!=release:
        raise ValueError("PRIVATE_CUTOVER_RELEASE")
    journal=DeliveryJournal(session/"telegram-delivery.sqlite")
    identity=dict(config)
    ready_at=0
    async def ready(app):
        nonlocal ready_at
        me=await app.bot.get_me()
        if (me.id!=config["bot_id"] or me.username!=config["username"] or not me.is_bot
            or (await app.bot.get_webhook_info()).url):
            raise ValueError("PRIVATE_CUTOVER_BOT_IDENTITY")
        chat=await app.bot.get_chat(config["chat_id"])
        if chat.type!="private" or chat.id!=config["chat_id"]:raise ValueError("PRIVATE_CHAT_REQUIRED")
        ready_at=int(time.time())
        write_once(session/"ready.json",dict(release_sha=release,ready_at_utc=ready_at,
            command="/v3cutover "+nonce,publication_enabled=False))
    async def stop(app):pass
    async def handler(update,context):
        if not ready_at or not private_command(update,config["chat_id"],nonce,ready_at):return
        if (session/"attempt.json").exists():return
        now=int(time.time());m=update.effective_message
        try:write_once(session/"attempt.json",dict(update_id=update.update_id,release_sha=release,at_utc=now))
        except FileExistsError:return
        marker=_update.set(update.update_id)
        actual=False;worker_ok=False;stage='COMMAND_JOURNAL'
        try:
            cmd=dict(kind="COMMAND_RECEIVED",update_id=update.update_id,command="/v3cutover",
                chat_id=config["chat_id"],bot_id=config["bot_id"],is_bot=False,request_sha256=digest(m.text),
                user_message_at_utc=int(m.date.timestamp()),received_at_utc=now)
            if not await context.bot.request.append_journal(journal,"received:"+str(update.update_id),cmd):
                raise ValueError("PRIVATE_COMMAND_JOURNAL_UNAVAILABLE")
            stage='WORKER'
            write_once(session/"worker-start.json",dict(release_sha=release,
                command_update_id=update.update_id,at_utc=int(time.time())))
            code,r=await asyncio.to_thread(run_worker,repo,release,workspace)
            stage='WORKER_VALIDATION'
            write_once(session/"worker.json",r)
            worker_ok=code==0 and validate_worker(r,release,now)
            if not worker_ok:raise ValueError("PRIVATE_CURRENT_WORKER_NOT_ACCEPTED")
            pin=hashlib.sha256((session/"worker.json").read_bytes()).hexdigest()
            text=("ZEYNAL | ÖZEL STAGING KABULÜ\n"
                  "Üretim yayını veya maç tahmini değildir.\n"
                  "Release: "+release+"\nWorker SHA256: "+pin+
                  "\nCohort: "+str(r["cohort"]["rows"])+" | Audit: "+
                  str(r["audit"]["completed_native_rows"])+"/"+str(r["audit"]["total_native_rows"])+
                  "\nÇalışma süresi: "+str(r["seconds"])+" sn\nNormal yayın: KAPALI")
            write_once(session/"send-intent.json",dict(update_id=update.update_id,worker_sha256=pin,
                message_sha256=digest(text),at_utc=int(time.time())))
            stage='TELEGRAM_SEND'
            sent=await context.bot.send_message(chat_id=config["chat_id"],text=text,
                disable_notification=True,protect_content=True)
            if (sent.chat.id!=config["chat_id"] or sent.chat.type!="private" or
                sent.from_user is None or sent.from_user.id!=config["bot_id"] or sent.text!=text):
                raise ValueError("PRIVATE_DELIVERY_RESPONSE_BINDING")
            ack=await asyncio.to_thread(journal.get,digest(dict(chat=sent.chat.id,message=sent.message_id)))
            received=await asyncio.to_thread(journal.get,"received:"+str(update.update_id))
            proof=evidence_report([received,ack]) if received and ack else {}
            actual=proof.get("actual_telegram_delivery_verified") is True and proof.get("api_verified_messages")==1
            if not actual:raise ValueError("PRIVATE_DELIVERY_EVIDENCE_REFUSED")
            write_once(session/"receipt.json",dict(status="CONTROLLED_LIVE_STAGING_PRIVATE_E2E_PASS",
                release_sha=release,worker_receipt_sha256=pin,worker_seconds=r["seconds"],
                live_v3_worker_integration_verified=True,actual_telegram_delivery_verified=True,
                integration_scope="REAL_MAIN_STAGING_PRIVATE_HANDLER_CURRENT_GENERATION_NO_PUBLICATION",
                normal_staging_scheduler_integration_verified=False,production_live_v3_worker_integration_verified=False,
                generation_sha256=r["cohort"]["generation_sha256"],audit=r["audit"],
                message_id=sent.message_id,message_sha256=digest(text),delivery_event_sha256=digest(ack),
                command_update_id=update.update_id,publication_enabled=False,provider_queries=0,
                production_changed=False,automatic_retry=False))
        except asyncio.CancelledError:
            # Cancellation is not an Exception on Python 3.10. Preserve an
            # explicit non-success record; never retry or suppress cancellation.
            if not (session/"receipt.json").exists():
                write_once(session/"receipt.json",dict(status="CONTROLLED_LIVE_STAGING_NOT_ACCEPTED",
                    release_sha=release,error_type="CancelledError",failure_stage=stage,
                    current_worker_pass=worker_ok,live_v3_worker_integration_verified=False,
                    actual_telegram_delivery_verified=False,publication_enabled=False,
                    provider_queries=0,production_changed=False,automatic_retry=False))
            raise
        except Exception as exc:
            # No exception text from transport/credentials. Never retry a send.
            if not (session/"receipt.json").exists():
                write_once(session/"receipt.json",dict(status="CONTROLLED_LIVE_STAGING_NOT_ACCEPTED",
                    release_sha=release,error_type=type(exc).__name__,failure_stage=stage,current_worker_pass=worker_ok,
                    live_v3_worker_integration_verified=False,actual_telegram_delivery_verified=False,
                    publication_enabled=False,provider_queries=0,production_changed=False,automatic_retry=False))
        finally:_update.reset(marker)
    app=(Application.builder().token(os.environ["ZEYNAL_TEST_BOT_TOKEN"])
         .request(AuditedRequest(journal,expected_identity=identity))
         .post_init(ready).post_shutdown(stop).build())
    app.bot_data["entry_profile"]="MAIN_STAGING"
    app.bot_data["private_cutover_only"]=True
    app.add_handler(CommandHandler("v3cutover",handler))
    return app
