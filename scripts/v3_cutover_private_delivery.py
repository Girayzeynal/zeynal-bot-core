#!/usr/bin/env python3
"""One explicitly authorized private-chat transport receipt, not live V3 promotion.
Run from the clean accepted 949745f checkout. Dedicated new bot only, never the
existing staging or production bot. No sports providers, no polling service,
no retries of sendMessage, no credentials in receipts or exception output.
"""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

from core.team_identity import digest
from hybrid_engine.telegram_evidence import evidence_report

RELEASE="949745f080447648594d90bdeb6cf2105e2958f4"
PIN="c00070458f1893d6050db944266d9b6a53c933027d79227944580ce46679fcc0"
# Default currently configured staging identity is explicitly forbidden too.
DEFAULT_STAGING_ID=9126277519
MAX_RESPONSE=2*1024*1024
REQUIRED_GATES={
    "actual_worker_completed","all_four_paths_observed","archive_parity",
    "cohort_parity","journal_committed","ledger_bytes_unchanged","model_parity",
    "no_publication","no_registry_publications","settled_labels_read","worker_budget_pass"
}

class Refused(Exception):pass

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise Refused("REDIRECT_REFUSED")

def release_check():
    root=Path.cwd()
    head=subprocess.check_output(["git","rev-parse","HEAD"],cwd=root,timeout=10,text=True).strip()
    dirty=subprocess.check_output(["git","status","--porcelain"],cwd=root,timeout=10,text=True)
    if head!=RELEASE or dirty:raise Refused("EXACT_CLEAN_ACCEPTED_CHECKOUT_REQUIRED")
    from hybrid_engine import telegram_evidence
    if Path(telegram_evidence.__file__).resolve()!=root/"hybrid_engine/telegram_evidence.py":
        raise Refused("ACCEPTED_EVIDENCE_MODULE_REQUIRED")

def read_worker(path):
    path=path.absolute()
    if path.resolve()!=path or not path.is_file() or path.stat().st_size>1024**2:
        raise Refused("WORKER_RECEIPT_PATH")
    raw=path.read_bytes();r=json.loads(raw)
    if (r.get("release_sha")!=RELEASE or r.get("snapshot_sha256")!=PIN or
        r.get("status")!="ISOLATED_REAL_WORKER_PASS" or
        r.get("isolated_real_v3_worker_integration_verified") is not True or
        r.get("historical_replay") is not True or
        r.get("live_v3_worker_integration_verified") is not False or
        r.get("production_changed") is not False or r.get("provider_queries")!=0 or
        set(r.get("gates",{}))!=REQUIRED_GATES or
        not all(v is True for v in r["gates"].values()) or
        any(type(r.get("calls",{}).get(k)) is not int or r["calls"][k]<1
            for k in ("cohort","fit","audit","labels"))):
        raise Refused("WORKER_RECEIPT_NOT_ACCEPTED")
    return hashlib.sha256(raw).hexdigest()

def positive(value):
    if not re.fullmatch(r"[1-9][0-9]{0,15}",value):raise Refused("POSITIVE_ID_REQUIRED")
    return int(value)

def local_staging_ids():
    ids={DEFAULT_STAGING_ID}
    configured=os.environ.get("ZEYNAL_TEST_BOT_ID","")
    if configured.isdigit():ids.add(int(configured))
    path=Path.home()/".zeynal-elite-test-token"
    if path.is_file():
        if path.is_symlink() or path.stat().st_size>512:raise Refused("LOCAL_STAGING_IDENTITY_UNSAFE")
        head=path.read_text().strip().split(":",1)[0]
        if not head.isdigit():raise Refused("LOCAL_STAGING_IDENTITY_UNAVAILABLE")
        ids.add(int(head))
    return ids

