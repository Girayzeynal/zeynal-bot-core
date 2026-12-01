"""Opt-in, read-only sidecar. Exports allowlisted numeric evidence, never raw archives."""
import argparse
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler

VAULT = "Girayzeynal/zeynal-audit-vault"
API = "https://api.github.com/repos/" + VAULT
MAX_BODY = 2 * 1024 * 1024
LEAGUES = ("NBA", "EUROLEAGUE", "EUROCUP")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def pin(value):
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) else None


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def series(value, count):
    if isinstance(value, (list, tuple)) and len(value) == count:
        result = [number(x) for x in value]
        if None not in result:
            return result
    return None


def metrics(group):
    d = group.get("details") or {}
    def point(x):
        return {k: number(x.get(k)) for k in ("n", "mae", "rmse", "bias")}
    out = dict(model_digest=pin(group.get("model_digest")), n=number(group.get("n")),
               calibration_status="NOT_CALIBRATED")
    for key in ("team_scores", "total", "margin", "home", "away"):
        out[key] = point(d.get(key) or {})
    for key, labels in (("periods", ("1Q", "2Q", "3Q", "4Q")),
                        ("period_totals", ("1Q", "2Q", "3Q", "4Q")),
                        ("halves", ("1H", "2H")), ("half_totals", ("1H", "2H"))):
        out[key] = {x: point((d.get(key) or {}).get(x) or {}) for x in labels}
    out["winner"] = {k: number((d.get("winner") or {}).get(k))
                     for k in ("n", "brier", "log_loss")}
    return out


def chronological_bias_trial(rows):
    """Fixed shrinkage candidate; never modifies predictions or promotes a model."""
    cohorts = {}
    excluded = 0
    for r in rows:
        p, a = series(r.get("prediction"), 2), series(r.get("actual"), 2)
        if a is None:
            continue
        clocks = [r.get(k) for k in ("prediction_generated_at_utc", "first_archived_at_utc",
                                      "fixture_start_utc", "label_available_utc")]
        fid, model = pin(r.get("fixture_id")), pin(r.get("model_digest"))
        if (p is None or not fid or not model or
                r.get("eligible_for_live_performance", True) is not True or
                any(type(t) is not int for t in clocks) or
                not 0 < clocks[0] <= clocks[1] < clocks[2] < clocks[3]):
            excluded += 1
            continue
        cohorts.setdefault(model, {}).setdefault(fid, []).append((clocks, p, a))
    def stat(values):
        if not values:
            return None
        n = len(values)
        return dict(n=n, mae=sum(abs(v) for v in values)/n,
                    rmse=math.sqrt(sum(v*v for v in values)/n), bias=sum(values)/n)
    results = []
    for model, fixtures in sorted(cohorts.items()):
        # Ambiguous duplicate first forecasts are not silently selected.
        clean = [v[0] for v in fixtures.values() if len(v)==1]
        duplicates = sum(len(v) for v in fixtures.values() if len(v)!=1)
        base, adjusted, base_team, adjusted_team = [], [], [], []
        trained = 0
        max_prior = 0
        for clocks, p, a in clean:
            history = [(pp, aa) for cc, pp, aa in clean if cc[3] < clocks[0]]
            shifts = [sum(pp[i]-aa[i] for pp, aa in history)/(len(history)+20)
                      for i in (0,1)]
            e = [p[i]-a[i] for i in (0,1)]
            e2 = [e[i]-shifts[i] for i in (0,1)]
            base.append(sum(e)); adjusted.append(sum(e2))
            base_team.extend(e); adjusted_team.extend(e2)
            trained += bool(history)
            max_prior = max(max_prior, len(history))
        results.append(dict(model_digest=model, n=len(clean), with_prior=trained,
            max_prior=max_prior, duplicate_rows_excluded=duplicates,
            baseline_total=stat(base), candidate_total=stat(adjusted),
            baseline_team=stat(base_team), candidate_team=stat(adjusted_team)))
    return dict(status="RETROSPECTIVE_POINT_SCORE_TRIAL_NOT_CALIBRATED",
                prior_weight=20, excluded_rows=excluded, cohorts=results,
                probability_calibrated=False, automatic_promotion=False)


