"""Read-only comparison of checkout, visible staging process, seal and delivery journal.

Never starts/stops a poller, exposes command lines/credentials, or calls providers.
A disk hash is not proof of an imported module's in-memory identity.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time

from tools.p1_integrated_evidence import staging_seal

ROOT = Path("/home/userland/zeynal-test-isolated/data")
CHECKOUT = Path(__file__).resolve().parents[1]
SHA = re.compile(r"[0-9a-f]{40}")


def git_head(folder):
    try:
        return subprocess.check_output(["git","-C",str(folder),"rev-parse","HEAD"],
                                       stderr=subprocess.DEVNULL,text=True,timeout=3).strip()
    except (OSError,subprocess.SubprocessError):
        return None


def file_pin(folder):
    try:
        return hashlib.sha256((folder/"hybrid_engine/pipeline_orchestrator.py").read_bytes()).hexdigest()
    except OSError:
        return None


def processes():
    result=[]
    inaccessible=0
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        try:
            argv=(path/"cmdline").read_bytes().split(b"\0")
            # Match actual argv tokens, not shell text containing a command.
            if b"--staging" not in argv or not any(x.rsplit(b"/",1)[-1]==b"main.py" for x in argv):
                continue
            row=dict(pid=int(path.name),release_sha=None,index_configured=None,quota_hold=None)
            try:
                cwd=Path(os.readlink(path/"cwd"))
                row.update(cwd=str(cwd),disk_head=git_head(cwd),disk_implementation_sha256=file_pin(cwd))
            except OSError:
                row["cwd_status"]="INACCESSIBLE"
            try:
                env=(path/"environ").read_bytes().split(b"\0")
                for item in env:
                    if item.startswith(b"ZEYNAL_RELEASE_SHA="):
                        value=item.split(b"=",1)[1].decode("ascii","replace")
                        if SHA.fullmatch(value):
                            row["release_sha"]=value
                    if item.startswith(b"ZEYNAL_TEST_PROVIDER_QUOTA_HOLD="):
                        row["quota_hold"]=item.split(b"=",1)[1]==b"1"
                    if item.startswith(b"PYTHONPATH="):
                        raw=item.split(b"=",1)[1]
                        # main.py changes cwd to the data directory after startup.
                        # The launcher pins PYTHONPATH to the checkout instead.
                        if raw and b":" not in raw:
                            code_root=Path(os.fsdecode(raw))
                            if code_root.is_absolute() and git_head(code_root):
                                row.update(code_root=str(code_root),disk_head=git_head(code_root),
                                           disk_implementation_sha256=file_pin(code_root))
                    if item.startswith(b"ZEYNAL_A3_INDEX_DIR="):
                        row["index_configured"]=bool(item.split(b"=",1)[1])
                if row["index_configured"] is None:
                    row["index_configured"]=False
            except OSError:
                row["environment_status"]="INACCESSIBLE"
            result.append(row)
        except OSError:
            inaccessible+=1
    return result,inaccessible


def main():
    def deny(*args,**kwargs):
        raise PermissionError("P1_NETWORK_DENIED")
    socket.socket.connect=deny
    socket.socket.connect_ex=deny
    socket.create_connection=deny
    socket.getaddrinfo=deny
    head=git_head(CHECKOUT)
    pin=file_pin(CHECKOUT)
    rows,unreadable=processes()
    for row in rows:
        row["release_matches_checkout"]=row.get("release_sha")==head if row.get("release_sha") and head else None
        row["disk_implementation_matches_checkout"]=row.get("disk_implementation_sha256")==pin if row.get("disk_implementation_sha256") and pin else None
    try:
        seal=staging_seal(ROOT/"central-agents")
    except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
        seal=dict(acceptance="PARTIAL",reason=type(exc).__name__)
    from hybrid_engine.device_verification import read_journal
    release=rows[0].get("release_sha") if len(rows)==1 else None
    try:
        telegram=read_journal(ROOT/"telegram-delivery.sqlite",asof_utc=int(time.time()),expected_release=release)
    except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
        telegram=dict(status="NOT_VERIFIED",reason=type(exc).__name__)
    result=dict(scope="READ_ONLY_STAGING_SYNC_REVIEW",checkout_sha=head,checkout_implementation_sha256=pin,
                processes=rows,proc_unreadable_entries=unreadable,
                process_identity="OBSERVED_DISK_AND_RELEASE_ENV_NOT_IMPORTED_CODE" if rows else "NOT_OBSERVED",
                staging_seal=seal,telegram_journal=telegram,
                card_callbacks_verified=False,activation_performed=False,
                source_requests=0)
    print(json.dumps(result,ensure_ascii=False),flush=True)


if __name__=="__main__":
    main()
