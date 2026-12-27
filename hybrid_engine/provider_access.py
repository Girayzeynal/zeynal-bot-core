"""Credential-safe, bounded access to explicitly configured research providers.

Keys are sent only to fixed HTTPS origins in headers. This module never reads
Fly secrets, production .env files, or Telegram credentials. Provider documents
are additional observations, never edits to an issued forecast.
"""
import calendar
from copy import deepcopy
from datetime import datetime, timezone
import argparse
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from core.team_identity import digest

KEYS = {'THE_ODDS_API': ('ODDS_API_KEY', 'THE_ODDS_API_KEY'),
        'API_BASKETBALL': ('API_SPORTS_KEY', 'API_BASKETBALL_KEY')}
ORIGINS = {'THE_ODDS_API': 'https://api.the-odds-api.com',
           'API_BASKETBALL': 'https://v1.basketball.api-sports.io'}
HEADERS = {'THE_ODDS_API': 'x-api-key', 'API_BASKETBALL': 'x-apisports-key'}
MAX_BYTES = 2 * 1024 * 1024
# Documented The Odds API error codes that explain an authentication/quota failure.
# Only these fixed names are kept from an error body; native text is never returned.
PROVIDER_ERROR_CODES = frozenset({'MISSING_KEY', 'INVALID_KEY', 'DEACTIVATED_KEY',
                                  'EXCEEDED_FREQ_LIMIT', 'OUT_OF_USAGE_CREDITS'})
QUOTA_HEADERS = ('x-requests-remaining', 'x-requests-used', 'x-requests-last',
                 'x-ratelimit-requests-remaining', 'x-ratelimit-requests-limit')
PRIVATE_FILE = '.zeynal-test-providers.env'
# A configured fallback key may replace the primary only when the provider says the primary
# itself is unusable. Never for spent credits or rate limits: that would move the free quota to
# a second key (API-Sports' terms forbid multiple accounts for the free limit; The Odds API
# reserves the right to cut access for abuse). A 401 without one of these documented codes
# does not qualify either.
FALLBACK_ALLOWED_CODES = frozenset({'INVALID_KEY', 'DEACTIVATED_KEY'})
# The Odds API charges markets x regions credits for odds; sports and events lists are free.
# The free plan's monthly credits are spread over the days left in the UTC month (the plan
# resets on the 1st), so a busy day cannot spend the rest of the month. The share is kept in
# memory: after a restart the first odds response's x-requests-remaining header tells the
# true balance again. A blocked call is answered locally as LOCAL_DAILY_REQUEST_BUDGET with
# provider_error_code LOCAL_DAILY_CREDIT_SHARE, so the record tells it from the request cap.
LOCAL_BUDGET_CODES = frozenset({'LOCAL_DAILY_CREDIT_SHARE'})
ODDS_CREDIT_PATH = re.compile(r'/v4/sports/[^/]+/(?:events/[^/]+/)?odds/?')