def future_score_candidates(rows,now):
    """Separate point-only candidates; no new probabilities or original writes."""
    from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
    history={}
    future={}
    for r in rows:
        fid,model=pin(r.get("fixture_id")),pin(r.get("model_digest"))
        p=series(r.get("prediction"),2)
        g,b,s,l=(r.get(k) for k in ("prediction_generated_at_utc","first_archived_at_utc",
                                   "fixture_start_utc","label_available_utc"))
        if (not fid or not model or p is None or min(p)<=0 or
            r.get("eligible_for_live_performance",True) is not True or
            any(type(t) is not int for t in (g,b,s)) or
            not 0<g<=b<s-PREMATCH_MINIMUM_LEAD_SECONDS or b>now):
            continue
        key=(model,fid)
        a=series(r.get("actual"),2)
        if a is not None and type(l) is int and s<l<now:
            history.setdefault(key,[]).append((p,a))
        elif r.get("actual") is None and now<s-PREMATCH_MINIMUM_LEAD_SECONDS:
            future.setdefault(key,[]).append(r)
    result=[]
    for (model,fid),versions in sorted(future.items(),key=lambda item:item[1][0]["fixture_start_utc"]):
        if len(versions)!=1:continue
        r=versions[0]
        prior=[v[0] for (m,f),v in history.items() if m==model and f!=fid and len(v)==1]
        if not prior:continue
        p=r["prediction"];q=r.get("predicted_quarters")
        if not isinstance(q,list) or len(q)!=4:continue
        q=[series(v,2) for v in q]
        if any(v is None or min(v)<0 for v in q) or any(abs(sum(v[i] for v in q)-p[i])>1e-6 for i in (0,1)):
            continue
        shift=[sum(pp[i]-aa[i] for pp,aa in prior)/(len(prior)+20) for i in (0,1)]
        adjusted=[p[i]-shift[i] for i in (0,1)]
        if min(adjusted)<=0:continue
        quarters=[[v[i]*adjusted[i]/p[i] for i in (0,1)] for v in q]
        result.append(dict(fixture_id=fid,model_digest=model,
            original_snapshot_sha256=pin(r.get("snapshot_sha256")),generated_at_utc=now,
            original_generated_at_utc=r["prediction_generated_at_utc"],
            valid_until_utc=r["fixture_start_utc"]-PREMATCH_MINIMUM_LEAD_SECONDS,
            prior_games=len(prior),original=p,candidate=adjusted,
            quarters=quarters,total=sum(adjusted),status="POINT_SCORE_SHADOW_NOT_PROMOTED",
            calibrated=False,probabilities=None))
        if len(result)>=16:break
    return result


def summarize(report, now):
    if report.get("status") != "VERIFIED_LIVE_REPORT":
        return {"status": "ARCHIVE_NOT_VERIFIED"}
    rows = report["forecasts"]
    fixtures = {}
    for r in rows:
        fid = pin(r.get("fixture_id"))
        if fid is None:
            raise ValueError("FIXTURE_PIN_REQUIRED")
        fixtures.setdefault(fid, []).append(r)
    recent = sorted(rows, key=lambda r: (r["fixture_start_utc"], r["fixture_id"],
                                         r["model_digest"]))[-80:]
    cases = []
    for r in recent:
        p, a = series(r.get("prediction"), 2), series(r.get("actual"), 2)
        qs = r.get("predicted_quarters")
        quarters = [series(q, 2) for q in qs] if isinstance(qs, list) and len(qs) == 4 else None
        ap = r.get("actual_periods") or {}
        actual_q = {s: series(ap.get(s, [])[:4], 4) for s in ("home", "away")}
        ids = [v for v in r.get("provider_fixture_ids", []) if isinstance(v, str)
               and re.fullmatch("[0-9]{1,15}", v)]
        cases.append(dict(fixture_id=pin(r["fixture_id"]), provider_numeric_ids=ids[:4],
                          model_digest=pin(r.get("model_digest")),
                          snapshot_sha256=pin(r.get("snapshot_sha256")),
                          start=number(r.get("fixture_start_utc")),
                          generated=number(r.get("prediction_generated_at_utc")),
                          archived=number(r.get("first_archived_at_utc")),
                          label_available=number(r.get("label_available_utc")),
                          prediction=p, actual=a, quarters=quarters, actual_quarters=actual_q,
                          winner=series(r.get("winner"), 3),
                          total_error=None if p is None or a is None else sum(p)-sum(a),
                          eligible=r.get("eligible_for_live_performance", True) is True))
    from hybrid_engine.causal_probability_trial import trial as probability_trial
    return dict(status="LOCAL_VERIFIED_REPORT", fixtures=len(fixtures),
                matched=sum(any(r.get("actual") is not None for r in g) for g in fixtures.values()),
                started_unmatched=sum(g[0]["fixture_start_utc"] <= now and
                    not any(r.get("actual") is not None for r in g) for g in fixtures.values()),
                groups=[metrics(g) for g in report["groups"]], recent_cases=cases,
                cases_limited=len(rows)>80, scope="REGULATION_ONLY",
                chronological_bias_trial=chronological_bias_trial(rows),
                causal_probability_trial=probability_trial(rows),
                future_score_candidates=future_score_candidates(rows,now))