def api_client(token):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),
        NoRedirect(),urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    def api(method,body=None,timeout=12):
        if method not in ("getMe","getWebhookInfo","getChat","getUpdates","sendMessage"):
            raise Refused("METHOD_REFUSED")
        try:
            req=urllib.request.Request("https://api.telegram.org/bot"+token+"/"+method,
                data=json.dumps(body or {},separators=(",",":")).encode(),
                headers={"Content-Type":"application/json"},method="POST")
            with opener.open(req,timeout=timeout) as response:
                raw=response.read(MAX_RESPONSE+1)
                if response.status!=200 or len(raw)>MAX_RESPONSE:
                    raise Refused("TELEGRAM_RESPONSE_LIMIT")
        except urllib.error.HTTPError as exc:
            raise Refused("TELEGRAM_HTTP_"+str(exc.code)) from None
        except (OSError,urllib.error.URLError):
            raise Refused("TELEGRAM_TRANSPORT_UNCONFIRMED") from None
        result=json.loads(raw)
        if not isinstance(result,dict) or result.get("ok") is not True or "result" not in result:
            raise Refused("TELEGRAM_API_REFUSED")
        return result
    return api

def human_command(api,chat_id,command,not_before):
    deadline=time.monotonic()+100
    offset=None
    while time.monotonic()<deadline:
        args=dict(timeout=10,limit=100,allowed_updates=["message"])
        if offset is not None:args["offset"]=offset
        rows=api("getUpdates",args,timeout=15)["result"]
        if not isinstance(rows,list):raise Refused("UPDATES_SHAPE")
        for item in rows:
            uid=item.get("update_id")
            if type(uid) is not int or uid<0:raise Refused("UPDATE_ID")
            offset=max(offset or 0,uid+1)
            m=item.get("message") or {};who=m.get("from") or {};chat=m.get("chat") or {}
            date=m.get("date")
            if (chat.get("id")==chat_id and chat.get("type")=="private" and
                who.get("id")==chat_id and who.get("is_bot") is False and
                m.get("text")==command and type(date) is int and not_before<=date<=int(time.time())+5):
                return uid,m
    raise Refused("AUTHORIZED_COMMAND_NOT_OBSERVED")

def events_for(uid,command_message,command,api_response,bot_id,chat_id,text,ack):
    r=api_response["result"];chat=r.get("chat") or {};who=r.get("from") or {}
    stamp=r.get("date");mid=r.get("message_id")
    if (chat.get("id")!=chat_id or chat.get("type")!="private" or
        who.get("id")!=bot_id or who.get("is_bot") is not True or
        type(mid) is not int or mid<=0 or type(stamp) is not int or
        not command_message["date"]<=stamp<=ack+5 or r.get("text")!=text):
        raise Refused("SEND_RESPONSE_BINDING_REFUSED")
    received=dict(kind="COMMAND_RECEIVED",update_id=uid,command=command,
        chat_id=chat_id,bot_id=bot_id,is_bot=False,request_sha256=digest(command),
        user_message_at_utc=command_message["date"],received_at_utc=ack)
    sent=dict(kind="DELIVERY_ACCEPTED",update_id=uid,telegram_sent_at_utc=stamp,
        telegram_reply_at_utc=stamp,telegram_message_id=mid,chat_id=chat_id,ack_at_utc=ack,
        message_sha256=digest(text),transport="OFFICIAL_TELEGRAM_BOT_API",
        bot_id=bot_id,dedicated_bot_identity_verified=True,expected_chat_matches=True,
        response_content_matches_request=True,response_sha256=digest(api_response),
        request_text_sha256=digest(text))
    return [received,sent]

