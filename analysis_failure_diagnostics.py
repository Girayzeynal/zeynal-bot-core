"""Request-scoped, non-invasive diagnostics for failed ESPN transports."""
from contextvars import ContextVar
import re

_active_failures=ContextVar("zeynal_analysis_transport_failures",default=None)


def begin_analysis_diagnostics():
    return _active_failures.set([])


def finish_analysis_diagnostics(token):
    rows=_active_failures.get()
    _active_failures.reset(token)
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


def capture_failure(provider,url,receipt):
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
    rows.append(item)


def wrap_transport(fetcher):
    def observed(provider,url):
        try:
            receipt=fetcher(provider,url)
        except Exception as exc:
            capture_failure(provider,url,{"status":"SOURCE_TRANSPORT_EXCEPTION",
                "transport_error_type":type(exc).__name__})
            raise
        capture_failure(provider,url,receipt)
        return receipt
    return observed


def render_failure(item):
    if not isinstance(item,dict) or item.get("provider")!="ESPN":
        return None
    stage=item.get("stage")
    code=item.get("error_code")
    if type(stage) is not str or type(code) is not str:
        return None
    parts=[stage,code]
    if type(item.get("http_status")) is int:
        parts.append("HTTP "+str(item["http_status"]))
    error_type=_safe_error_type(item.get("transport_error_type"))
    if error_type:
        parts.append(error_type)
    return " | ".join(parts)
