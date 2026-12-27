"""Request-scoped, non-invasive diagnostics for failed ESPN transports.

Inside an /analyze scope the wrapped transport also retries a transient failure once:
a network error or timeout (SOURCE_NETWORK_ERROR, SOURCE_TOTAL_TIMEOUT) or HTTP 502/503/504.
Never 401/403/429/404, an invalid or oversized body, or an exception; never outside a scope.
At most once per request and MAX_RETRIES_PER_ANALYSIS per analysis, and not after
RETRY_WINDOW_SECONDS from the scope start: every receipt counts toward the 300 s freshness
limit (verified_analysis, LiveAnalysisLedger.commit). 120 s = 300 - 60 (a cached participant
snapshot, providers/season_participants.CACHE_SECONDS) - 15 (one request's total limit) - 34
(longest measured last-receipt-to-write, /sure_olcumu) - about 70 s of margin.

A received ESPN or EuroLeague document is also checked against its shadow schema contract
(source_schema_contract). A missing or wrongly typed required field adds one SCHEMA_DRIFT
row naming the source, the contract and the field; the receipt is returned unchanged and
the analysis is never stopped by it.
"""
from contextvars import ContextVar
import random
import re
import threading
import time

from source_schema_contract import schema_drift

_active_failures=ContextVar("zeynal_analysis_transport_failures",default=None)
_active_scope=ContextVar("zeynal_analysis_transport_scope",default=None)
RETRY_WINDOW_SECONDS=120
MAX_RETRIES_PER_ANALYSIS=3
RETRYABLE_STATUSES=frozenset({"SOURCE_NETWORK_ERROR","SOURCE_TOTAL_TIMEOUT"})
RETRYABLE_HTTP_STATUSES=frozenset({502,503,504})
RETRY_PAUSE_SECONDS=(0.25,1.0)
RETRY_LABELS={"RETRIED":"yeniden denendi",
    "SKIPPED_TIME_WINDOW":f"yeniden denenmedi: analizin ilk {RETRY_WINDOW_SECONDS} sn'si geçti",
    "SKIPPED_RETRY_BUDGET":f"yeniden denenmedi: analiz başına {MAX_RETRIES_PER_ANALYSIS} deneme doldu"}


def begin_analysis_diagnostics():
    return (_active_failures.set([]),
            _active_scope.set(dict(started=time.monotonic(),retries=0,lock=threading.Lock())))


def finish_analysis_diagnostics(token):
    rows=_active_failures.get()
    failures_token,scope_token=token if isinstance(token,tuple) else (token,None)
    _active_failures.reset(failures_token)
    if scope_token is not None:
        _active_scope.reset(scope_token)
    return list(rows or [])


def _stage(url):
    if type(url) is not str:
        return "ESPN_OTHER"
    if "/apis/site/v2/sports/basketball/nba/scoreboard?" in url:
        return "FIXTURE_LOOKUP"
    if "/apis/site/v2/sports/basketball/nba/teams/" in url and "/schedule?" in url:
        return "TEAM_SCHEDULE"
    if "/apis/site/v2/sports/basketball/nba/summary?" in url:
        return "GAME_SUMMARY"
    return "ESPN_OTHER"


def _safe_error_type(value):
    return value if type(value) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}",value) else None


def retryable(receipt):
    if not isinstance(receipt,dict):
        return False
    status=receipt.get("status")
    return status in RETRYABLE_STATUSES or (
        status=="SOURCE_HTTP_ERROR" and receipt.get("http_status") in RETRYABLE_HTTP_STATUSES)


def _retry_decision():
    """RETRIED (and counted), a SKIPPED_* reason, or None outside an /analyze scope."""
    scope=_active_scope.get()
    if scope is None:
        return None
    if time.monotonic()-scope["started"]>RETRY_WINDOW_SECONDS:
        return "SKIPPED_TIME_WINDOW"
    with scope["lock"]:
        if scope["retries"]>=MAX_RETRIES_PER_ANALYSIS:
            return "SKIPPED_RETRY_BUDGET"
        scope["retries"]+=1
    return "RETRIED"