def write_new(path,data):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w") as f:
        json.dump(data,f,sort_keys=True,allow_nan=False);f.flush();os.fsync(f.fileno())

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--worker-receipt",required=True,type=Path)
    p.add_argument("--output",required=True,type=Path)
    p.add_argument("--send-one-private-test",action="store_true")
    a=p.parse_args()
    if not a.send_one_private_test:p.error("explicit private test authorization required")
    os.umask(0o077);release_check()
    worker_pin=read_worker(a.worker_receipt)
    out=a.output.absolute()
    if out.resolve()!=out or out.exists() or not out.parent.is_dir():raise Refused("NEW_PRIVATE_OUTPUT_REQUIRED")
    if input("Type ONLY_DEDICATED_BOT (not your running test/production bot): ").strip()!="ONLY_DEDICATED_BOT":
        raise Refused("LOCAL_AUTHORIZATION_REQUIRED")
    production_id=positive(input("Existing production bot numeric ID (not token): ").strip())
    staging_id=positive(input("Existing running staging bot numeric ID (not token): ").strip())
    denied=local_staging_ids()|{production_id,staging_id}
    username=input("New dedicated test bot username: ").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}",username) or not any(x in username.lower() for x in ("test","sandbox","research")):
        raise Refused("DEDICATED_TEST_USERNAME_REQUIRED")
    chat_id=positive(input("Authorized private admin chat ID: ").strip())
    token=getpass.getpass("New dedicated test bot token (hidden): ").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]{20,128}",token):
        raise Refused("DEDICATED_TOKEN_SHAPE")
    bot_id=int(token.split(":",1)[0])
    if bot_id in denied:raise Refused("ACTIVE_BOT_TOKEN_FORBIDDEN")
    api=api_client(token)
    me=api("getMe")["result"]
    if me.get("id")!=bot_id or me.get("username","").lower()!=username.lower() or me.get("is_bot") is not True:
        raise Refused("BOT_IDENTITY_MISMATCH")
    if api("getWebhookInfo")["result"].get("url"):raise Refused("DEDICATED_BOT_WEBHOOK_PRESENT")
    chat=api("getChat",{"chat_id":chat_id})["result"]
    if chat.get("id")!=chat_id or chat.get("type")!="private":
        raise Refused("PRIVATE_CHAT_REQUIRED")
    out.mkdir(mode=0o700)
    command="/cutover_"+secrets.token_hex(6)
    start=int(time.time())
    print("Send this exact command from the authorized private chat to the NEW dedicated bot:",flush=True)
    print(command,flush=True)
    uid,m=human_command(api,chat_id,command,start)
    text=("ZEYNAL IZ0LE KABUL TESTI\n"
          "Uretim yayini veya mac tahmini degildir.\n"
          "Aday: "+RELEASE+"\n"
          "Izole worker kaniti SHA256: "+worker_pin+"\n"
          "Canli V3 entegrasyonu dogrulanmadi.")
    # Durable one-shot intent written BEFORE the only send. An ambiguous
    # timeout is never retried automatically. Inspect the private chat first.
    write_new(out/"send-intent.json",dict(release_sha=RELEASE,worker_receipt_sha256=worker_pin,
        update_id=uid,chat_sha256=digest(chat_id),bot_sha256=digest(bot_id),text_sha256=digest(text),
        status="SEND_ONCE_ATTEMPT_AUTHORIZED",at_utc=int(time.time())))
    response=api("sendMessage",{"chat_id":chat_id,"text":text,
        "disable_notification":True,"protect_content":True},timeout=15)
    ack=int(time.time())
    events=events_for(uid,m,command,response,bot_id,chat_id,text,ack)
    proof=evidence_report(events,asof_utc=ack)
    if proof["actual_telegram_delivery_verified"] is not True or proof["api_verified_messages"]!=1:
        raise Refused("EVIDENCE_REJECTED")
    receipt=dict(status="PRIVATE_TELEGRAM_TRANSPORT_PASS",release_sha=RELEASE,
        snapshot_sha256=PIN,worker_receipt_sha256=worker_pin,
        actual_telegram_delivery_verified=True,delivery_scope="DEDICATED_PRIVATE_ONE_SHOT_RECEIPT_NOT_LIVE_WORKER_HANDLER",
        live_v3_worker_integration_verified=False,complete_command_suite_verified=False,
        independent_server_signature=False,api_verified_messages=1,
        message_id=events[1]["telegram_message_id"],message_sha256=events[1]["message_sha256"],
        telegram_response_sha256=events[1]["response_sha256"],events_sha256=digest(events),
        telegram_sent_at_utc=events[1]["telegram_sent_at_utc"],provider_queries=0,
        production_changed=False,automatic_retry=False)
    write_new(out/"private-delivery-events.json",events)
    write_new(out/"private-delivery-receipt.json",receipt)
    print(json.dumps(receipt,sort_keys=True),flush=True)
    return 0

if __name__=="__main__":
    try:sys.exit(main())
    except (Refused,ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError,KeyboardInterrupt) as exc:
        # No API URL or token-containing exception message is emitted.
        reason=str(exc) if isinstance(exc,Refused) and re.fullmatch(r"[A-Z0-9_]{1,100}",str(exc)) else type(exc).__name__
        print(json.dumps(dict(status="PRIVATE_DELIVERY_NOT_VERIFIED",reason=reason,
            actual_telegram_delivery_verified=False,automatic_retry=False,production_changed=False)),flush=True)
        sys.exit(2)