def credentials(env=None, path=None):
    """Optional private allowlist file; parse literals, never source shell code."""
    values = dict(os.environ if env is None else env)
    path = Path.home()/PRIVATE_FILE if path is None else Path(path)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077 or info.st_size > 8192):
            raise ValueError('PRIVATE_PROVIDER_FILE_OWNER_MODE_OR_SIZE')
        allowed = {name for names in KEYS.values() for name in names}
        # Open without following links and recheck the opened inode, including
        # mode/owner, so a replacement between lstat and read cannot be used.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_ino != info.st_ino or opened.st_dev != info.st_dev or
                    opened.st_uid != os.getuid() or opened.st_mode & 0o077 or
                    not stat.S_ISREG(opened.st_mode) or opened.st_size > 8192):
                raise ValueError('PRIVATE_PROVIDER_FILE_CHANGED')
            body = stream.read(8193)
            if len(body) > 8192:
                raise ValueError('PRIVATE_PROVIDER_FILE_SIZE')
        for line in body.splitlines():
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            name, sep, value = line.partition('=')
            if not sep or name.strip() not in allowed:
                raise ValueError('PRIVATE_PROVIDER_FILE_ALLOWLIST')
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if not value or len(value) > 512 or any(ord(c) < 33 for c in value):
                raise ValueError('INVALID_PRIVATE_PROVIDER_VALUE')
            if not values.get(name.strip()):
                values[name.strip()] = value
    result = {}
    for provider, names in KEYS.items():
        options = {values[n].strip() for n in names if values.get(n, '').strip()}
        if len(options) > 1:
            raise ValueError('CONFLICTING_PROVIDER_KEY_ALIASES')
        if options:
            result[provider] = options.pop()
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_document(provider, url, key, *, timeout):
    """No secret in URLs, logs, exception strings or returned HTTP bodies."""
    if provider not in ORIGINS or not url.startswith(ORIGINS[provider]+'/'):
        return dict(status='PROVIDER_ORIGIN_REFUSED')
    uri = urlsplit(url)
    if uri.username or uri.password or uri.fragment or 'apikey' in uri.query.lower():
        return dict(status='PROVIDER_URL_REFUSED')
    observed = int(time.time())
    try:
        request = Request(url, headers={HEADERS[provider]: key, 'Accept': 'application/json',
                                       'User-Agent': 'ZEYNAL-Isolated-Research/1'})
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES+1)
            if len(raw) > MAX_BYTES:
                return dict(status='PROVIDER_RESPONSE_SIZE_LIMIT')
            document = json.loads(raw, parse_constant=lambda _: None)
            # Some services echo authentication parameters even on HTTP 200.
            # Do not persist a response containing this process's credential.
            if key and key.encode() in raw:
                return dict(status='PROVIDER_SECRET_ECHO_REFUSED')
            quota = _quota_headers(response.headers)
            return dict(status='DOCUMENT_RECEIVED', http_status=response.status,
                        source_url=url, provider=provider, observed_at_utc=observed,
                        ingested_at_utc=int(time.time()), document=document,
                        document_sha256=digest(document), quota=quota)
    except HTTPError as exc:
        status = ('AUTHENTICATION_FAILED' if exc.code == 401 else
                  'ACCESS_OR_PLAN_DENIED' if exc.code == 403 else
                  'RATE_LIMITED' if exc.code == 429 else
                  'ENDPOINT_OR_COVERAGE_UNAVAILABLE' if exc.code == 404 else
                  'PROVIDER_HTTP_ERROR')
        retry = exc.headers.get('Retry-After', '') if exc.headers is not None else ''
        quota = _quota_headers(exc.headers)
        code = _provider_error_code(exc, key)
        exc.close()
        result = dict(status=status, http_status=exc.code,
                      retry_after_seconds=min(3600, int(retry)) if retry.isdigit() else 300)
        if quota:
            result['quota'] = quota
        if code:
            result['provider_error_code'] = code
        return result
    except Exception:
        return dict(status='PROVIDER_NETWORK_OR_RESPONSE_ERROR')


def _quota_headers(headers):
    quota = {}
    if headers is None:
        return quota
    for header in QUOTA_HEADERS:
        value = headers.get(header)
        if isinstance(value, str) and value.isdigit():
            quota[header] = int(value)
    return quota


def _provider_error_code(exc, key):
    """Fixed documented code from a bounded error body; nothing else is kept."""
    try:
        raw = exc.read(8193)
    except Exception:
        return None
    if not raw or len(raw) > 8192 or (key and key.encode() in raw):
        return None
    try:
        body = json.loads(raw, parse_constant=lambda _: None)
    except (ValueError, UnicodeDecodeError):
        return None
    code = body.get('error_code') if isinstance(body, dict) else None
    return code if code in PROVIDER_ERROR_CODES else None


