"""Official EuroLeague/EuroCup club catalog for production market lookups.

Provider feeds name clubs differently from the official EuroLeague registry
("Panathinaikos" vs "Panathinaikos AKTOR Athens", "Žalgiris" vs "Zalgiris
Kaunas"). The registry-based matcher (europe_provider_identity.side_for) already
binds such names to official club ids, without fuzzy matching, but only when the
market context carries ``european_team_catalog``. The production /analyze market
path never attached it, so Odds API and IDDAA events were refused with
NO_TEAM_PAIR_IN_RETURNED_EVENTS / OFFICIAL_TEAM_ALIAS_OR_EXACT_START_REQUIRED.

with_official_catalog() returns a copy of the context with the current official
club catalog attached (EUROLEAGUE_LIVE season + clubs documents), after
binding_evidence() proves that both target clubs resolve to their own provider
ids. On any failure the copy carries no catalog, exactly as before, so only
exact official names can match. The forecast, the archived snapshot and the
caller's context are never modified.

Live lookups are opt-in: nothing is fetched until enable_live_catalog(fetcher)
is called at production startup (main.build_app). Until then, and in tests,
with_official_catalog() returns the context untouched, so existing behaviour
and existing tests never reach the network.
"""
from copy import deepcopy
import threading
import time

from core.team_identity import IdentityRefusal, digest

EUROPE = ('EUROLEAGUE', 'EUROCUP')
CACHE_SECONDS = 240          # the registry refuses documents older than 300 s
MAX_CACHED_SEASONS = 4

_lock = threading.Lock()
_cache = {}
_live_fetcher = None


def enable_live_catalog(fetcher):
    """Production startup only: allow official club catalog lookups through ``fetcher``."""
    global _live_fetcher
    if not callable(fetcher):
        raise ValueError('EUROPE_CATALOG_FETCHER_REQUIRED')
    _live_fetcher = fetcher


def disable_live_catalog():
    global _live_fetcher
    _live_fetcher = None
    clear_cache()


def _fetch_bundle(league, season, fetcher):
    from providers.season_participants import participant_urls
    documents = {}
    for name, url in participant_urls(league, int(season[:4])).items():
        receipt = fetcher('EUROLEAGUE_LIVE', url)
        if not isinstance(receipt, dict) or receipt.get('status') != 'DOCUMENT_RECEIVED':
            raise ValueError('EUROPE_CATALOG_SOURCE_UNAVAILABLE')
        documents[name] = receipt
    return dict(documents=documents, sha256=digest(documents))


def _bundle(league, season, now, fetcher):
    key = (league, season)
    with _lock:                       # Odds API and IDDAA run concurrently: fetch once
        cached = _cache.get(key)
        if cached and now < cached['valid_until_utc']:
            return deepcopy(cached['bundle'])
        bundle = _fetch_bundle(league, season, fetcher)
        oldest = min(r['observed_at_utc'] for r in bundle['documents'].values())
        _cache[key] = dict(bundle=deepcopy(bundle), valid_until_utc=min(oldest + CACHE_SECONDS, now + 120))
        while len(_cache) > MAX_CACHED_SEASONS:
            _cache.pop(next(iter(_cache)))
        return bundle


def with_official_catalog(ctx, *, fetcher=None, clock=time.time):
    """Copy of ``ctx`` with a verified official club catalog for EUROLEAGUE/EUROCUP, else unchanged copy."""
    fetcher = fetcher or _live_fetcher
    if (fetcher is None or not isinstance(ctx, dict) or ctx.get('league') not in EUROPE or
            ctx.get('european_team_catalog') is not None):
        return ctx
    out = deepcopy(ctx)
    try:
        now = int(clock())
        if now >= out['fixture_start_utc']:
            raise ValueError('TIPOFF_DURING_IDENTITY_REVIEW')
        out['european_team_catalog'] = _bundle(out['league'], out['season'], now, fetcher)
        from hybrid_engine.europe_provider_identity import binding_evidence
        proof = binding_evidence(out)  # both target clubs must resolve to their own official ids
        out['current_team_identity'] = dict(status='OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED', **proof)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, IdentityRefusal):
        # No fuzzy fallback: without a verified catalog only exact official names match.
        out.pop('european_team_catalog', None)
        out['current_team_identity'] = dict(status='CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')
    return out


def clear_cache():
    with _lock:
        _cache.clear()