def collect(root):
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    from hybrid_engine.europe_live import EuropeanService
    from hybrid_engine.europe_reports import EuropeanReports
    from hybrid_engine.device_verification import read_journal
    now = int(time.time())
    out = dict(schema="ZEYNAL_AUTO_AUDIT_V1", scope="LOCAL_ARCHIVE_NOT_INDEPENDENT_ATTESTATION",
               observed_at_utc=now, provider_calls=0, forecast_writes=0, automatic_promotion=False,
               leagues={}, missing_checks=["RAW_SOURCE_REPLAY", "PLAYER_MINUTE_REPLAY",
                   "ROTATION_REPLAY", "OVERTIME_CONTRACT", "LIVE_PROCESS_IDENTITY",
                   "MARKET_COVERAGE", "INDEPENDENT_FINAL_VERIFICATION"])
    def denied(*a, **kw):
        raise RuntimeError("NETWORK_FORBIDDEN_IN_COLLECTOR")
    for code in LEAGUES:
        try:
            if code == "NBA":
                raw = RuntimeLedgerReports(root/"live-nba/nba-hybrid.sqlite").read(code)
            else:
                directory = root/"europe"/code.lower()
                if not directory.is_dir():
                    out["leagues"][code] = dict(status="ARCHIVE_NOT_PRESENT")
                    continue
                service = EuropeanService(code, directory, root/"europe/models", denied)
                raw = EuropeanReports(service).read(code)
            out["leagues"][code] = summarize(raw, now)
        except Exception:
            out["leagues"][code] = dict(status="LOCAL_READER_FAILED")
    try:
        t = read_journal(root/"telegram-delivery.sqlite", asof_utc=now)
        out["telegram"] = dict(events=number(t.get("events")),
            local_delivery_verified=t.get("actual_telegram_delivery_verified") is True,
            local_command_suite_verified=t.get("complete_command_suite_verified") is True,
            local_journal_inspected=t.get("status") == "LOCAL_JOURNAL_INSPECTED")
    except Exception:
        out["telegram"] = dict(local_journal_inspected=False)
    return out


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("REDIRECT_REFUSED")


class Vault:
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(NoRedirect())

    def call(self, method, suffix="", value=None):
        req = Request(API+suffix, data=None if value is None else encode(value),
                      headers={"Authorization": "Bearer "+self.token,
                               "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28",
                               "Content-Type": "application/json",
                               "User-Agent": "zeynal-audit-bridge"}, method=method)
        try:
            with self.opener.open(req, timeout=20) as response:
                body = response.read(MAX_BODY+1)
            if len(body)>MAX_BODY:
                raise ValueError("RESPONSE_LIMIT")
            return json.loads(body)
        except HTTPError as e:
            if e.code == 404 and method=="GET" and suffix.startswith("/contents/"):
                return None
            raise ValueError("VAULT_HTTP_"+str(e.code)) from None

    def private(self):
        r = self.call("GET")
        if r.get("full_name") != VAULT or r.get("private") is not True or r.get("visibility") != "private":
            raise ValueError("PRIVATE_VAULT_REQUIRED")
        if r.get("default_branch") != "main":
            raise ValueError("VAULT_MAIN_REQUIRED")

    def publish(self, report, instance):
        if instance not in ("userland", "fly"):
            raise ValueError("INSTANCE_REFUSED")
        self.private()
        suffix = "/contents/evidence/"+instance+"/latest.json"
        old = self.call("GET", suffix+"?ref=main")
        raw = encode(report)
        if len(raw)>MAX_BODY//2:
            raise ValueError("REPORT_SIZE_LIMIT")
        value = dict(message="Update sanitized runtime audit", branch="main",
                     content=base64.b64encode(raw).decode())
        if old is not None:
            if not re.fullmatch("[0-9a-f]{40}", old.get("sha","")):
                raise ValueError("VAULT_BLOB_PIN_REQUIRED")
            value["sha"] = old["sha"]
            previous = json.loads(base64.b64decode(old["content"], validate=False))
            if ({k:v for k,v in previous.items() if k!="observed_at_utc"} ==
                {k:v for k,v in report.items() if k!="observed_at_utc"} and
                0 <= report["observed_at_utc"]-previous["observed_at_utc"] < 21600):
                return "UNCHANGED"
        self.private()
        self.call("PUT", suffix, value)
        self.private()
        actual = self.call("GET", suffix+"?ref=main")
        if actual is None or base64.b64decode(actual["content"]) != raw:
            raise ValueError("VAULT_READBACK_MISMATCH")
        return "PUBLISHED_READBACK_MATCHED"