def capture_failure(provider,url,receipt,retry=None):
    rows=_active_failures.get()
    if rows is None or provider!="ESPN" or not isinstance(receipt,dict):
        return
    status=receipt.get("status")
    if status=="DOCUMENT_RECEIVED":
        return
    if type(status) is not str or not re.fullmatch(r"[A-Z0-9_]{1,80}",status):
        status="SOURCE_RECEIPT_INVALID"
    item={"provider":"ESPN","stage":_stage(url),"error_code":status}
    error_type=_safe_error_type(receipt.get("transport_error_type"))
    if error_type:
        item["transport_error_type"]=error_type
    http_status=receipt.get("http_status")
    if type(http_status) is int and 100<=http_status<=599:
        item["http_status"]=http_status
    if retry in RETRY_LABELS:
        item["retry"]=retry
    rows.append(item)


def capture_schema_drift(provider,url,receipt):
    rows=_active_failures.get()
    if rows is None:
        return
    found=schema_drift(provider,url,receipt)
    if found is None:
        return
    rows.append({"provider":provider,"stage":_stage(url) if provider=="ESPN" else found["contract"],
                 "error_code":"SCHEMA_DRIFT","schema_contract":found["contract"],
                 "schema_path":found["path"],"schema_failures":found["count"]})


def wrap_transport(fetcher):
    def call(provider,url,retry=None):
        try:
            return fetcher(provider,url)
        except Exception as exc:
            capture_failure(provider,url,{"status":"SOURCE_TRANSPORT_EXCEPTION",
                "transport_error_type":type(exc).__name__},retry)
            raise

    def observed(provider,url):
        receipt=call(provider,url)
        decision=_retry_decision() if retryable(receipt) else None
        if decision=="RETRIED":
            time.sleep(random.uniform(*RETRY_PAUSE_SECONDS))
            receipt=call(provider,url,decision)
        capture_failure(provider,url,receipt,decision)
        capture_schema_drift(provider,url,receipt)
        # Read-only copy of completed ESPN games for the second-source shadow comparison.
        from hybrid_engine.second_source_shadow import capture as capture_second_source_inputs
        capture_second_source_inputs(provider,url,receipt)
        return receipt
    return observed


_SCHEMA_PROVIDERS=("ESPN","EUROLEAGUE_LIVE")


def _render_schema_drift(item):
    contract,path,count=item.get("schema_contract"),item.get("schema_path"),item.get("schema_failures")
    if (type(contract) is not str or not re.fullmatch(r"[A-Z_]{1,40}",contract) or
            type(path) is not str or not re.fullmatch(r"[A-Za-z0-9_$.\[\]()]{1,160}",path)):
        return None
    parts=([] if item["provider"]=="ESPN" else [item["provider"]])+[item["stage"],"SCHEMA_DRIFT",
           "sözleşme "+contract,"alan "+path]
    if type(count) is int and count>1:
        parts.append(f"toplam {count} alan")
    return " | ".join(parts)


def diagnostic_label(item):
    """The reply prefix: ESPN rows keep their established label."""
    provider=item.get("provider") if isinstance(item,dict) else None
    return "ESPN tanısı" if provider=="ESPN" else "Kaynak tanısı"


def render_failure(item):
    if not isinstance(item,dict):
        return None
    stage=item.get("stage")
    code=item.get("error_code")
    if type(stage) is not str or type(code) is not str:
        return None
    if code=="SCHEMA_DRIFT" and item.get("provider") in _SCHEMA_PROVIDERS:
        return _render_schema_drift(item)
    if item.get("provider")!="ESPN":
        return None
    parts=[stage,code]
    if type(item.get("http_status")) is int:
        parts.append("HTTP "+str(item["http_status"]))
    error_type=_safe_error_type(item.get("transport_error_type"))
    if error_type:
        parts.append(error_type)
    if item.get("retry") in RETRY_LABELS:
        parts.append(RETRY_LABELS[item["retry"]])
    return " | ".join(parts)