def _next_utc_day(now):
    return (now//86400+1)*86400


def odds_credit_cost(provider, path, params):
    """Credits an Odds API request would cost (markets x regions); 0 for free endpoints."""
    if provider != 'THE_ODDS_API' or not ODDS_CREDIT_PATH.fullmatch(path):
        return 0
    params = params or {}
    markets = [m for m in str(params.get('markets', 'h2h')).split(',') if m.strip()]
    regions = [r for r in str(params.get('regions', '')).split(',') if r.strip()]
    return max(1, len(markets))*max(1, len(regions))


def days_left_in_utc_month(now):
    day = datetime.fromtimestamp(now, timezone.utc)
    return calendar.monthrange(day.year, day.month)[1]-day.day+1


class ProviderAccess:
    """Per-process quota budget, positive cache, and failure cooldown; no retries."""
    def __init__(self, keys, *, fallback_keys=None, getter=get_document, clock=time.time, max_calls=24):
        self._keys = dict(keys)
        self._fallback_keys = dict(fallback_keys or {})
        self._fallback_attempted = set()
        self.getter = getter
        self.clock = clock
        self.max_calls = max_calls
        self.cache = {}
        self.cooldown = {}
        self.remaining = {}
        # When a provider reports zero credits, stop calling it until the next UTC
        # day; then one call re-checks it (monthly reset dates are not assumed).
        self.quota_recheck_at = {}
        self.quota_reason = {}
        self.calls = {}
        # provider -> [UTC day, credits remaining at the day's first odds request, credits spent]
        self.credit_day = {}
        self.lock = threading.Lock()

    def __repr__(self):
        return '<ProviderAccess credentials=REDACTED>'

    def configuration(self):
        return {p: ('CONFIGURED_NOT_TESTED' if self._keys.get(p) else 'KEY_NOT_AVAILABLE_IN_TEST_PROCESS')
                for p in KEYS}

    def runtime_status(self):
        """Credential-free diagnostics; never probes a provider or raises quota."""
        now=int(self.clock())
        with self.lock:
            return {p:dict(configuration=state,local_calls_today=self.calls.get((p,now//86400),0),
                local_daily_limit=self.max_calls,local_counter_resets_at_utc=(now//86400+1)*86400,
                provider_reported_remaining=self.remaining.get(p),cooldown_until_utc=self.cooldown.get(p),
                quota_recheck_at_utc=self.quota_recheck_at.get(p),quota_reason=self.quota_reason.get(p),
                **self._credit_status(p,now))
                for p,state in self.configuration().items()}

    def _credit_status(self, provider, now):
        share = self._daily_credit_share(provider, now, create=False)
        return {} if share is None else dict(daily_credit_share=share[0], credits_spent_today=share[1])

    def _daily_credit_share(self, provider, now, *, create=True):
        """(share, spent) for today, or None while the balance is unknown."""
        state = self.credit_day.get(provider)
        if not state or state[0] != now//86400:
            remaining = self.remaining.get(provider)
            if remaining is None or not create:
                return None
            state = self.credit_day[provider] = [now//86400, remaining, 0]
        return -(-state[1]//days_left_in_utc_month(now)), state[2]

    def get(self, provider, path, params=None, *, ttl=120, deadline=None):
        """_get, plus one row in the request-scoped provider call log (diagnostic only)."""
        marker = self.__dict__.setdefault('_outcome', threading.local())
        marker.value = ['NOT_REQUESTED', 0, None]
        result = self._get(provider, path, params, ttl=ttl, deadline=deadline)
        from hybrid_engine.provider_call_log import record_call
        record_call(provider, path, marker.value[0], marker.value[1], result, cache_age_seconds=marker.value[2])
        return result

    def _mark(self, outcome, sent=0, age=None):
        marker = self.__dict__.get('_outcome')
        if marker is not None and getattr(marker, 'value', None) is not None:
            marker.value[0] = outcome
            marker.value[1] += sent
            if age is not None:
                marker.value[2] = age

    def _get(self, provider, path, params=None, *, ttl=120, deadline=None):
        if provider not in ORIGINS or not path.startswith('/') or '..' in path or '?' in path or '#' in path:
            return dict(status='PROVIDER_PATH_REFUSED')
        if not self._keys.get(provider):
            return dict(status='KEY_NOT_AVAILABLE_IN_TEST_PROCESS')
        if params and any(n.lower() in ('apikey','api_key','key','token') for n in params):
            return dict(status='CREDENTIAL_QUERY_FORBIDDEN')
        url = ORIGINS[provider]+path+('?' + urlencode(params) if params else '')
        now = int(self.clock())
        with self.lock:
            old = self.cache.get(url)
            if old and 0 <= now-old['observed_at_utc'] <= ttl:
                # A cache hit must not alter the source receipt or its hash.
                self._mark('CACHE_HIT', age=now-old['observed_at_utc'])
                return deepcopy(old)
            if now < self.cooldown.get(provider, 0):
                return dict(status='PROVIDER_COOLDOWN', retry_after_seconds=self.cooldown[provider]-now)
            if self.remaining.get(provider, 1) <= 0:
                if now < self.quota_recheck_at.get(provider, now+1):
                    blocked = dict(status='PROVIDER_QUOTA_EXHAUSTED')
                    if self.quota_reason.get(provider):
                        blocked['provider_error_code'] = self.quota_reason[provider]
                    if provider in self.quota_recheck_at:
                        blocked['quota_recheck_at_utc'] = self.quota_recheck_at[provider]
                    return blocked
                self.remaining.pop(provider, None)
                self.quota_recheck_at.pop(provider, None)
                self.quota_reason.pop(provider, None)
            budget_key = (provider, now//86400)
            if self.calls.get(budget_key, 0) >= self.max_calls:
                return dict(status='LOCAL_DAILY_REQUEST_BUDGET')
            cost = odds_credit_cost(provider, path, params)
            share = self._daily_credit_share(provider, now) if cost else None
            if share is not None and share[1]+cost > share[0]:
                return dict(status='LOCAL_DAILY_REQUEST_BUDGET', provider_error_code='LOCAL_DAILY_CREDIT_SHARE',
                            daily_credit_share=share[0], credits_spent_today=share[1], credit_cost=cost,
                            resets_at_utc=_next_utc_day(now))
            timeout = min(3., deadline-self.clock()) if deadline is not None else 3.
            if timeout <= .05:
                return dict(status='PROVIDER_TIME_BUDGET')
            self.calls = {k: v for k, v in self.calls.items() if k[1] == now//86400}
            self.calls[budget_key] = self.calls.get(budget_key, 0)+1
            self._mark('REQUESTED', 1)
            try:
                result = self.getter(provider, url, self._keys[provider], timeout=timeout)
            except Exception:
                result = dict(status='PROVIDER_NETWORK_OR_RESPONSE_ERROR')
            if result.get('status') == 'AUTHENTICATION_FAILED':
                fallback = self._fallback_keys.get(provider)
                if not fallback:
                    result['auth_fallback_status'] = 'NO_APPROVED_FALLBACK_CONFIGURED'
                elif result.get('provider_error_code') not in FALLBACK_ALLOWED_CODES:
                    result['auth_fallback_status'] = ('FALLBACK_NOT_ALLOWED_FOR_' +
                                                      (result.get('provider_error_code') or 'UNDOCUMENTED_401'))
                elif fallback == self._keys[provider]:
                    result['auth_fallback_status'] = 'FALLBACK_KEY_EQUALS_PRIMARY'
                elif provider in self._fallback_attempted:
                    result['auth_fallback_status'] = 'APPROVED_FALLBACK_ALREADY_ATTEMPTED'
                elif deadline is not None and deadline-self.clock() <= .05:
                    result['auth_fallback_status'] = 'FALLBACK_BLOCKED_TIME_BUDGET'
                elif self.calls.get(budget_key, 0) >= self.max_calls:
                    result['auth_fallback_status'] = 'FALLBACK_BLOCKED_DAILY_REQUEST_BUDGET'
                else:
                    self._fallback_attempted.add(provider)
                    self.calls[budget_key] = self.calls.get(budget_key, 0)+1
                    self._mark('REQUESTED', 1)
                    fallback_timeout = min(3., deadline-self.clock()) if deadline is not None else 3.
                    try:
                        fallback_result = self.getter(provider, url, fallback, timeout=fallback_timeout)
                    except Exception:
                        fallback_result = dict(status='PROVIDER_NETWORK_OR_RESPONSE_ERROR')
                    result = fallback_result
                    result['auth_fallback_status'] = ('APPROVED_FALLBACK_ACCEPTED' if fallback_result.get('status') == 'DOCUMENT_RECEIVED' else 'APPROVED_FALLBACK_REJECTED_'+str(fallback_result.get('status') or 'UNKNOWN'))
                    if fallback_result.get('status') == 'DOCUMENT_RECEIVED':
                        self._keys[provider] = fallback
            if result.get('status') == 'DOCUMENT_RECEIVED':
                if (result.get('source_url') != url or result.get('provider') != provider or
                        result.get('document_sha256') != digest(result.get('document')) or
                        type(result.get('observed_at_utc')) is not int or
                        type(result.get('ingested_at_utc')) is not int or
                        not 0 < result['observed_at_utc'] <= result['ingested_at_utc'] <= int(self.clock())):
                    return dict(status='PROVIDER_RECEIPT_INVALID')
                for name in ('x-requests-remaining','x-ratelimit-requests-remaining'):
                    if name in result.get('quota', {}):
                        self.remaining[provider] = result['quota'][name]
                if cost and provider in self.remaining:
                    # Only a balance the provider reported is shared out; without one there is
                    # no share to keep (never an assumed balance).
                    used = result.get('quota', {}).get('x-requests-last', cost)
                    state = self.credit_day.get(provider)
                    if not state or state[0] != now//86400:
                        # The balance was unknown before this call: today's start is what was
                        # left plus what this call used.
                        state = self.credit_day[provider] = [now//86400, self.remaining[provider]+used, 0]
                    state[2] += used
                if self.remaining.get(provider, 1) <= 0:
                    self.quota_recheck_at[provider] = _next_utc_day(now)
                    self.quota_reason[provider] = 'PROVIDER_REPORTED_ZERO_REMAINING'
                if len(self.cache) >= 12:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[url] = deepcopy(result)
            else:
                self.cooldown[provider] = now+min(3600, max(30, result.get('retry_after_seconds', 60)))
                quota = result.get('quota') or {}
                zero = any(quota.get(n) == 0 for n in ('x-requests-remaining','x-ratelimit-requests-remaining'))
                if result.get('provider_error_code') == 'OUT_OF_USAGE_CREDITS' or zero:
                    self.remaining[provider] = 0
                    self.quota_recheck_at[provider] = _next_utc_day(now)
                    self.quota_reason[provider] = result.get('provider_error_code') or 'PROVIDER_REPORTED_ZERO_REMAINING'
            return result


# One process-wide access object: every ProductionMarkets/ProviderBridge instance
# shares its quota counters, positive cache, and provider cooldown lock.
_shared_access_lock = threading.Lock()
_shared_access = None


def fallback_credentials(env=None):
    values = os.environ if env is None else env
    options = {values.get(name, '').strip() for name in ('ODDS_API_FALLBACK_KEY', 'THE_ODDS_API_FALLBACK_KEY') if values.get(name, '').strip()}
    if len(options) > 1:
        raise ValueError('CONFLICTING_PROVIDER_FALLBACK_KEY_ALIASES')
    return {'THE_ODDS_API': options.pop()} if options else {}


def shared_provider_access():
    """Return the process singleton; credentials are resolved only once."""
    global _shared_access
    with _shared_access_lock:
        if _shared_access is None:
            _shared_access = ProviderAccess(credentials(), fallback_keys=fallback_credentials())
        return _shared_access


def _reset_shared_provider_access_for_tests():
    """Test-only reset; production code must never rotate the shared budget."""
    global _shared_access
    with _shared_access_lock:
        _shared_access = None


def preflight(*, check=False):
    access = ProviderAccess(credentials())
    states = access.configuration()
    calls = 0
    if check:
        for provider, endpoint in [('THE_ODDS_API', '/v4/sports/'), ('API_BASKETBALL', '/status')]:
            if states[provider] != 'CONFIGURED_NOT_TESTED':
                continue
            result = access.get(provider, endpoint)
            calls += 1
            state = result['status']
            if state == 'DOCUMENT_RECEIVED':
                doc = result['document']
                if provider == 'THE_ODDS_API':
                    state = 'AUTHENTICATED_SPORTS_CATALOG_RECEIVED' if isinstance(doc, list) else 'INVALID_PROVIDER_SCHEMA'
                else:
                    state = ('AUTHENTICATED_ACCOUNT_STATUS_RECEIVED' if isinstance(doc, dict) and
                             not doc.get('errors') and isinstance(doc.get('response'), dict) and doc['response']
                             else 'PROVIDER_REPORTED_ERROR')
            states[provider] = state
    print(json.dumps(dict(providers=states, api_requests_made=calls,
                          production_changed=False, actual_telegram_delivery_verified=False)))


if __name__ == '__main__':
    try:
        parser = argparse.ArgumentParser(description='Safe isolated provider diagnostics; no secret values are printed.')
        parser.add_argument('--check', action='store_true', help='Query sports catalogue/account status only.')
        preflight(check=parser.parse_args().check)
    except Exception:
        print(json.dumps(dict(status='PRIVATE_PROVIDER_CONFIGURATION_ERROR', api_requests_made=0)))
        raise SystemExit(2)
