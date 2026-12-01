"""Single-machine, opt-in staging supervisor; never starts the default bot."""
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import tempfile


def main():
    root=Path('/research')
    if os.environ.get('ZEYNAL_FLY_STAGING_ENABLED')!='1' or not root.is_mount():
        raise SystemExit('EXPLICIT_STAGING_ENABLE_AND_RESEARCH_MOUNT_REQUIRED')
    if not re.fullmatch('[0-9a-f]{40}',os.environ.get('ZEYNAL_RELEASE_SHA','')):
        raise SystemExit('EXACT_RELEASE_SHA_REQUIRED')
    model=root/'models/nba-prepared.json'
    model_sha=os.environ.get('ZEYNAL_NBA_MODEL_SHA256','')
    if not re.fullmatch('[0-9a-f]{64}',model_sha) or not model.is_file():
        raise SystemExit('PINNED_NBA_MODEL_REQUIRED')
    # The migration must provide the actual isolated archives, not empty
    # newly-created paths that look like a successful continuity check.
    for path in (root/'archive',root/'data/europe',root/'data/live-nba/nba-hybrid.sqlite'):
        if not path.exists() or path.is_symlink():
            raise SystemExit('EXISTING_RESEARCH_ARCHIVE_REQUIRED')
    from hybrid_engine.test_bot import configuration
    if configuration(os.environ)['status']=='NOT_CONFIGURED':
        raise SystemExit('DEDICATED_TELEGRAM_IDENTITY_REQUIRED')
    token=os.environ.pop('ZEYNAL_AUDIT_TOKEN','')
    if not re.fullmatch(r'github_pat_[A-Za-z0-9_]{20,480}',token):
        raise SystemExit('PRIVATE_VAULT_TOKEN_REQUIRED')
    with tempfile.TemporaryDirectory(prefix='zeynal-audit-token-') as tmp:
        token_file=Path(tmp)/'token'
        fd=os.open(token_file,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,'w') as f:f.write(token+'\n')
        del token
        env=dict(os.environ,ZEYNAL_TEST_ROTATION_AUTO_ENABLED='1',
            ZEYNAL_TEST_ROTATION_PREMIUM='1',ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH='1')
        audit_env={k:v for k,v in env.items() if k in ('PATH','HOME','LANG','LC_ALL','PYTHONPATH','ZEYNAL_RELEASE_SHA')}
        bot=[sys.executable,'-B','/app/main.py','--staging',
            '--archive-directory',str(root/'archive'),'--data-directory',str(root/'data'),
            '--nba-model',str(model),'--nba-model-sha',model_sha,
            '--europe-directory',str(root/'data/europe'),'--result-poll-seconds','300']
        audit=[sys.executable,'-B','-m','hybrid_engine.auto_audit_bridge',
            '--data-directory',str(root/'data'),'--instance','fly','--token-file',str(token_file),
            '--state-directory',str(root/'audit-state'),'--interval','1800']
        children=[]
        stopping=False
        def stop(*args):
            nonlocal stopping
            stopping=True
        signal.signal(signal.SIGINT,stop);signal.signal(signal.SIGTERM,stop)
        try:
            children.append(subprocess.Popen(bot,env=env,start_new_session=True))
            children.append(subprocess.Popen(audit,env=audit_env,start_new_session=True))
            while not stopping:
                if any(p.poll() is not None for p in children):
                    raise SystemExit('SUPERVISED_PROCESS_EXITED')
                time.sleep(1)
        finally:
            for p in children:
                if p.poll() is None:os.killpg(p.pid,signal.SIGTERM)
            end=time.monotonic()+15
            for p in children:
                try:p.wait(timeout=max(.1,end-time.monotonic()))
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid,signal.SIGKILL);p.wait()


if __name__=='__main__':main()
