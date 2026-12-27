"""Request-scoped log of market-provider calls inside one /analyze (diagnostic only).

ProviderAccess.get records every call it answers (served from its cache, sent to the
provider, or refused locally before any request), and ProviderBridge records each
provider's final status. render_api_basketball turns that into one reply line so it is
visible whether API-Basketball returned data, matched the fixture and what the analysis
spent. Nothing here feeds a forecast, a market decision or a sealed record; outside an
/analyze scope every call is a no-op.
"""
from contextvars import ContextVar
import re

_state = ContextVar('zeynal_provider_call_log', default=None)

OUTCOMES = ('CACHE_HIT', 'REQUESTED', 'NOT_REQUESTED')
_CODE = re.compile(r'[A-Z0-9_]{1,80}')
_PATH = re.compile(r'/[a-z]{1,24}')
_PROVIDER = re.compile(r'[A-Z_]{1,40}')
MAX_CALLS = 16

# What provider_bridge.matches requires before PREMATCH_FIXTURE_CROSSCHECKED: exactly one
# candidate, the API-Sports league id, the same tip-off second, home and away in order and
# status NS. Teams are bound by name (NBA) or the official club catalog (Europe), never by a
# cross-provider team id; the season field is checked only before the statistics requests.
TEAM_BASIS = {'NORMALIZED_TEAM_NAME': 'ev/deplasman takım adı (takım kimliği eşlenmedi)',
              'OFFICIAL_CLUB_CATALOG': 'ev/deplasman resmî kulüp kataloğu'}
FIXTURE_MATCH = {
    'PREMATCH_FIXTURE_CROSSCHECKED': 'EŞLEŞTİ',
    'EXACT_FIXTURE_MATCH_REQUIRED': 'EŞLEŞMEDİ',
    'PROVIDER_FIXTURE_NOT_VERIFIED_PREMATCH': 'MAÇ BAŞLAMAMIŞ OLARAK DOĞRULANMADI',
    'TIPOFF_REACHED_DURING_PROVIDER_REVIEW': 'MAÇ BAŞLADI',
}
OUTCOME_LABELS = {'CACHE_HIT': 'ÖNBELLEK', 'REQUESTED': 'İSTEK', 'NOT_REQUESTED': 'İSTEK YOK'}


def begin():
    return _state.set(dict(calls=[], sources={}))


def finish(token):
    state = _state.get()
    _state.reset(token)
    return state or dict(calls=[], sources={})


def _code(value):
    return value if type(value) is str and _CODE.fullmatch(value) else None


def _int(value, low=0, high=10**7):
    return value if type(value) is int and low <= value <= high else None


def record_call(provider, path, outcome, requests_sent, result, *, cache_age_seconds=None):
    state = _state.get()
    if state is None or len(state['calls']) >= MAX_CALLS:
        return
    if type(provider) is not str or not _PROVIDER.fullmatch(provider) or outcome not in OUTCOMES:
        return
    result = result if isinstance(result, dict) else {}
    document = result.get('document')
    row = dict(provider=provider, path=path if type(path) is str and _PATH.fullmatch(path) else '?',
               outcome=outcome, requests_sent=_int(requests_sent, 0, 9) or 0,
               status=_code(result.get('status')) or 'UNKNOWN')
    http = _int(result.get('http_status'), 100, 599)
    if http is not None:
        row['http_status'] = http
    if outcome == 'CACHE_HIT' and _int(cache_age_seconds, 0, 86400) is not None:
        row['cache_age_seconds'] = cache_age_seconds
    if result.get('status') == 'DOCUMENT_RECEIVED' and isinstance(document, dict):
        row['results'] = _int(document.get('results'))
        # API-Sports answers plan and season problems with HTTP 200 and a non-empty "errors".
        row['provider_errors'] = bool(document.get('errors'))
    remaining = _int((result.get('quota') or {}).get('x-ratelimit-requests-remaining'))
    if remaining is not None:
        row['provider_remaining'] = remaining
    state['calls'].append(row)


