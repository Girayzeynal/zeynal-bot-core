"""Bounded transport retry for prematch NBA history only."""
import time


def fetch_nba_history_with_retry(fetcher, provider, url):
    """Retry one transient ESPN schedule/summary transport failure once."""
    result = fetcher(provider, url)
    is_history_url = (
        isinstance(url, str)
        and url.startswith("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/")
        and ("/teams/" in url and "/schedule?" in url or "/summary?event=" in url)
    )
    if provider == "ESPN" and is_history_url and isinstance(result, dict) and result.get("status") == "SOURCE_NETWORK_ERROR":
        time.sleep(0.2)
        result = fetcher(provider, url)
    return result
