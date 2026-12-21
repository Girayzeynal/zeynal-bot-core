"""Bounded transport retry for prematch NBA history only."""
import time


def _is_nba_history_url(url):
    return (isinstance(url,str)
        and url.startswith("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/")
        and (("/teams/" in url and "/schedule?" in url) or "/summary?event=" in url))


def fetch_nba_history_with_retry(fetcher, provider, url):
    result=fetcher(provider,url)
    if provider=="ESPN" and _is_nba_history_url(url) and isinstance(result,dict) and result.get("status")=="SOURCE_NETWORK_ERROR":
        time.sleep(0.2)
        result=fetcher(provider,url)
    return result


def wrap_prematch_history_transport(service):
    original=service.transport
    def transport(provider,url):
        return fetch_nba_history_with_retry(original,provider,url)
    service.transport=transport
    return service