def record_source(provider, result, *, team_basis=None):
    state = _state.get()
    if state is None or type(provider) is not str or not _PROVIDER.fullmatch(provider):
        return
    result = result if isinstance(result, dict) else {}
    row = dict(status=_code(result.get('status')) or 'UNKNOWN')
    codes = [c for c in (result.get('error_codes') or []) if _code(c)][:2]
    if codes:
        row['error_codes'] = codes
    if _int(result.get('matching_events')) is not None:
        row['matching_events'] = result['matching_events']
    if result.get('coverage_cache'):
        row['reused_restriction'] = True
    if team_basis in TEAM_BASIS:
        row['team_basis'] = team_basis
    statistics = result.get('statistics')
    if isinstance(statistics, list) and statistics:
        # provider_bridge compares the game's season with the requested one before statistics.
        row['season_field'] = not any(isinstance(s, dict) and s.get('status') == 'STATISTICS_SEASON_NOT_VERIFIED'
                                      for s in statistics)
    state['sources'][provider] = row


def render_api_basketball(state):
    """One reply line, or None when this request never reached the API-Basketball step."""
    if not isinstance(state, dict):
        return None
    calls = [c for c in state.get('calls') or [] if c.get('provider') == 'API_BASKETBALL']
    source = (state.get('sources') or {}).get('API_BASKETBALL')
    if not calls and not source:
        return None
    parts = []
    if source:
        status = source['status']
        text = 'kaynak durumu ' + status
        if source.get('error_codes'):
            text += ' (' + ', '.join(source['error_codes']) + ')'
        parts.append(text)
        match = FIXTURE_MATCH.get(status, 'SORGULANAMADI')
        if status == 'EXACT_FIXTURE_MATCH_REQUIRED' and 'matching_events' in source:
            match += f" ({source['matching_events']} aday)"
        if status == 'PREMATCH_FIXTURE_CROSSCHECKED':
            basis = ['tek aday', 'lig no birebir', 'başlama saati birebir',
                     TEAM_BASIS.get(source.get('team_basis'), 'ev/deplasman takım eşleşmesi'), 'durum NS']
            match += ' (dayanak: ' + ', '.join(basis) + ')'
        parts.append('maç eşleşmesi ' + match)
        # Not part of the fixture match: the season check runs only before the statistics requests.
        parts.append('istatistik sezon kontrolü ' + ('DOĞRULANDI' if source.get('season_field') is True
                                                      else 'DOĞRULANMADI'))
        if source.get('reused_restriction'):
            parts.append('son 1 saatteki plan/sezon kısıtı yeniden kullanıldı')
    for call in calls:
        text = call['path'] + ' ' + OUTCOME_LABELS[call['outcome']]
        if 'cache_age_seconds' in call:
            text += f" (yaş {call['cache_age_seconds']} sn)"
        if call['outcome'] == 'NOT_REQUESTED':
            text += ' (' + call['status'] + ')'
        if 'http_status' in call and call['outcome'] == 'REQUESTED':   # a cache hit made no request now
            text += ' HTTP ' + str(call['http_status'])
        if call.get('results') is not None:
            text += ' veri ' + str(call['results'])
        elif call['status'] == 'DOCUMENT_RECEIVED':
            text += ' belge alındı (sonuç sayısı yok)'
        elif call['outcome'] != 'NOT_REQUESTED' and call['status'] != 'DOCUMENT_RECEIVED':
            text += ' veri yok (' + call['status'] + ')'
        if call.get('provider_errors'):
            text += ' sağlayıcı hata bildirdi'
        parts.append(text)
    sent = sum(c['requests_sent'] for c in calls)
    # Requests this analysis sent, not the provider's quota accounting.
    parts.append(f'bu analizde gönderilen HTTP isteği {sent} (sağlayıcı kota tüketimi ölçülmedi)')
    reported = [c['provider_remaining'] for c in calls if 'provider_remaining' in c]
    if reported:
        parts.append(f'sağlayıcının bildirdiği kalan {reported[-1]}')
    elif sent:
        parts.append('sağlayıcı kalan bildirmedi · COST_UNKNOWN')
    return 'API-Basketball tanısı: ' + ' · '.join(parts)