def read_token(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("TOKEN_SYMLINK_REFUSED")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("TOKEN_FILE_PERMISSIONS")
        token = f.read(513).strip()
    if not re.fullmatch(r"github_pat_[A-Za-z0-9_]{20,480}", token):
        raise ValueError("FINE_GRAINED_TOKEN_REQUIRED")
    return token


def save_local(report, directory):
    # Dedicated state directory, never the forecast archive.
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info=directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o077:
        raise ValueError("STATE_DIRECTORY_PERMISSIONS")
    raw=encode(report)
    if len(raw)>MAX_BODY//2:
        raise ValueError("REPORT_SIZE_LIMIT")
    fd,name=tempfile.mkstemp(prefix=".audit-",dir=directory)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
        os.replace(name,directory/"latest.json")
    finally:
        if os.path.exists(name): os.unlink(name)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-directory", type=Path, required=True)
    p.add_argument("--token-file", type=Path)
    p.add_argument("--state-directory", type=Path, default=Path.home()/".zeynal-audit-state")
    p.add_argument("--instance", choices=("userland","fly"), default="userland")
    p.add_argument("--interval", type=int, default=1800)
    p.add_argument("--once", action="store_true")
    p.add_argument("--collect-only", action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args()
    root = a.data_directory.resolve(strict=True)
    if not root.is_dir() or a.interval < 300:
        p.error("existing directory and interval >= 300 required")
    if a.collect_only:
        print(encode(collect(root)).decode())
        return
    if not a.token_file:
        a.token_file=Path.home()/".config/zeynal-audit/token"
    while True:
        try:
            # Bound resource use; child receives no token or inherited API credentials.
            env = {k:os.environ[k] for k in ("PATH","HOME","LANG","LC_ALL","PYTHONPATH")
                   if k in os.environ}
            env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1")
            child = subprocess.run([sys.executable,"-B","-m","hybrid_engine.auto_audit_bridge",
                "--data-directory",str(root),"--collect-only"], env=env, capture_output=True,
                timeout=240, check=True)
            if len(child.stdout)>MAX_BODY//2:
                raise ValueError("REPORT_SIZE_LIMIT")
            report=json.loads(child.stdout)
            # Separate timeout and failure domain: a slow native replay must
            # never prevent the baseline report from reaching the vault.
            try:
                deep = subprocess.run([sys.executable,"-B","-m","hybrid_engine.auto_audit_replay",
                    "--data-directory",str(root)], env=env, capture_output=True,
                    timeout=180, check=True)
                if len(deep.stdout)>MAX_BODY//4:
                    raise ValueError("DEEP_REPORT_SIZE_LIMIT")
                report["native_replay"]=json.loads(deep.stdout)
            except subprocess.TimeoutExpired:
                report["native_replay"]=dict(status="DEEP_REPLAY_TIMEOUT")
            except Exception:
                report["native_replay"]=dict(status="DEEP_REPLAY_FAILED")
            # Do not claim entire archives or other leagues verified from two
            # rotating NBA cases. Baseline missing_checks remains global.
            save_local(report,a.state_directory)
            if not a.token_file.exists():
                status="LOCAL_REPORT_SAVED_VAULT_NOT_AUTHORIZED"
            else:
                status=Vault(read_token(a.token_file)).publish(report,a.instance)
            print(time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),status,flush=True)
            if a.once:
                return
            time.sleep(a.interval)
        except Exception as exc:
            # Never emit arbitrary exception details, credentials or provider bodies.
            print("AUDIT_CYCLE_FAILED",type(exc).__name__,flush=True)
            if a.once:
                raise SystemExit(2)
            time.sleep(min(a.interval,300))


if __name__ == "__main__":
    main()
