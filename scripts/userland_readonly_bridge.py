#!/usr/bin/env python3
"""Opt-in, fixed read-only UserLAnd diagnostics through a PRIVATE GitHub issue.
No arbitrary shell, file paths, log upload, model execution, deploy or restart.
"""
import argparse
import datetime as dt
import errno
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OWNER = "Girayzeynal"
OWNER_ID = 239171927
REPO = OWNER + "/zeynal-userland-control"
BASE = "https://api.github.com/repos/" + REPO
HOME = Path.home()
WORKTREE = HOME / "zeynal-nba-p0-acceptance"
ARCHIVE = HOME / "zeynal-test-isolated/data/central-agents"
TARGET = ARCHIVE / "cycle-1796294466971926737/verified_input_bundle.json"
STATE = HOME / ".local/state/zeynal-remote-bridge"
TASK = re.compile(r"ZEYNAL-RO-V1 (status|archive_access)")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def api(token, path="", payload=None):
    if not re.fullmatch(r"(?:|/issues/[1-9][0-9]*(?:/comments(?:\?[^#]*)?)?)", path):
        raise ValueError("API_PATH_REFUSED")
    url = BASE + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "zeynal-readonly-bridge/1",
        "Content-Type": "application/json"})
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(req, timeout=15) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("API_RESPONSE_LIMIT")
        return json.loads(raw), bool(re.search(r'rel="next"', response.headers.get("Link", "")))

def verify_private(token, issue):
    repo, _ = api(token)
    if (repo.get("private") is not True or repo.get("visibility") != "private"
            or repo.get("full_name", "").lower() != REPO.lower()
            or repo.get("owner", {}).get("id") != OWNER_ID):
        raise ValueError("PRIVATE_OWNER_REPO_REQUIRED")
    row, _ = api(token, f"/issues/{issue}")
    if row.get("state") != "open" or "pull_request" in row:
        raise ValueError("OPEN_ISSUE_REQUIRED")

def metadata(p, open_file=False):
    result = {}
    try:
        s = p.lstat()
        result.update(lstat="OK", owner_matches=s.st_uid == os.geteuid(),
                      mode=oct(stat.S_IMODE(s.st_mode)), regular=stat.S_ISREG(s.st_mode),
                      directory=stat.S_ISDIR(s.st_mode))
    except OSError as e:
        result.update(lstat="ERROR", errno=e.errno)
    if open_file:
        fd = None
        try:
            # Walk fixed components with no symlink following, including parents.
            fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
            parts = p.absolute().parts[1:]
            for i, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if i < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                new = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new
            result["open"] = "OK" if stat.S_ISREG(os.fstat(fd).st_mode) else "TYPE_REFUSED"
        except OSError as e:
            result.update(open="ERROR", open_errno=e.errno)
        finally:
            if fd is not None:
                os.close(fd)
    return result

def status():
    value = {"worktree_exists": WORKTREE.is_dir(), "archive": metadata(ARCHIVE)}
    try:
        r = subprocess.run(["git", "-C", str(WORKTREE), "rev-parse", "--verify", "HEAD"],
                           env={"PATH": "/usr/bin:/bin", "HOME": str(HOME),
                                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                                "GIT_OPTIONAL_LOCKS": "0"},
                           capture_output=True, text=True, timeout=5, check=False)
        sha = r.stdout.strip()
        value["head_sha"] = sha if r.returncode == 0 and re.fullmatch(r"[a-f0-9]{40}", sha) else None
    except (OSError, subprocess.TimeoutExpired):
        value["head_sha"] = None
    return value

def run_task(name):
    if name == "status":
        return status()
    if name == "archive_access":
        return {"archive": metadata(ARCHIVE), "cycle": metadata(TARGET.parent),
                "evidence": metadata(TARGET, open_file=True)}
    raise ValueError("TASK_REFUSED")

def utc():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def save(path, value):
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()

def poll(token, issue, actors, state_path, state):
    verify_private(token, issue)
    endpoint = f"/issues/{issue}/comments"
    rows = []
    for page in range(1, 11):
        params = urllib.parse.urlencode({"since": state["since"], "per_page": 100, "page": page})
        batch, more = api(token, endpoint + "?" + params)
        if not isinstance(batch, list):
            raise ValueError("COMMENT_LIST_REFUSED")
        rows.extend(batch)
        if not more:
            break
    else:
        raise ValueError("COMMENT_PAGE_LIMIT")
    for row in sorted(rows, key=lambda x: x["id"]):
        cid = row["id"]
        if cid <= state["last_id"] or row.get("created_at", "") < state["since"]:
            continue
        match = TASK.fullmatch(row.get("body", ""))
        if (match and row.get("user", {}).get("id") in actors
                and row.get("created_at") == row.get("updated_at")):
            name = match.group(1)
            result = run_task(name)
            # Recheck private visibility before any outbound diagnostic.
            verify_private(token, issue)
            api(token, endpoint, {"body": "ZEYNAL-RO-RESULT-V1\n\n"
                + json.dumps({"task_id": cid, "task": name, "at_utc": utc(),
                              "result": result}, sort_keys=True)})
        state["last_id"] = cid
        save(state_path, state)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--issue", type=int)
    parser.add_argument("--actor-id", type=int, action="append", default=[])
    parser.add_argument("--token-stdin", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        assert TASK.fullmatch("ZEYNAL-RO-V1 status")
        assert not TASK.fullmatch("ZEYNAL-RO-V1 rm -rf /")
        assert not TASK.fullmatch("ZEYNAL-RO-V1 archive_access /etc/passwd")
        assert not TASK.fullmatch("ZEYNAL-RO-V1 status\nextra")
        try:
            run_task("unknown")
        except ValueError:
            pass
        else:
            raise AssertionError("unknown accepted")
        print("SELF_TEST_PASS (local dispatch only)")
        return
    if not args.issue or args.issue < 1 or any(x < 1 for x in args.actor_id):
        parser.error("positive --issue and actor IDs required")
    token = sys.stdin.readline().strip() if args.token_stdin else getpass.getpass("GitHub token: ")
    if not token or any(c.isspace() for c in token):
        raise SystemExit("TOKEN_REQUIRED")
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != os.geteuid() or STATE.stat().st_mode & 0o077:
        raise SystemExit("STATE_DIRECTORY_REFUSED")
    lock = os.open(STATE / "agent.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        verify_private(token, args.issue)
        path = STATE / f"issue-{args.issue}.json"
        if path.is_symlink():
            raise SystemExit("STATE_FILE_REFUSED")
        if path.exists():
            state = json.loads(path.read_text())
        else:
            state = {"since": utc(), "last_id": 0}
            save(path, state)
        actors = {OWNER_ID, *args.actor_id}
        print("BRIDGE_READY_READ_ONLY", flush=True)
        while True:
            delay = 60
            try:
                poll(token, args.issue, actors, path, state)
            except urllib.error.HTTPError as e:
                print("GITHUB_HTTP", e.code, flush=True)
                delay = 300
            except (OSError, ValueError, KeyError, TypeError) as e:
                print("POLL_ERROR", type(e).__name__, flush=True)
                delay = 300
            time.sleep(delay)
    finally:
        os.close(lock)

if __name__ == "__main__":
    main()
