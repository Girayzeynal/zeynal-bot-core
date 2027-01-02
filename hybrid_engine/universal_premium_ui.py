"""League-neutral V1/V3 presentation for verified production snapshots.

This module is presentation-only: it never fetches providers, runs simulations,
writes forecasts, or mutates the prediction ledger. Missing candidate evidence
is rendered explicitly rather than inferred.
"""
import html
import math
import re
import secrets
import time

from core.team_identity import digest
from hybrid_engine.evidence_consensus import MAX_EVIDENCE_SOURCES
from urllib.parse import urlsplit
from hybrid_engine.elite_render import split_blocks
from hybrid_engine.message_fit import fit_blocks, split_html
from hybrid_engine.telegram_premium_ui import cache_report, keyboard, page_view


def _dedupe_distribution_card(value):
    """Collapse repeated distribution-card fragments without truncating later cards."""
    if not isinstance(value, str):
        return value
    # Cards may be joined with real newlines or escaped backslash-n separators.
    parts = re.split(r"((?:\\n|\n){2})", value)
    seen_distribution = False
    for index in range(0, len(parts), 2):
        if "🎯 <b>DAĞILIM ARALIKLARI</b>" not in parts[index]:
            continue
        if seen_distribution:
            parts[index] = ""
        else:
            seen_distribution = True
    return "".join(parts)


def _canonical_market_label(snapshot):
    """Display entity-level line corroboration, never inventory breadth."""
    prediction = snapshot.get("prediction") or {}
    decision = ((prediction.get("multilayer") or {}).get("market_decision") or {})
    evidence = (snapshot.get("evidence_diagnostics") or {}).get("market") or {}
    state = evidence.get("market_state") or {}
    if state.get("code") == "FIXTURE_OR_MARKET_CONFLICT" or state.get("status") == "ÇELİŞKİ":
        return "ÇELİŞKİ"
    line_status = state.get("line_consensus_status")
    if line_status == "VERIFIED_MULTI_SOURCE_LINE":
        return "ÇOKLU KAYNAK DOĞRULANDI"
    if line_status == "MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS":
        return "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK"
    if line_status == "SINGLE_SOURCE_UNCONFIRMED":
        return "TEK KAYNAK"
    if line_status == "VERİ YOK":
        return "VERİ YOK"
    # Legacy snapshots lack entity-level line consensus. Preserve their
    # single/empty coverage diagnostics, but never infer corroboration from
    # aggregate MULTI_SOURCE_QUOTES or a source inventory count.
    decision_status = decision.get("market_status")
    if decision_status == "ÇELİŞKİ":
        return "ÇELİŞKİ"
    if state.get("status") == "VERİ YOK" or (
            state.get("quote_count") == 0 and state.get("provider_count", 0) == 0):
        return "VERİ YOK"
    provider_count = state.get("provider_count")
    pair_count = state.get("full_game_pair_provider_count")
    if provider_count == 1 or pair_count == 1 or decision_status == "TEK KAYNAK":
        return "TEK KAYNAK"
    if (isinstance(provider_count, int) and provider_count > 1) or (
            isinstance(pair_count, int) and pair_count > 1):
        return "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK"
    return "DOĞRULANMADI"


# Display-only upstream names: endpoints or wrappers of one provider are one source.
_UPSTREAM = {
    "EUROLEAGUE_LIVE": "EUROLEAGUE_LIVE", "API-LIVE.EUROLEAGUE.NET": "EUROLEAGUE_LIVE",
    "ESPN": "ESPN", "SITE.API.ESPN.COM": "ESPN", "SPORTS.CORE.API.ESPN.COM": "ESPN",
    "SITE.WEB.API.ESPN.COM": "ESPN", "CDN.ESPN.COM": "ESPN", "ESPN.COM": "ESPN",
    "API_BASKETBALL": "API_SPORTS", "V1.BASKETBALL.API-SPORTS.IO": "API_SPORTS",
    "THE_ODDS_API": "THE_ODDS_API", "API.THE-ODDS-API.COM": "THE_ODDS_API",
    "IDDAA": "IDDAA", "SPORTSBOOKV2.IDDAA.COM": "IDDAA",
}
def _roster_rows(value):
    """(dict rows, count of entries that are not dicts). A stored row of another shape is never
    rendered and never dropped silently: the caller shows the count. A non-list container counts
    as one invalid entry when it is not empty."""
    if not isinstance(value, list):
        return [], (1 if value else 0)
    rows = [row for row in value if isinstance(row, dict)]
    return rows, len(value) - len(rows)


def _row_sources(value):
    """Stored source names as text; a non-list value shows nothing rather than raising."""
    return ", ".join(str(item) for item in value) if isinstance(value, list) else ""


CARD_ROSTER_LIMIT = 8        # 5/5 card is one Telegram block; the paginated KADRO section shows every pre-signal
CARD_HIDDEN_NAMES = 5
_SUMMARY_MARKET_LABELS = {"TEK KAYNAK", "ÇOKLU KAYNAK DOĞRULANDI"}


def _upstream(name):
    key = str(name or "").strip().upper()
    return _UPSTREAM.get(key, key)


def _unique_upstreams(names):
    seen = []
    for name in names or ():
        up = _upstream(name)
        if up and up not in seen:
            seen.append(up)
    return seen


# Roster publishers known by domain. Matching is on the exact domain or a subdomain boundary
# (fake-espn.com is not ESPN). Classification is display only: it proves neither reliability
# nor independence, and an unknown publisher is shown, never hidden.
_ROSTER_PUBLISHERS = (("espn.com", "ESPN"), ("nba.com", "NBA_OFFICIAL_PDF"))
UNKNOWN_PUBLISHER = "TANIMSIZ YAYINCI"
INVALID_SOURCE_URL = "KAYNAK URL'Sİ GEÇERSİZ/EKSİK"


def _roster_publisher(url):
    """(known name, None) | (None, unknown host) | (None, None) for an invalid or missing URL."""
    if not isinstance(url, str):
        return None, None
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return None, None
    if parts.scheme != "https" or not host:
        return None, None
    for domain, name in _ROSTER_PUBLISHERS:
        if host == domain or host.endswith("." + domain):
            return name, None
    return None, host


def _delivered_inventory(snapshot):
    """Sources that supplied data to this record, plus unknown roster hosts and invalid-URL records."""
    diagnostics = snapshot.get("evidence_diagnostics") or {}
    rows, unknown, invalid = [], [], 0
    for name in (diagnostics.get("model_sources") or {}).get("sources") or []:
        rows.append((_upstream(name), "geçmiş"))
    for quote in snapshot.get("market_snapshot") or []:
        provider = (quote.get("payload") or {}).get("source_provider") if isinstance(quote, dict) else None
        if provider:
            rows.append((_upstream(provider), "piyasa"))
    roster = snapshot.get("roster_evidence") or {}
    for record in _roster_rows(roster.get("records"))[0]:
        if not isinstance(record, dict):
            continue
        named = isinstance(record.get("source"), str) and bool(record["source"].strip())
        if named:
            rows.append((_upstream(record["source"]), "kadro"))
        urls = record.get("source_urls") if isinstance(record.get("source_urls"), list) else [record.get("source_url")]
        bad = False
        for url in urls:
            if url is None and named:
                continue
            known, host = _roster_publisher(url)
            if known:
                rows.append((known, "kadro"))
            elif host:
                if host not in unknown:
                    unknown.append(host)
            else:
                bad = True
        invalid += bad
    # Pre-signals are stored on the record but never reach the model: named separately.
    for item in _roster_rows(roster.get("pre_signals"))[0]:
        for name in (item.get("sources") if isinstance(item, dict) and isinstance(item.get("sources"), list) else []):
            if isinstance(name, str):
                rows.append((_upstream(name), "kadro ön sinyali"))
    roles = {}
    for name, role in rows:
        if name and role not in roles.setdefault(name, []):
            roles[name].append(role)
    return roles, unknown, invalid


# İddaa status (evidence_diagnostics.market.iddaa_status) -> inventory label when İddaa gave no
# accepted quote. Closed list: a code not named here (including codes where the bulletin may not
# have been read at all, an ambiguous cutoff, or a legacy coarse code) adds nothing. "bülten
# okundu" never claims a new HTTP request: the bulletin may come from its 45-60 s cache.
IDDAA_NO_DATA = "IDDAA (bülten okundu, eşleşen veri yok)"
IDDAA_CONFLICT = "IDDAA (bülten okundu, kimlik/bağlama çelişkisi)"
IDDAA_FAILED = "IDDAA (erişim/işlem hatası — teklif doğrulanmadı)"
_IDDAA_STATUS_LABELS = {
    **dict.fromkeys(("IDDAA_LEAGUE_HAS_NO_PREMATCH_EVENTS", "IDDAA_TEAMS_NOT_FOUND",
                     "IDDAA_TEAMS_NOT_FOUND_CATALOG_VERIFIED", "IDDAA_TEAMS_NOT_FOUND_CATALOG_UNAVAILABLE",
                     "IDDAA_TEAMS_FOUND_START_DIFFERS", "IDDAA_FIXTURE_HAS_NO_SUPPORTED_MARKET",
                     "NO_EXACT_IDDAA_QUOTES"), IDDAA_NO_DATA),
    **dict.fromkeys(("CONFLICT", "IDDAA_FIXTURE_MATCH_AMBIGUOUS", "IDDAA_LEAGUE_IDENTITY_CONFLICT"),
                    IDDAA_CONFLICT),
    **dict.fromkeys(("IDDAA_HTTP_ERROR", "IDDAA_SOURCE_RESPONSE_INVALID", "IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE",
                     "IDDAA_LOCAL_ARCHIVE_CAPACITY"), IDDAA_FAILED),
}
_IDDAA_STATUS_PREFIXES = (("IDDAA_QUOTE_CHECK_", IDDAA_CONFLICT), ("IDDAA_HTTP_", IDDAA_FAILED),
                          ("IDDAA_SCHEMA_OR_TRANSPORT_ERROR_", IDDAA_FAILED), ("IDDAA_UNEXPECTED_", IDDAA_FAILED))


def _iddaa_inventory_label(snapshot):
    """Label for İddaa in the queried-source lines, or None (not read, unknown, or already listed)."""
    market = (snapshot.get("evidence_diagnostics") or {}).get("market") or {}
    code = market.get("iddaa_status") if isinstance(market, dict) else None
    if type(code) is not str or not re.fullmatch(r"[A-Z0-9_]{1,100}", code):
        return None
    if code in _IDDAA_STATUS_LABELS:
        return _IDDAA_STATUS_LABELS[code]
    for prefix, label in _IDDAA_STATUS_PREFIXES:
        if code.startswith(prefix) and len(code) > len(prefix):
            return label
    return None


def _queried_label(snapshot, names):
    """İddaa's label when it was read but is not in the recorded inventory (no accepted quote).
    The recorded status label is never recomputed; delivered-source counts are unaffected."""
    label = _iddaa_inventory_label(snapshot)
    return label if label and "IDDAA" not in _unique_upstreams(names) else None


def _source_count_text(names, extra=None):
    """Distinct upstream count and names; the evidence cap is shown separately, never as a denominator.
    ``extra`` is an already-final label (not normalised) appended after the recorded names."""
    unique = _unique_upstreams(names) + ([extra] if extra else [])
    if not unique:
        return "VERİ YOK"
    return f"{len(unique)} kaynak · " + html.escape(", ".join(unique))


def _delivered_text(snapshot):
    roles, unknown, invalid = _delivered_inventory(snapshot)
    if not roles and not unknown and not invalid:
        return "VERİ YOK"
    market = sum(1 for r in roles.values() if "piyasa" in r)
    text = (f"{len(roles)} · " + ", ".join(html.escape(name) + " (" + "/".join(r) + ")" for name, r in roles.items())
            if roles else "0 tanımlı kaynak")
    text += f" · farklı veri türleri; bağımsız piyasa sağlayıcısı: {market}"
    if unknown:
        text += (f" · {UNKNOWN_PUBLISHER}: {len(unknown)} (" + html.escape(", ".join(unknown))
                 + "; kadro; güvenilirlik veya bağımsızlık kanıtı değildir)")
    if invalid:
        text += f" · {html.escape(INVALID_SOURCE_URL)}: {invalid} kadro kaydı"
    return text


# Neutral position wording (PR-3): where the model sits relative to the line, never a side or a pick.
DIRECTION_ABOVE = "model toplamı çizginin üstünde"
DIRECTION_BELOW = "model toplamı çizginin altında"
DIRECTION_EQUAL = "model toplamı çizgiyle eşit"
DIRECTION_ALL_ABOVE = "model toplamı tüm baremlerin üstünde"
DIRECTION_ALL_BELOW = "model toplamı tüm baremlerin altında"
MARGIN_HIGHER = "model ev marjı piyasanın ima ettiğinden yüksek"
MARGIN_LOWER = "model ev marjı piyasanın ima ettiğinden düşük"
MARGIN_EQUAL = "model ev marjı piyasanın ima ettiğiyle eşit"
DIRECTION_PHRASES = (DIRECTION_ABOVE, DIRECTION_BELOW, DIRECTION_EQUAL, DIRECTION_ALL_ABOVE,
                     DIRECTION_ALL_BELOW, MARGIN_HIGHER, MARGIN_LOWER, MARGIN_EQUAL)
# Decision 02.01.2027: the position is always shown; what the model does not see about the roster stands
# next to it. (Until then the position was hidden although the signed difference was on the same line.)
ROSTER_UNKNOWN = "KADRO BİLİNMİYOR"
ROSTER_NO_SOURCE = "KADRO KAYNAĞI YOK"
ROSTER_RISK = "KADRO RİSKİ"
CALIBRATION_STATUSES = ("NOT_CALIBRATED",)


def _direction_text(delta):
    return DIRECTION_ABOVE if delta > 0 else DIRECTION_BELOW if delta < 0 else DIRECTION_EQUAL


def _margin_text(edge):
    return MARGIN_HIGHER if edge > 0 else MARGIN_LOWER if edge < 0 else MARGIN_EQUAL


def _roster_warning(snapshot, participation=None):
    """Kadro uyarısı (30.12.2026; 02.01.2027: the direction is always shown, with the roster state next to
    it). None when the roster list is known and nobody is a new uncertainty. Classes and the state of the
    list: hybrid_engine.roster_participation. Only the words next to a direction depend on it; no score,
    total, handicap or simulation changes."""
    from hybrid_engine import roster_participation as rp
    listing = (participation or {}).get("listing")
    rows = rp.entries(snapshot)
    gap = rp.listing_gap(snapshot, listing)
    classes = [rp.classify(row, participation) for row in rows]
    if gap is None and all(c == "PROBABLE_ACTIVE" for c in classes):
        return None                                   # playing as in the model's games: nothing to warn
    count = lambda name: sum(1 for c in classes if c == name)
    not_sealed = (listing or {}).get("not_sealed") or 0 if gap else 0
    risk = sum(1 for c in classes if c in rp.BLOCKING) + not_sealed
    no_source = snapshot.get("league") != "NBA"
    short = ROSTER_RISK if risk else (ROSTER_NO_SOURCE if no_source else ROSTER_UNKNOWN) if gap else None
    sources = sorted(set().union(set(), *(set(r["sources"]) for r in rows)))
    teams = ((participation or {}).get("teams") or {}) if (participation or {}).get("status") == "OK" else {}
    return dict(new=count("NEW_ABSENCE"), absorbed=count("ABSORBED_ABSENCE"), uncertain=count("UNCERTAIN_STATUS"),
                returning=count("PROBABLE_RETURN"), unknown=count("UNKNOWN"), not_sealed=not_sealed,
                risk=risk, short=short, tag=f"{ROSTER_RISK}: {risk} oyuncu modele yansımadı" if risk else short,
                sources=sources, gap=gap, players=len(rows), confirmed=bool(rows) and all(r["confirmed"] for r in rows),
                participation=(participation or {}).get("status") or "NOT_RUN",
                read=sum(t["read"] for t in teams.values()), games=sum(t["games"] for t in teams.values()))


def _with_roster(text, warning, key="tag"):
    """A direction followed by the roster state it was produced under ("tag" in full, "short" on handicap)."""
    return text + (" · " + warning[key] if warning and warning[key] else "")


def _roster_warning_lines(warning, detail=True):
    """[warning, evidence]: card 1 shows the first, card 5 the short evidence (its signal rows already name
    the sources), the market section both with sources. Short so the five cards stay one message."""
    parts = [(warning["new"], "son 10 maçta oynayıp bu akşam OUT"), (warning["absorbed"], "son 10 maçta oynamamış OUT"),
             (warning["uncertain"], "QUESTIONABLE/DOUBTFUL/GTD/DAY-TO-DAY"),
             (warning["returning"], "PROBABLE · son 10 maçta oynamamış"), (warning["unknown"], "katılımı belirlenemeyen"),
             (warning["not_sealed"], "ESPN'de Day-To-Day/Suspended")]
    gap = html.escape(warning["gap"]) if warning["gap"] else None
    listed = " · ".join(f"{html.escape(label, quote=False)}: {n}" for n, label in parts if n)
    first = "<b>KADRO UYARISI:</b> " + (listed or "kadro durumu bilinmiyor — " + gap)
    if not warning["players"]:
        return [first, "Kadro: " + gap + " · oyuncu etkisi modelde yok"]
    seen = {"OK": f"katılım {warning['read']}/{warning['games']} maç okundu",
            "NOT_APPLICABLE": "katılım gerekmedi"}.get(warning["participation"], "katılım doğrulanamadı")
    sources = html.escape(", ".join(warning["sources"]) or "VERİ YOK")
    status = "resmî kanıt" if warning["confirmed"] else "INJURY_DATA_UNVERIFIED"
    if detail:
        status += f" ({sources}" + (" tek kaynak)" if len(warning["sources"]) == 1 and not warning["confirmed"] else ")")
    line = f"Kadro: {seen} · {status} · geri dönüşler kontrol edilmez"
    if gap and (detail or not warning["risk"]):
        line += " · " + gap                       # the short line names it only when no player is counted
    if not warning["short"]:
        line += " · eksikler son 10 maçta oynamamış"
    return [first, line]


def _roster_warning_text(warning):
    return "\n".join(_roster_warning_lines(warning) + [
        "ESPN'de listelenmeyen geri dönüşler kontrol edilmez · oyuncu etkisi hesaplanmadı; skor, toplam, handikap"
        " ve simülasyon değişmedi (model_input=False)"])


def _market_scope_text(snapshot, market):
    """Overtime scope of the stored full-game quotes of one market; None when there are none."""
    scopes = set()
    for quote in snapshot.get("market_snapshot") or []:
        payload = (quote.get("payload") or {}) if isinstance(quote, dict) else {}
        if payload.get("period") != "FULL" or payload.get("market") != market:
            continue
        ot, scope = payload.get("include_overtime"), payload.get("settlement_scope")
        if ot is True or scope == "INCLUDING_OVERTIME":
            scopes.add("OT")
        elif ot is False or scope == "REGULATION_ONLY":
            scopes.add("REG")
        else:
            scopes.add("UNKNOWN")
    if not scopes:
        return None
    if scopes == {"OT"}:
        return "uzatma dahil"
    if scopes == {"REG"}:
        return "normal süre"
    return "uzatma kapsamı tüm tekliflerde doğrulanmadı"


def _scope_line(snapshot):
    """The model forecasts regulation time; each market line states its own overtime scope."""
    parts = ["Kapsam: model normal süre"]
    for market, label in (("TOTAL", "toplam çizgisi"), ("HOME_HANDICAP", "handikap çizgisi")):
        scope = _market_scope_text(snapshot, market)
        if scope:
            parts.append(label + " " + scope)
    return " · ".join(parts)


def _recorded_total_is_quote_backed(snapshot, line):
    """True only if this record's own full-game total quotes have the recorded median line."""
    from statistics import median
    lines = []
    for quote in snapshot.get("market_snapshot") or []:
        payload = (quote.get("payload") or {}) if isinstance(quote, dict) else {}
        if (payload.get("period") == "FULL" and payload.get("market") == "TOTAL"
                and type(payload.get("line")) in (int, float)):
            lines.append(float(payload["line"]))
    return bool(lines) and type(line) in (int, float) and abs(median(lines) - float(line)) <= 1e-6


def _total_only_view(snapshot, model_total):
    """Recorded consensus total vs model when only the total market is verified.

    Totals carry no side ambiguity, so a direction is safe; the handicap side is
    never derived here. Uses the forecast-time consensus line, never a new value.
    """
    decision = ((snapshot.get("prediction") or {}).get("multilayer") or {}).get("market_decision") or {}
    line = decision.get("market_total")
    if (type(model_total) not in (int, float) or type(line) not in (int, float)
            or _canonical_market_label(snapshot) not in _SUMMARY_MARKET_LABELS):
        return None
    providers, lines = [], []
    for quote in snapshot.get("market_snapshot") or []:
        payload = (quote.get("payload") or {}) if isinstance(quote, dict) else {}
        if (payload.get("period") == "FULL" and payload.get("market") == "TOTAL" and payload.get("source_provider")
                and type(payload.get("line")) in (int, float)):
            lines.append(float(payload["line"]))
            up = _upstream(payload["source_provider"])
            if up not in providers:
                providers.append(up)
    # The recorded consensus must be backed by this record's own total quotes
    # (same median rule as market_consensus); otherwise nothing is derived.
    from statistics import median
    if not providers or abs(median(lines) - float(line)) > 1e-6:
        return None
    delta = float(model_total) - float(line)
    return dict(line=float(line), delta=delta, direction=_direction_text(delta), providers=providers,
                p_fair_over=decision.get("p_fair_total_over"), books=decision.get("no_vig_total_books", 0))


_LINE_DISAGREEMENT_LABEL = "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK"


def _provider_display(name):
    return "İddaa" if name == "IDDAA" else name


def _per_provider_total_view(snapshot, model_total):
    """Each provider's recorded full-game total line when sources did not agree on one.

    Shows every provider's own line instead of hiding them as missing data. A
    direction is stated only when the model sits on the same side of every
    recorded line; otherwise none is derived. No consensus value is invented.
    """
    if type(model_total) not in (int, float) or _canonical_market_label(snapshot) != _LINE_DISAGREEMENT_LABEL:
        return None
    by_provider = {}
    for quote in snapshot.get("market_snapshot") or []:
        payload = (quote.get("payload") or {}) if isinstance(quote, dict) else {}
        line = payload.get("line")
        if (payload.get("period") == "FULL" and payload.get("market") == "TOTAL" and payload.get("source_provider")
                and type(line) in (int, float) and math.isfinite(line)):
            by_provider.setdefault(_upstream(payload["source_provider"]), set()).add(float(line))
    if not by_provider:
        return None
    lines = sorted(v for values in by_provider.values() for v in values)
    low, high, model = lines[0], lines[-1], float(model_total)
    direction = (DIRECTION_ALL_ABOVE if model > high else
                 DIRECTION_ALL_BELOW if model < low else None)
    text = " · ".join(_provider_display(name) + " " + "/".join(f"{v:.2f}" for v in sorted(values))
                      for name, values in by_provider.items())
    delta = (f"{model-high:+.2f}" if low == high else f"{model-high:+.2f} … {model-low:+.2f}")
    return dict(text=text, delta=delta, direction=direction, providers=list(by_provider))


def _verified_handicap_providers(snapshot):
    names = []
    for quote in snapshot.get("market_snapshot") or []:
        payload = (quote.get("payload") or {}) if isinstance(quote, dict) else {}
        if (payload.get("period") == "FULL" and payload.get("market") == "HOME_HANDICAP"
                and payload.get("handicap_orientation_verified") is True and payload.get("source_provider")):
            name = _provider_display(_upstream(payload["source_provider"]))
            if name not in names:
                names.append(name)
    return names


def _handicap_unverified_note(snapshot):
    """Explain a missing handicap side only when such quotes exist but lack orientation proof."""
    for quote in snapshot.get("market_snapshot") or []:
        payload = (quote.get("payload") or {}) if isinstance(quote, dict) else {}
        if payload.get("market") == "HOME_HANDICAP" and payload.get("handicap_orientation_verified") is not True:
            name = _upstream(payload.get("source_provider"))
            return ("İddaa" if name == "IDDAA" else name) + " handikap yönü doğrulanmadı"
    return None


def _single_source_espn_full_game_lines(snapshot):
    """Read only fixture-bound, archived ESPN FULL quotes; never infer prices or calibration."""
    quotes = snapshot.get("market_snapshot") or []
    fixture_id = snapshot.get("fixture_id")
    fixture_start = snapshot.get("fixture_start_utc")
    sources = {
        str((row.get("payload") or {}).get("source_provider") or "").upper()
        for row in quotes if isinstance(row, dict)
    }
    if sources != {"ESPN"}:
        return {}
    market_state = ((snapshot.get("evidence_diagnostics") or {}).get("market") or {}).get("market_state") or {}
    if (market_state.get("full_game_total_and_home_handicap") != "TEK KAYNAK"
            or market_state.get("full_game_pair_provider_count") != 1
            or set(market_state.get("full_game_pair_providers") or []) != {"ESPN"}):
        return {}
    values = {"TOTAL": [], "HOME_HANDICAP": []}
    for row in quotes:
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, dict):
            continue
        if (payload.get("source_provider") != "ESPN" or payload.get("period") != "FULL"
                or payload.get("fixture_id") != fixture_id
                or payload.get("fixture_start_utc") != fixture_start):
            continue
        kind, line = payload.get("market"), payload.get("line")
        if kind == "HOME_HANDICAP" and payload.get("handicap_orientation_verified") is not True:
            continue
        if kind in values and type(line) in (int, float):
            values[kind].append(float(line))
    # Multiple archived ESPN books may differ. Use their median line, not a
    # fabricated consensus or a no-vig probability.
    from statistics import median
    return {kind: median(lines) for kind, lines in values.items() if lines}


def _market_line_comparison(snapshot, model_total, model_margin):
    lines = _single_source_espn_full_game_lines(snapshot)
    if "TOTAL" not in lines or "HOME_HANDICAP" not in lines:
        return {}
    market_margin = -float(lines["HOME_HANDICAP"])
    return {
        "total_line": float(lines["TOTAL"]),
        "total_delta": float(model_total) - float(lines["TOTAL"]),
        "total_direction": _direction_text(float(model_total) - float(lines["TOTAL"])),
        "home_handicap_line": float(lines["HOME_HANDICAP"]),
        "market_implied_home_margin": market_margin,
        "margin_delta": float(model_margin) - market_margin,
        "handicap_direction": _margin_text(float(model_margin) - market_margin),
    }


def _period_selection_text(profile):
    """Show signal strength, minimum observed variance and highest risk separately."""
    clearest = str(profile.get("clearest_period") or "VERİ YOK")
    riskiest = str(profile.get("riskiest_period") or "VERİ YOK")
    lowest = profile.get("lowest_variance_period")
    periods = ("1Q", "2Q", "3Q", "4Q")
    if lowest not in periods:
        variance_by_period = {
            str(row.get("period")): row.get("margin_variance")
            for row in (profile.get("matchup") or []) if isinstance(row, dict)
        }
        valid = all(
            period in variance_by_period
            and type(variance_by_period[period]) in (int, float)
            and math.isfinite(float(variance_by_period[period]))
            and float(variance_by_period[period]) >= 0
            for period in periods
        )
        if valid:
            lowest = min(periods, key=lambda period: (
                float(variance_by_period[period]), periods.index(period)))
    if lowest not in periods:
        lowest = "VERİ YOK"
    return (f"En net (S/G): {html.escape(clearest)} · "
            f"En düşük varyans: {html.escape(str(lowest))} · "
            f"En riskli: {html.escape(riskiest)}")


def _periods(snapshot):
    prediction = snapshot["prediction"]
    lines = ["📊 <b>PERİYOTLAR | KAYITLI PROJEKSİYON</b>",
             "Skor sırası: Ev sahibi – Deplasman. Yeni hesaplama yapılmadı.",
             "Projeksiyon: kayıtlı dinlenme düzeltmeleri uygulanmış değerler; tarihsel eşleşme matrisi ham temel karşılaştırmadır."]
    quarters = prediction.get("quarters") or {}
    quarter_home = quarters.get("home", [])
    quarter_away = quarters.get("away", [])
    halves = prediction.get("halves") or {}
    for key, label in (("1H", "İlk yarı"), ("2H", "İkinci yarı")):
        index = 0 if key == "1H" else 1
        quarter_index = 0 if key == "1H" else 2
        if (len(quarter_home) >= quarter_index + 2 and
                len(quarter_away) >= quarter_index + 2):
            home_value = sum(quarter_home[quarter_index:quarter_index + 2])
            away_value = sum(quarter_away[quarter_index:quarter_index + 2])
            lines.append(f"<b>{label}</b>: {home_value:.2f} – {away_value:.2f}")
        else:
            pair = halves.get("home", [])
            away = halves.get("away", [])
            if len(pair) > index and len(away) > index:
                lines.append(f"<b>{label}</b>: {pair[index]:.2f} – {away[index]:.2f}")
    for index in range(4):
        home = quarters.get("home", [])
        away = quarters.get("away", [])
        if len(home) > index and len(away) > index:
            lines.append(f"<b>{index + 1}. çeyrek</b>: {home[index]:.2f} – {away[index]:.2f}")

    layer = prediction.get("multilayer")
    lines.extend(["", "🧩 <b>V1/V3 | ÇOK KATMANLI PERİYOT DENETİMİ</b>"])
    if not isinstance(layer, dict):
        lines.append("Bu arşiv kaydında çok katmanlı periyot çıktısı bulunmuyor: VERİ YOK.")
        lines.append("Eski kayıt geriye dönük değiştirilmedi veya yeniden hesaplanmadı.")
        return "\n".join(lines)

    profile = layer.get("historical_profile") or {}
    matrix = profile.get("matchup") or []
    lines.append("Son 10 maç çeyrek matrisi | " + _period_selection_text(profile))
    tied_periods = profile.get("clearest_period_candidates") or []
    if len(tied_periods) > 1:
        lines.append("Gösterilen S/G eşitliği (3 basamak): " + ", ".join(
            html.escape(str(x)) for x in tied_periods) +
            " | eşitlik bozma: düşük gözlenen varyans, ardından erken periyot.")
    lines.append("Tarihsel eşleşme satırları: ham tarihsel temel; dinlenme etkisi bu satırlara geri dağıtılmaz.")
    market_state = ((prediction.get("multilayer") or {}).get("market_decision") or {})
    lines.append("Ortak piyasa durumu: " + html.escape(_canonical_market_label(snapshot))
                 + " | " + html.escape(str(market_state.get("decision", "LEAN — PLAY DEĞİL"))))
    rest = (prediction.get("multilayer") or {}).get("rest_adjustment") or {}
    if rest:
        for side, label in (("home", "Ev"), ("away", "Dep")):
            item = rest.get(side) or {}
            lines.append(f"{label} dinlenme: {item.get('rest_days', 'VERİ YOK')} gün"
                         + (" | B2B" if item.get("b2b") is True else "")
                         + f" | etki {float(item.get('score_delta', 0.0)):+.2f}"
                         + " | " + html.escape(str(item.get("status", "VERİ YOK"))))
    lines.append(
        "1H veri sınıfı: " + html.escape(str(profile.get("first_half_confidence", "VERİ YOK")))
        + " (kalibre edilmiş olasılık değildir)."
    )
    if matrix:
        for row in matrix:
            line = (f"{html.escape(str(row.get('period', 'Q?')))} tarihsel eşleşme: "
                    f"{float(row['home_expected']):.1f} – {float(row['away_expected']):.1f}"
                    f" | fark {float(row['expected_margin']):+.1f}")
            if type(row.get("margin_variance")) in (int, float):
                line += f" | gözlenen fark varyansı {float(row['margin_variance']):.2f}"
            if type(row.get("signal_to_noise")) in (int, float):
                line += f" | sinyal/gürültü {float(row['signal_to_noise']):.3f}"
            lines.append(line)
    else:
        lines.append("Tarihsel eşleşme matrisi: VERİ YOK.")

    adjustment = layer.get("injury_rotation") or {}
    lines.append("<b>Sakatlık / rotasyon etkisi</b>")
    for side, label in (("home", "Ev"), ("away", "Dep")):
        item = adjustment.get(side) or {}
        raw = item.get("raw_quarters") or []
        adjusted = item.get("adjusted_quarters") or []
        if len(raw) == 4 and len(adjusted) == 4:
            lines.append(
                f"{label}: ham {sum(raw):.1f} → revize {sum(adjusted):.1f}"
                f" | {html.escape(str(item.get('status', 'VERİ YOK')))}"
            )
        else:
            lines.append(f"{label}: oyuncu etkisi {html.escape(str(item.get('status', 'VERİ YOK')))}")
        for reason in item.get("reasons") or []:
            lines.append(html.escape(str(reason)))
    lines.append("Oyuncu bazlı doğrulanmış girdi yoksa skor etkisi uygulanmaz.")

    covariance = layer.get("covariance_simulation") or {}
    if covariance:
        lines.append(
            f"Deterministik periyot toplamı: {sum(quarters.get('home', [])):.2f} – "
            f"{sum(quarters.get('away', [])):.2f}"
        )
        lines.append(
            f"<b>Kovaryanslı simülasyon</b>: {int(covariance.get('simulations', 0)):,} senaryo"
            f" | {html.escape(str(covariance.get('covariance_assumption', 'varsayım belirtilmedi')))}"
        )
        lines.append(
            "Cross-team pace correlation: "
            + f"{float(covariance.get('cross_team_pace_correlation', 0.0)):+.3f}"
            + " | gözlem " + str(int(covariance.get("cross_team_pace_observations", 0)))
            + " | " + html.escape(str(covariance.get("cross_team_pace_method", "VERİ YOK")))
        )
        lines.append(
            f"Simülasyon örneklem ortalaması: {float(covariance.get('home_total', 0)):.1f} – "
            f"{float(covariance.get('away_total', 0)):.1f}"
            f" | 1H {float(covariance.get('home_1h', 0)):.1f} – {float(covariance.get('away_1h', 0)):.1f}"
            f" | 2H {float(covariance.get('home_2h', 0)):.1f} – {float(covariance.get('away_2h', 0)):.1f}"
        )
        cumulative = covariance.get("cumulative_margin") or []
        if len(cumulative) == 4:
            lines.append("Kümülatif fark Δ1→Δ2→Δ3→Δ4: " + " → ".join(f"{float(v):+.1f}" for v in cumulative))
        scenarios = covariance.get("scenario_counts") or {}
        if scenarios:
            lines.append("Senaryolar: " + " | ".join(
                f"{html.escape(str(key))} {int(value)}" for key, value in sorted(scenarios.items())
            ))
    else:
        lines.append("Kovaryanslı simülasyon: VERİ YOK.")

    market = layer.get("market_decision") or {}
    lines.append(
        "Piyasa: " + html.escape(_canonical_market_label(snapshot))
        + " | " + html.escape(str(market.get("decision", "LEAN — PLAY DEĞİL")))
    )
    lines.append("NOT_CALIBRATED · Simülasyon sonucu doğrulanmış bahis olasılığı değildir.")
    return "\n".join(lines)


def _ranges(snapshot):
    simulation = snapshot["prediction"].get("simulation") or {}
    quantiles = simulation.get("total_quantiles") or {}
    lines = ["🎯 <b>DAĞILIM ARALIKLARI</b>",
             "Yalnızca tahmin kaydında saklanan nicelikler gösterilir."]
    found = False
    for key in ("p05", "p10", "p25", "p50", "p75", "p90", "p95"):
        value = quantiles.get(key)
        if isinstance(value, (int, float)):
            lines.append(f"{key.upper()}: {value:.2f}")
            found = True
    if not found:
        lines.append("Bu tahminde saklanmış dağılım nicelikleri yok: VERİ YOK.")
    p05, p50, p95 = (quantiles.get("p05"), quantiles.get("p50"), quantiles.get("p95"))
    if all(type(v) in (int, float) for v in (p05, p50, p95)) and p95 >= p05 and p50 > 0:
        width = float(p95) - float(p05)
        lines.append(f"Dağılım riski · P05–P95 genişliği: {width:.2f} sayı ({100*width/float(p50):.1f}% P50).")
        lines.append("Bu, arşivlenmiş simülasyon yayılımıdır; kalibre hata olasılığı değildir.")
    else:
        lines.append("Dağılım riski: P05, P50 ve P95 birlikte bulunmadığından hesaplanmadı.")
    lines.extend(["P25–P75 veya P05–P95 çifti yoksa bant türetilmez.",
                  "NOT_CALIBRATED · Aralık kapsaması doğrulanmadı."])
    return "\n".join(lines)



def _provider_label(status, error_code):
    """Name the provider's own documented reason when it explains the HTTP status class.

    The Odds API answers HTTP 401 both for a bad key and for an exhausted credit balance;
    the status class alone (AUTHENTICATION_FAILED) would misstate the second. Only fixed,
    documented codes are shown (never provider text); otherwise the status is unchanged."""
    from hybrid_engine.provider_access import LOCAL_BUDGET_CODES, PROVIDER_ERROR_CODES
    from hybrid_engine.market_turkish import message
    if (error_code in PROVIDER_ERROR_CODES or error_code in LOCAL_BUDGET_CODES
            or error_code == "PROVIDER_REPORTED_ZERO_REMAINING") and error_code != status:
        return str(error_code) + " · " + message(error_code)
    return status

def _player_gate_line(roster_diag):
    """Player model-input gate (PR-2): closed by code, apart from whether the source was valid."""
    from hybrid_engine.current_roster import (PLAYER_MODEL_INPUT_ENABLED, GATE_CLOSED_CODE,
                                              GATE_CLOSED_CANDIDATE_CODE)
    code = roster_diag.get("official_code")
    if code in (GATE_CLOSED_CODE, GATE_CLOSED_CANDIDATE_CODE):
        rows = roster_diag.get("official_fixture_rows")
        return ("\nOyuncu girdisi kapısı: KAPALI (kod) · resmî rapor doğrulandı; bu maçın "
                + (str(rows) if type(rows) is int else "VERİ YOK") + " satırı modele alınmadı"
                + (" · ESPN ve resmî raporda OUT eşleşmesi var: kapı açık olsaydı aday oluşacaktı"
                   if code == GATE_CLOSED_CANDIDATE_CODE else "")
                + " · skor etkisi YOK")
    return ("\nOyuncu girdisi kapısı (bu sürüm): "
            + ("AÇIK" if PLAYER_MODEL_INPUT_ENABLED is True else "KAPALI (kod)")
            + " · resmî rapor satırları örneklem dışı test ve açık sürüm onayı olmadan modele giremez")


def _sections(snapshot, timeline_info, live_provider_lines=(), live_audit_lines=(), roster_participation=None):
    prediction = snapshot["prediction"]
    league = str(snapshot.get("league") or "BİLİNMİYOR")
    model = str(snapshot.get("model_version") or "BİLİNMİYOR")
    model_digest = str(snapshot.get("model_digest") or "BİLİNMİYOR")
    source = str(snapshot.get("provider") or "BİLİNMİYOR")
    record_sha = digest(snapshot) if snapshot.get("created_at_utc") and snapshot.get("model_digest") else None
    market_quotes = snapshot.get("market_snapshot") or []
    market_decision = ((prediction.get("multilayer") or {}).get("market_decision") or {})
    market_diag = (snapshot.get("evidence_diagnostics") or {}).get("market") or {}
    market_state = market_diag.get("market_state") or {}
    market_label = _canonical_market_label(snapshot)
    market_verified = (market_decision.get("market_verified") is True and
                       market_label in {"TEK KAYNAK", "ÇOKLU KAYNAK DOĞRULANDI"})
    model_total = prediction.get("total")
    model_spread = prediction.get("margin")
    market_total = market_decision.get("market_total")
    market_spread = market_decision.get("market_spread")
    warning = _roster_warning(snapshot, roster_participation)
    position = lambda text: _with_roster(text, warning)
    if market_quotes:
        market_lines = [
            "📈 <b>PİYASA</b>",
            f"{len(market_quotes)} maç ve zaman penceresi doğrulanmış teklif bu tahmin kaydına salt-okunur bağlandı.",
            "Piyasa: " + html.escape(str(market_label)),
        ]
        if warning:
            market_lines.append(_roster_warning_text(warning))
        if market_verified and all(type(v) in (int, float) for v in (model_total, model_spread, market_total, market_spread)):
            backed = _recorded_total_is_quote_backed(snapshot, market_total)
            market_lines.append(f"Toplam · Model {model_total:.2f} | Piyasa medyanı {market_total:.2f}"
                                + (f" | Fark {model_total-market_total:+.2f} · Yön: {position(_direction_text(model_total-market_total))}"
                                   if backed else ""))
            implied_margin = market_decision.get("market_implied_home_margin")
            market_lines.append(
                f"Ev marjı (ev−dep) · Model {model_spread:+.2f}"
                + f" | ham ev handikap çizgisi {market_spread:+.2f}"
                + (f" | aynı eksende piyasanın ima ettiği ev marjı {float(implied_margin):+.2f}"
                   if type(implied_margin) in (int, float) else " | piyasanın ima ettiği ev marjı doğrulanmadı"))
        else:
            market_lines.append("Karşılaştırılabilir tam maç toplamı ve ev handikapı birlikte doğrulanmadı.")
            total_view = _total_only_view(snapshot, model_total)
            provider_view = None if total_view else _per_provider_total_view(snapshot, model_total)
            if total_view:
                market_lines.append(
                    f"Toplam · Model {model_total:.2f} | Piyasa ({html.escape(', '.join(total_view['providers']))})"
                    f" {total_view['line']:.2f} | Fark {total_view['delta']:+.2f} · Yön: {position(total_view['direction'])}")
            elif provider_view:
                market_lines.append(
                    f"Toplam · Model {model_total:.2f} | {html.escape(provider_view['text'])} | Fark {provider_view['delta']}"
                    + (f" · Yön: {position(provider_view['direction'])}" if provider_view["direction"]
                       else " · model baremler arasında; yön türetilmedi"))
            handicap_note = _handicap_unverified_note(snapshot)
            if handicap_note:
                market_lines.append("Handikap: " + html.escape(handicap_note) + "; taraf türetilmedi.")
        market_lines.append(_scope_line(snapshot))
        if market_decision.get("p_fair_total_over") is not None:
            market_lines.append(f"No-vig toplam ÜST p_fair (piyasa olasılığı): %{100*market_decision['p_fair_total_over']:.1f} "
                                f"({market_decision.get('no_vig_total_books', 0)} eşleşmiş fiyat çifti)")
        if market_decision.get("p_fair_home_cover") is not None:
            market_lines.append(f"No-vig ev handikap p_fair (piyasa olasılığı): %{100*market_decision['p_fair_home_cover']:.1f} "
                                f"({market_decision.get('no_vig_spread_books', 0)} eşleşmiş fiyat çifti)")
        disagreement = not market_verified and market_label == _LINE_DISAGREEMENT_LABEL
        if market_decision.get("edge_total_points") is not None:
            market_lines.append(
                f"Model − tüm toplam tekliflerinin medyanı: {market_decision['edge_total_points']:+.2f} sayı "
                "(kaynaklar aynı bareme inmedi; yön bu medyandan türetilmez)" if disagreement else
                f"Model − piyasa toplam farkı: {market_decision['edge_total_points']:+.2f} sayı")
        if market_decision.get("edge_home_cover_points") is not None:
            basis = ", ".join(_verified_handicap_providers(snapshot)) or "VERİ YOK"
            market_lines.append(
                f"Model − yönü doğrulanmış handikap tekliflerinin ({html.escape(basis)}) ima ettiği ev marjı farkı: "
                f"{market_decision['edge_home_cover_points']:+.2f} sayı · tek başına taraf kararı değildir" if disagreement else
                f"Model − piyasa ima edilen ev marjı farkı: {market_decision['edge_home_cover_points']:+.2f} sayı")
        market_lines.extend(["Bu farklar kalibre bahis olasılığı veya PLAY sinyali değildir.",
                             "NOT_CALIBRATED · Kalibrasyon yok.",
                             "CLV_NOT_VERIFIED · Kapanış çizgisi doğrulanmadı; tahmin anındaki çizgiyle karşılaştırma CLV değildir.",
                             "LEAN — PLAY DEĞİL"])
        market = "\n".join(market_lines)
    else:
        missing_market_label = market_label
        market = ("📈 <b>PİYASA</b>\nBu analiz kaydına bağlanmış, maç ve zaman damgası doğrulanmış "
                  "piyasa teklifi yok: VERİ YOK.\nPiyasa: " + html.escape(str(missing_market_label))
                  + "\nLEAN — PLAY DEĞİL")
    if market_diag:
        market_sources = market_diag.get("source_summary") or {}
        market_result = str(market_diag.get("status") or "VERİ YOK")
        failure_states = {
            "AUTHENTICATION_FAILED", "ACCESS_OR_PLAN_DENIED", "RATE_LIMITED",
            "PROVIDER_COOLDOWN", "PROVIDER_NETWORK_OR_RESPONSE_ERROR",
            "KEY_NOT_AVAILABLE_IN_TEST_PROCESS", "PROVIDER_QUOTA_EXHAUSTED",
            "LOCAL_DAILY_REQUEST_BUDGET"}
        # A provider failure is not the current market-step failure when a
        # valid fallback quote set completed the step.
        current_error = market_diag.get("error_code") if market_result in failure_states else None
        odds_reason = next((f.get("error_code") for f in market_diag.get("provider_failures") or []
                            if isinstance(f, dict) and f.get("provider") == "THE_ODDS_API"),
                           market_diag.get("error_code"))
        if not current_error and market_result in failure_states:
            current_error = market_result
        market += ("\n<b>SAĞLAYICI / EŞLEŞME TANISI</b>"
                   + "\nAşama: " + html.escape(str(market_diag.get("stage", "MARKET_QUOTES")))
                   + " | piyasa sonucu: " + html.escape(market_result)
                   + (" | The Odds API durumu: " + html.escape(str(_provider_label(
                          market_diag.get("provider_status") or "NOT_RECORDED", odds_reason)))
                      if "provider_status" in market_diag else "")
                   + (" | mevcut adım hatası: " + html.escape(str(current_error)) if current_error else "")
                   + (" | HTTP: " + str(market_diag.get("http_status"))
                      if market_result in failure_states and type(market_diag.get("http_status")) is int else "")
                   + "\nKaynak: " + html.escape(", ".join(market_sources.get("sources") or []) or "VERİ YOK")
                   + " | sağlayıcı sayısı: " + str(market_sources.get("source_count", 0))
                   + " | IDDAA: " + html.escape(str(market_diag.get("iddaa_status", "NOT_CONFIGURED"))))
        quote_sources = sorted({str((row.get("payload") or {}).get("source_provider"))
                                for row in market_quotes
                                if (row.get("payload") or {}).get("source_provider")})
        if quote_sources:
            market += "\nTeklif kaynağı: " + html.escape(", ".join(quote_sources))
        for failure in market_diag.get("provider_failures") or []:
            provider = str(failure.get("provider") or "UNKNOWN")
            status = str(_provider_label(failure.get("status") or failure.get("error_code") or "PROVIDER_ERROR",
                                         failure.get("error_code")))
            http = failure.get("http_status")
            market += "\n" + html.escape(provider) + ": " + html.escape(status)
            if type(http) is int:
                market += " (HTTP " + str(http) + ")"
        # This request's own provider calls (telemetry of the reply, not of the sealed record).
        for line in live_provider_lines:
            market += "\n" + html.escape(str(line))
        iddaa_status = str(market_diag.get("iddaa_status") or "")
        if iddaa_status == "IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE":
            market += "\nİddaa kapsamı: kaynak erişimi veya veri şeması doğrulanamadı"
        iddaa_failure = market_diag.get("iddaa_failure")
        if isinstance(iddaa_failure, dict) and iddaa_status and iddaa_status != "IDDAA_QUOTES_VERIFIED":
            if type(iddaa_failure.get("league_event_count")) is int:
                market += "\nİddaa bülteninde bu ligin başlamamış maçı: " + str(iddaa_failure["league_event_count"])
            for candidate in (iddaa_failure.get("candidates") or [])[:3]:
                if not isinstance(candidate, dict):
                    continue
                delta = candidate.get("delta_seconds")
                market += ("\nİddaa aday (eşleştirilmedi): " + html.escape(str(candidate.get("home", "?"))[:80])
                           + " – " + html.escape(str(candidate.get("away", "?"))[:80])
                           + (" | Δ " + str(delta) + " sn" if type(delta) is int else ""))
        odds_auth_failed = (market_diag.get("provider_status") == "AUTHENTICATION_FAILED" or
                            market_diag.get("status") == "AUTHENTICATION_FAILED" or
                            any((f or {}).get("status") == "AUTHENTICATION_FAILED"
                                for f in market_diag.get("provider_failures") or []))
        if market_diag.get("auth_fallback_status") and odds_auth_failed:
            market += chr(10) + "The Odds API yedek anahtar durumu: " + html.escape(str(market_diag["auth_fallback_status"]))
        if market_state:
            market += ("\nTam maç toplam + ev handikapı: "
                       + html.escape(str(market_state.get("full_game_total_and_home_handicap", "VERİ YOK")))
                       + " | ortak sağlayıcı " + str(market_state.get("full_game_pair_provider_count", 0))
                       + " | sağlayıcılar " + html.escape(", ".join(market_state.get("full_game_pair_providers") or [])))
        fixture_clock = market_diag.get("fixture_clock") or {}
        if fixture_clock:
            market += ("\nMaç saati UTC / TSİ / ET: "
                       + html.escape(str(fixture_clock.get("fixture_start_utc", "VERİ YOK"))) + " / "
                       + html.escape(str(fixture_clock.get("fixture_start_tsi", "VERİ YOK"))) + " / "
                       + html.escape(str(fixture_clock.get("fixture_start_et", "VERİ YOK"))))
        window_views = fixture_clock.get("provider_window_tsi_et") or {}
        if window_views:
            for key in ("commenceTimeFrom", "commenceTimeTo"):
                view = window_views.get(key) or {}
                if view:
                    market += ("\nPiyasa pencere " + ("başlangıç" if key.endswith("From") else "bitiş")
                               + " UTC / TSİ / ET: "
                               + html.escape(str(view.get("utc", "VERİ YOK"))) + " / "
                               + html.escape(str(view.get("tsi", "VERİ YOK"))) + " / "
                               + html.escape(str(view.get("et", "VERİ YOK"))))
        fixture_diag = market_diag.get("fixture_diagnostic") or {}
        if market_diag.get("fixture_reason"):
            market += "\nFixture eşleşme nedeni: " + html.escape(str(market_diag["fixture_reason"]))
        if fixture_diag.get("target", {}).get("start_utc"):
            market += "\nHedef başlangıç UTC: " + html.escape(str(fixture_diag["target"]["start_utc"]))
        for candidate in (fixture_diag.get("candidates") or [])[:3]:
            market += ("\nAday: " + html.escape(str(candidate.get("home", "?"))) + " – "
                       + html.escape(str(candidate.get("away", "?"))) + " | "
                       + html.escape(str(candidate.get("start_utc", "?"))) + " | Δ "
                       + html.escape(str(candidate.get("delta_seconds", "?"))) + " sn")
    assessment = snapshot.get("player_input_assessment") or {}
    signals = assessment.get("signals") or {}
    eligible = assessment.get("eligible") is True
    gate = "UYGUNLUK KAPISI: VERIFIED_PLAYER_INPUTS_ELIGIBLE" if eligible else "UYGUNLUK KAPISI: UNVERIFIED_NO_PLAYER_INPUTS"
    roster_packet = snapshot.get("roster_evidence") or {}
    roster_observations = _roster_rows(roster_packet.get("records"))[0]
    roster_source_line = ("Resmî kadro gözlemi: " + str(len(roster_observations))
                          + " kayıt · Kaynak durumu: " + str(roster_packet.get("status", "VERİ YOK"))
                          + " · Kaynak sayısı: " + str(roster_packet.get("source_count", 0)))
    roster = ("🏥 <b>KADRO / SAKATLIK / ROTASYON</b>\n"
              + html.escape(gate) + "\n"
              + "S1 tarihsel rotasyon: " + ("KANIT VAR" if signals.get("S1") is True else "ADAY HAZIR DEĞİL") + "\n"
              + "S2 koşullu OUT: " + ("KANIT VAR" if signals.get("S2") is True else "ADAY HAZIR DEĞİL") + "\n"
              + "S0_CAL sapma düzeltmesi: " + ("KANIT VAR" if signals.get("S0_CAL") is True else "ADAY HAZIR DEĞİL") + "\n"
              + ("Doğrulanmış oyuncu girdisi uygunluk kapısından geçti." if eligible else
                 "Oyuncu etkisi mevcut tahmine uygulanmadı; veri yok veya kanıt yetersiz."))
    diagnostics = snapshot.get("evidence_diagnostics") or {}
    roster_diag = diagnostics.get("roster") or {}
    rotation_diag = diagnostics.get("rotation") or {}
    market_diag = diagnostics.get("market") or {}
    maturity = roster_diag.get("evidence_maturity") or {}
    pre_signals, invalid_signals = _roster_rows(roster_packet.get("pre_signals"))
    roster += ("\nÖn sinyal havuzu: " + str(len(pre_signals))
               + " | " + html.escape(str(maturity.get("status", "VERİ YOK")))
               + " | " + html.escape(str(maturity.get("tier", "NO_OBSERVATION")))
               + " | maça kalan Δt " + str(maturity.get("delta_seconds", "VERİ YOK")) + " sn")
    for item in pre_signals:                     # every pre-signal; this section is paginated by line
        team_label = item.get("team_abbreviation") or item.get("team_name") or "TAKIM BİLİNMİYOR"
        roster += ("\nÖN SİNYAL · " + html.escape(str(item.get("player") or "Oyuncu kimliği yok"))
            + " (" + html.escape(str(team_label)) + ")"
                   + " | " + html.escape(str(item.get("status") or "DURUM YOK"))
                   + " | " + html.escape(str(item.get("source_status") or "ÖN SİNYAL"))
                   + " | kaynak " + html.escape(_row_sources(item.get("sources")))
                   + " | Δt " + html.escape(str(item.get("delta_seconds", "VERİ YOK"))) + " sn"
                   + " | model etkisi YOK")
    if invalid_signals:
        roster += f"\nGeçersiz biçimli ön sinyal kaydı: {invalid_signals} · gösterilmedi, sayılmadı · model etkisi YOK"
    roster += ("\nÖn sinyaller ayrı inceleme kuyruğunda tutulur; S1/S2/S0_CAL uygunluk bayraklarına otomatik terfi etmez. "
               "Teyitli oyuncu kimliği, resmî saat, rotasyon ve kalibrasyon kapıları korunur.")
    rejected_team_rows = roster_diag.get("cross_team_rejected_count")
    if type(rejected_team_rows) is int:
        roster += "\nMaç dışı takım kayıtları reddedildi: " + str(rejected_team_rows)
    roster_status = str(roster_diag.get("error_code") or roster_packet.get("status", "UNKNOWN"))
    if roster_status == "ROSTER_SOURCE_NOT_CONFIGURED_FOR_LEAGUE":
        roster_line = ("\nKadrolar: bu lig için kadro/sakatlık kaynağı bağlı değil · oyuncu verisi toplanmadı ("
                       + html.escape(roster_status) + ")")
    else:
        roster_line = ("\nKadrolar: " + html.escape(str(roster_diag.get("outcome", "NOT_RECORDED")))
                       + " | " + html.escape(roster_status))
    official_lines = ("\nResmî PDF: " + html.escape(str(roster_diag.get("official_extraction_status") or
                    ("PDF_NOT_REACHED" if not roster_diag.get("official_report_discovered") else "EXTRACTION_STATUS_NOT_RECORDED")))
               + " | eşleşen satır " + str(roster_diag.get("official_fixture_rows", 0))
               + " | saat doğrulandı " + ("EVET" if roster_diag.get("official_pdf_clock_verified") is True else "HAYIR")
               + " | aday engeli " + html.escape(str(roster_diag.get("candidate_block_reason") or "YOK"))
               + "\nResmî kaynak aşaması: " + html.escape(str(roster_diag.get("official_stage") or "NOT_RECORDED"))
               + " | kod: " + html.escape(str(roster_diag.get("official_code") or "YOK"))
               + " | HTTP: " + html.escape(str(roster_diag.get("official_http_status") or "YOK"))
               + " | keşif: " + html.escape(str(roster_diag.get("official_discovery_mode") or "YOK"))
               + _player_gate_line(roster_diag))
    # Result of ESPN's injury-list request in this process; live diagnosis, not part of the seal.
    from hybrid_engine.roster_participation import listing_text
    espn_line = ("\nESPN kadro isteği (canlı tanı, mühürde değil): "
                 + html.escape(listing_text((roster_participation or {}).get("listing"))))
    roster += ("\n<b>KANIT KABUL/RET TANISI</b>" + roster_line
               + (espn_line + official_lines if str(snapshot.get("league") or "").upper() == "NBA" else "")
               + "\nRotasyon: " + html.escape(str(rotation_diag.get("outcome", "NOT_RECORDED")))
               + f" | aday {rotation_diag.get('candidates_before', 0)} → {rotation_diag.get('candidates_after', 0)}"
               + " | neden " + html.escape(str(rotation_diag.get("error_code") or "YOK"))
               + "\nPiyasa: " + html.escape(str(market_diag.get("outcome", "NOT_RECORDED")))
               + f" | kabul {market_diag.get('accepted', 0)} | ret {market_diag.get('rejected', 0)}"
               + " | " + html.escape(str(market_diag.get("error_code") or market_diag.get("status", "UNKNOWN"))))
    seal_line=next((line for line in timeline_info.splitlines() if line.startswith("Arşiv SHA-256: ")), "")
    seal_value=seal_line.split(": ",1)[1] if seal_line else ""
    receipt_line=next((line for line in timeline_info.splitlines() if line.startswith("Arşiv commit makbuzu: ")), "")
    seal_verified=(receipt_line == "Arşiv commit makbuzu: DOĞRULANDI"
        and seal_value == digest(snapshot) and bool(seal_value))
    archive = ("🗃 <b>İLK TAHMİN — ARŞİV</b>\n"
               "Gösterilen kayıt, analiz servisinin döndürdüğü aynı snapshot'tır.\n"
               f"Lig: {html.escape(league)}\n"
               f"Fixture: {html.escape(str(snapshot.get('fixture_id', 'BİLİNMİYOR')))}\n"
               f"Kayıt SHA-256: {html.escape(str(record_sha or 'KALICI TAHMİN KAYDI YOK'))}\n"
               + (html.escape(timeline_info) if timeline_info else "İlk arşiv zamanı: VERİ YOK.")
               + ("\nDeğişmez commit makbuzu: DOĞRULANDI" if seal_verified else "\nDeğişmez commit makbuzu: VERİ YOK")
               + "\nOrijinal snapshot değiştirilmedi; arşiv kaydı yeniden yazılmadı.")
    diagnostics = snapshot.get("evidence_diagnostics") or {}
    model_sources = diagnostics.get("model_sources") or {}
    evidence_sources = diagnostics.get("sources") or {}
    identity = snapshot.get("prediction_identity") or {}
    v341 = snapshot.get("v341_evidence") or {}
    audit = ("🛡 <b>MODEL / KAYNAK</b>\n"
             f"Lig: {html.escape(league)}\nModel: {html.escape(model)}\n"
             f"Model SHA: {html.escape(model_digest)}\nFixture sağlayıcısı: {html.escape(source)}\n"
             + "Model tarihsel girdileri: " + html.escape(str(model_sources.get("status", "VERİ YOK")))
             + " | " + _source_count_text(model_sources.get("sources"))
             + "\nÇok kaynaklı kanıt havuzu: " + html.escape(str(evidence_sources.get("status", "VERİ YOK")))
             + " | " + _source_count_text(evidence_sources.get("sources"),
                                          _queried_label(snapshot, evidence_sources.get("sources")))
             + " · veri vermeyenler dahil; bağımsız doğrulama değildir"
             + f"\nKaynak sayım üst sınırı: {MAX_EVIDENCE_SOURCES} · sorgulanan kaynak listesi değildir"
             + "\nVeri veren kaynaklar: " + _delivered_text(snapshot)
             + "".join("\n" + html.escape(str(line)) for line in live_audit_lines)
             + "\nModel güveni: NOT_CALIBRATED · OUT_OF_SAMPLE_NOT_VERIFIED · CLV_NOT_VERIFIED · 100 fit + 100 ayrık audit tamamlanmadan güven endeksi üretilmez.\n"
             + "Risk görünümü: periyot varyansı ve P05–P95 dağılım genişliği ham tanı metrikleridir; kalibre risk olasılığı değildir.\n"
             + "Yalnızca doğrulanmış V1/V3 kapsamı etkinleştirilir.\n"
             + "Tahmin motoru: " + html.escape(str(identity.get("prediction_engine") or "IDENTITY_UNVERIFIED")) + "\n"
             + "Model kimliği: " + html.escape(str(identity.get("model_id") or "TANIMLI DEĞİL")) + "\n"
             + "Kimlik doğrulaması: " + html.escape(str(identity.get("identity_status") or "LEGACY_IDENTITY")) + "\n"
             + "V3.4.1 yayın durumu: " + html.escape(str(snapshot.get("v341_publication_status") or v341.get("model_status") or "NOT_READY")) + "\n"
             + "V3.4.1 model input SHA-256: " + html.escape(str(v341.get("model_input_sha256") or "TANIMLI DEĞİL · ADAPTER MODEL GİRDİSİNİ SUNMUYOR")) + "\n"
             + "V3.4.1 evidence input SHA-256: " + html.escape(str(v341.get("evidence_input_sha256") or v341.get("input_sha256") or "VERİ YOK")) + "\n"
             + "V3.4.1 evidence payload SHA-256: " + html.escape(str(v341.get("evidence_payload_sha256") or "VERİ YOK")) + "\n"
             + "Snapshot SHA-256: " + html.escape(digest(snapshot)) + "\n"
             + "Arşiv zamanları ve commit makbuzları: 🗃 İlk Tahmin — Arşiv bölümünde.")
    return {
        "period": _periods(snapshot),
        "ranges": _ranges(snapshot),
        "market": market,
        "audit": audit,
        "roster": roster,
        "archive": archive,
    }


def _five_card_blocks(snapshot,timeline_info,archived_readonly=False,roster_participation=None):
    prediction=snapshot.get("prediction") or {}
    layer=prediction.get("multilayer") or {}
    profile=layer.get("historical_profile") or {}
    decision=layer.get("market_decision") or {}
    market_label=_canonical_market_label(snapshot)
    market_verified=(decision.get("market_verified") is True
        and market_label in {"TEK KAYNAK","ÇOKLU KAYNAK DOĞRULANDI"}
        and bool(snapshot.get("market_snapshot")))
    numeric=lambda value:type(value) in (int,float)
    show=lambda value,precision=2:(f"{float(value):.{precision}f}" if numeric(value) else "VERİ YOK")
    home,away=prediction.get("home"),prediction.get("away")
    total,margin=prediction.get("total"),prediction.get("margin")
    home_name=html.escape(str((snapshot.get("home") or {}).get("official_name","Ev sahibi")))
    away_name=html.escape(str((snapshot.get("away") or {}).get("official_name","Deplasman")))
    league_name=html.escape(str(snapshot.get("league") or "UNKNOWN"))
    covariance=layer.get("covariance_simulation") or {}
    simulation=prediction.get("simulation") or {}
    quantiles=simulation.get("total_quantiles") or {}
    sim_count=covariance.get("simulations")
    if type(sim_count) is not int:sim_count=simulation.get("simulations")
    heading="3/5 · 🎲 10.000 SİMÜLASYON & DAĞILIM RİSKİ" if sim_count==10000 else "3/5 · 🎲 SİMÜLASYON & DAĞILIM RİSKİ"
    gate="Karar kapısı: "+html.escape(str(decision.get("decision","LEAN — PLAY DEĞİL")))+" · NOT_CALIBRATED"
    # Faz 2.3: the decision gate and its labels come first, the score in two short lines; nothing is dropped.
    card1=["<b>1/5 · 🏀 ANA MAÇ ÖZETİ</b>",league_name,f"<b>{home_name} – {away_name}</b>",gate,
        f"<b>Beklenen skor: {show(home)} – {show(away)}</b>",
        f"Toplam: {show(total)} · Ev marjı: {show(margin)}"]
    warning=_roster_warning(snapshot,roster_participation)
    # Roster uncertainty the model does not see stands next to every position relative to the market.
    position=lambda text: _with_roster(text,warning)
    margin_position=lambda text: _with_roster(text,warning,"short")
    if warning:card1.extend(_roster_warning_lines(warning)[:1])
    espn_lines=_market_line_comparison(snapshot,total,margin) if numeric(total) and numeric(margin) else {}
    total_view=None if market_verified else _total_only_view(snapshot,total)
    provider_view=None if market_verified or total_view or espn_lines else _per_provider_total_view(snapshot,total)
    handicap_note=None if market_verified else _handicap_unverified_note(snapshot)
    if market_verified and numeric(total) and numeric(decision.get("market_total")):
        delta=float(total)-float(decision["market_total"])
        card1.append(f"Piyasa toplam farkı: {delta:+.2f} sayı · "+position(_direction_text(delta)))
    elif espn_lines:
        card1.append(f"TEK KAYNAK (ESPN) · KALİBRE DEĞİL | Toplam farkı {espn_lines['total_delta']:+.2f} · {position(espn_lines['total_direction'])}")
    elif total_view:
        card1.append(f"Piyasa toplam farkı: {total_view['delta']:+.2f} sayı · {position(total_view['direction'])} · "
                     +html.escape(market_label)+" ("+html.escape(", ".join(total_view["providers"]))+") · KALİBRE DEĞİL")
    elif provider_view:
        card1.append("Piyasa toplamı (aynı barem teyidi yok): "+html.escape(provider_view["text"])+" · "
                     +(position(provider_view["direction"])+" · KALİBRE DEĞİL" if provider_view["direction"]
                       else "model baremler arasında; yön türetilmedi."))
    else:card1.append("Piyasa toplam yönü: VERİ YOK · yön türetilmedi.")
    if (market_verified and numeric(total) and numeric(decision.get("market_total"))) or espn_lines or total_view or provider_view:
        card1.append(_scope_line(snapshot))
    implied=decision.get("market_implied_home_margin")
    if market_verified and numeric(margin) and numeric(implied):
        edge=float(margin)-float(implied)
        card1.append(f"Piyasa handikapına göre: {edge:+.2f} sayı · "+margin_position(_margin_text(edge)))
    elif espn_lines:
        card1.append(f"TEK KAYNAK (ESPN) · KALİBRE DEĞİL | Handikap farkı {espn_lines['margin_delta']:+.2f} · {margin_position(espn_lines['handicap_direction'])}")
    elif handicap_note:card1.append("Piyasa handikap tarafı: "+html.escape(handicap_note)+" · taraf türetilmedi.")
    else:card1.append("Piyasa handikap tarafı: VERİ YOK · taraf türetilmedi.")
    period_selection = _period_selection_text(profile)
    card1.extend([period_selection,
        "Çok katmanlı periyot: "+("AKTİF" if layer else "bu kayıtta VERİ YOK")])
    if archived_readonly:card1.append("<b>YENİ TAHMİN ÜRETİLMEDİ · ARŞİV OKUMASI</b>")

    quarters=prediction.get("quarters") or {};qh=quarters.get("home") or [];qa=quarters.get("away") or []
    halves=prediction.get("halves") or {};card2=["<b>2/5 · 📊 PERİYOT & DEVRE KIRILIMI</b>"]
    half_parts=[]
    for label,index in (("1H",0),("2H",1)):
        start=index*2
        if len(qh)>=start+2 and len(qa)>=start+2:half_parts.append(f"{label} {show(sum(qh[start:start+2]))} – {show(sum(qa[start:start+2]))}")
        elif len(halves.get("home") or [])>index and len(halves.get("away") or [])>index:half_parts.append(f"{label} {show(halves['home'][index])} – {show(halves['away'][index])}")
        else:half_parts.append(f"{label} VERİ YOK")
    card2.append(" · ".join(half_parts))
    matchup_rows = {
        str(row.get("period")): row
        for row in profile.get("matchup") or []
        if isinstance(row, dict) and row.get("period")
    }
    # One monospace table (Faz 2.3): the same values at the same precision; a missing value is "—"
    # in the table and named below as VERİ YOK, never filled in.
    periods=("1Q","2Q","3Q","4Q");missing=[]
    def cell(value,precision,name):
        if numeric(value):return f"{float(value):>7.{precision}f}"
        missing.append(name);return f"{'—':>7}"
    table=["    "+"".join(f"{p:>7}" for p in periods),
        "EV  "+"".join(cell(qh[i] if len(qh)>i else None,2,f"{periods[i]} ev") for i in range(4)),
        "DEP "+"".join(cell(qa[i] if len(qa)>i else None,2,f"{periods[i]} dep") for i in range(4)),
        "S/G "+"".join(cell((matchup_rows.get(p) or {}).get("signal_to_noise"),3,f"{p} S/G") for p in periods),
        "VAR "+"".join(cell((matchup_rows.get(p) or {}).get("margin_variance"),2,f"{p} varyans") for p in periods)]
    card2.append("<pre>"+html.escape("\n".join(table))+"</pre>")
    if missing:card2.append("VERİ YOK: "+", ".join(missing))
    card2.append("S/G: sinyal/gürültü · VAR: gözlenen fark varyansı (risk tanısı, olasılık değil)")
    card2.append(period_selection)
    rest=layer.get("rest_adjustment") or {}
    for side,label in (("home","Ev"),("away","Dep")):
        item=rest.get(side) or {}
        if item.get("rest_days") is not None:
            card2.append(f"{label} dinlenme: {item.get('rest_days')} gün"+(" · B2B" if item.get("b2b") is True else ""))
        else:
            card2.append(f"{label} dinlenme: VERİ YOK")
    card2.append("NOT_CALIBRATED · Periyot projeksiyonları kalibre olasılık değildir.")

    card3=["<b>"+heading+"</b>","Kayıtlı simülasyon sayısı: "+(f"{sim_count:,}" if type(sim_count) is int else "VERİ YOK")]
    keys=("p05","p25","p50","p75","p95")
    shown=[f"{k.upper()} "+(f"{float(quantiles[k]):>7.2f}" if numeric(quantiles.get(k)) else f"{'—':>7}") for k in keys]
    band=["   ".join(shown[i:i+2]) for i in range(0,len(shown),2)]      # P05 P25 / P50 P75 / P95, same order
    card3.append("Toplam sayı dağılımı:")
    card3.append("<pre>"+html.escape("\n".join(band))+"</pre>")
    absent=[k.upper() for k in keys if not numeric(quantiles.get(k))]
    if absent:card3.append("VERİ YOK: "+", ".join(absent))
    p05,p50,p95=quantiles.get("p05"),quantiles.get("p50"),quantiles.get("p95")
    if all(numeric(v) for v in (p05,p50,p95)) and p95>=p05 and p50>0:
        width=float(p95)-float(p05);card3.append(f"P05–P95 genişliği: {width:.2f} sayı · P50'nin %{100*width/float(p50):.1f}'i")
    else:card3.append("P05–P95 genişliği: VERİ YOK · hesaplanmadı")
    counts=covariance.get("scenario_counts") or {};simulations=covariance.get("simulations")
    if type(simulations) is int and simulations>0 and counts and all(type(v) is int and v>=0 for v in counts.values()) and sum(counts.values())==simulations:
        labels={"TEMEL_KONTROL":"Temel Kontrol","KOPARMA":"Koparma","DIRENIS_SON_TOP":"Son Top"}
        card3.append("Senaryo payları (model simülasyonu · normal süre · kalibre değil): "
                     +" · ".join(f"{label} %{100*counts[key]/simulations:.1f}" for key,label in labels.items() if key in counts))
    else:card3.append("Senaryo yüzdeleri: VERİ YOK · sayaç toplamı doğrulanmadı")
    card3.append("NOT_CALIBRATED · OUT_OF_SAMPLE_NOT_VERIFIED · Dağılım bandı kalibre hata olasılığı değildir.")

    quotes=snapshot.get("market_snapshot") or []
    sources=((snapshot.get("evidence_diagnostics") or {}).get("market") or {}).get("source_summary") or {}
    card4=["<b>4/5 · 📈 PİYASA REFERANSI</b>","Piyasa: "+html.escape(str(market_label)),
        "Aktif teklif: "+(str(len(quotes)) if quotes else "VERİ YOK")+" · Kaynak: "+html.escape(", ".join(sources.get("sources") or []) or "VERİ YOK")]
    market_total=decision.get("market_total")
    espn_lines=_market_line_comparison(snapshot,total,margin) if numeric(total) and numeric(margin) else {}
    if market_verified and numeric(total) and numeric(market_total):
        card4.append(f"Toplam · Model {float(total):.2f} | Piyasa {float(market_total):.2f} | Fark {float(total)-float(market_total):+.2f}")
        card4.append("Yön: "+position(_direction_text(float(total)-float(market_total))))
    elif espn_lines:
        card4.append(f"Toplam · Model {float(total):.2f} | ESPN {espn_lines['total_line']:.2f} | Fark {espn_lines['total_delta']:+.2f} · {position(espn_lines['total_direction'])}")
        card4.append("TEK KAYNAK (ESPN) · KALİBRE DEĞİL")
    elif total_view:
        card4.append(f"Toplam · Model {float(total):.2f} | Piyasa ({html.escape(', '.join(total_view['providers']))}) "
                     f"{total_view['line']:.2f} | Fark {total_view['delta']:+.2f}")
        card4.append("Yön: "+position(total_view["direction"])+" · "+html.escape(market_label)+" · KALİBRE DEĞİL")
    elif provider_view:
        card4.append(f"Toplam · Model {float(total):.2f} | "+html.escape(provider_view["text"])+f" | Fark {provider_view['delta']}")
        card4.append("Yön: "+(position(provider_view["direction"])+" · AYNI BAREM TEYİDİ YOK · KALİBRE DEĞİL" if provider_view["direction"]
                              else "model baremler arasında; yön türetilmedi · AYNI BAREM TEYİDİ YOK"))
    else:card4.append("Toplam çizgisi/farkı: VERİ YOK · yön türetilmedi.")
    if (market_verified and numeric(total) and numeric(market_total)) or espn_lines or total_view or provider_view:
        card4.append(_scope_line(snapshot))
    market_spread=decision.get("market_spread")
    if market_verified and numeric(margin) and numeric(market_spread):
        card4.append(f"Marj · Model {float(margin):+.2f} | ham ev handikap çizgisi {float(market_spread):+.2f}")
    elif espn_lines:
        card4.append(f"Handikap · Model ev marjı {float(margin):+.2f} | ESPN ev handikapı {espn_lines['home_handicap_line']:+.2f} | piyasa ima ev marjı {espn_lines['market_implied_home_margin']:+.2f} | fark {espn_lines['margin_delta']:+.2f} · {margin_position(espn_lines['handicap_direction'])}")
        card4.append("TEK KAYNAK (ESPN) · KALİBRE DEĞİL")
    elif handicap_note:card4.append("Handikap karşılaştırması: "+html.escape(handicap_note)+"; taraf türetilmedi.")
    else:card4.append("Handikap karşılaştırması: VERİ YOK.")
    for key,label in (("p_fair_total_over","No-vig ÜST (piyasa olasılığı)"),("p_fair_home_cover","No-vig ev handikap (piyasa olasılığı)")):
        value=decision.get(key)
        if market_verified and numeric(value):card4.append(f"{label}: %{100*value:.1f}")
        elif key=="p_fair_total_over" and total_view and numeric(value):
            card4.append(f"{label}: %{100*value:.1f} ({total_view['books']} eşleşmiş fiyat çifti · tek pazar)")
        else:card4.append(f"{label}: VERİ YOK")
    if not quotes:card4.append("Piyasa yok; oran veya yön üretilmedi.")
    card4.append("LEAN — PLAY DEĞİL · NOT_CALIBRATED · CLV_NOT_VERIFIED")

    assessment=snapshot.get("player_input_assessment") or {};roster=snapshot.get("roster_evidence") or {}
    records,invalid_records=_roster_rows(roster.get("records"))
    pre_signals,invalid_signals=_roster_rows(roster.get("pre_signals"))
    card5=["<b>5/5 · 🏥 KADRO / SAKATLIK / KALİBRASYON</b>","Oyuncu uygunluğu: "+html.escape(str(assessment.get("status","UNVERIFIED_NO_PLAYER_INPUTS")))]
    listed=0
    # A record repeating any pre-signal (shown or not) is not a separate entry.
    signal_keys={(str(item.get("player") or "Oyuncu kimliği yok").casefold(), str(item.get("status") or "DURUM YOK").upper())
                 for item in pre_signals}
    for item in pre_signals[:CARD_ROSTER_LIMIT]:
        player=str(item.get("player") or "Oyuncu kimliği yok")
        status=str(item.get("status") or "DURUM YOK").upper()
        sources=_row_sources(item.get("sources")) or "VERİ YOK"
        source_status=str(item.get("source_status") or "ÖN SİNYAL")
        team_label=item.get("team_abbreviation") or item.get("team_name") or "TAKIM BİLİNMİYOR"
        card5.append("Ön Sinyal · "+html.escape(player)+" ("+html.escape(str(team_label))+") · "+html.escape(status)
            +" · "+html.escape(source_status)+" · kaynak "+html.escape(sources)+" · model etkisi YOK")
        listed+=1
    skipped_records=0
    for item in records:
        status=str(item.get("status") or "").upper()
        raw_player=item.get("player_name") or item.get("player")
        if not raw_player and pre_signals:
            continue
        player=str(raw_player or "Oyuncu kimliği yok")
        if status in {"OUT","DOUBTFUL","QUESTIONABLE","PROBABLE","GTD","DAY-TO-DAY"} and (player.casefold(),status) not in signal_keys:
            if listed>=CARD_ROSTER_LIMIT:
                skipped_records+=1
                continue
            card5.append("Oyuncu: "+html.escape(player)+" · "+html.escape(status)+" · kaynak "+html.escape(str(item.get("source") or "VERİ YOK")))
            listed+=1
    if listed==0:card5.append("Oyuncu / ön sinyal kaydı: VERİ YOK")
    hidden=pre_signals[CARD_ROSTER_LIMIT:]
    if hidden or skipped_records:
        # The card keeps its limit (one Telegram block); what it leaves out is said, never dropped silently.
        parts=[]
        if hidden:
            names=[html.escape(str(item.get("player") or "Oyuncu kimliği yok"))+" ("
                   +html.escape(str(item.get("team_abbreviation") or item.get("team_name") or "TAKIM BİLİNMİYOR"))+")"
                   for item in hidden[:CARD_HIDDEN_NAMES]]
            more=len(hidden)-CARD_HIDDEN_NAMES
            parts.append(f"Gösterilen ön sinyal {CARD_ROSTER_LIMIT}/{len(pre_signals)} · gösterilmeyen {len(hidden)}: "
                         +", ".join(names)+(f" +{more}" if more>0 else "")+" · tamamı KADRO bölümünde")
        if skipped_records:
            parts.append(f"kart sınırı nedeniyle gösterilmeyen kadro kaydı: {skipped_records}")
        card5.append(" · ".join(parts)+" · model etkisi YOK")
    if warning:card5.append(_roster_warning_lines(warning,detail=False)[1])
    if invalid_signals or invalid_records:
        card5.append("Geçersiz biçimli kayıt gösterilmedi: ön sinyal "+str(invalid_signals)
                     +" · kadro "+str(invalid_records)+" · model etkisi YOK")
    adjustment=layer.get("injury_rotation") or {}
    effects=[]
    for side in ("home","away"):
        item=adjustment.get(side) or {}
        raw=item.get("raw_quarters") or []
        adjusted=item.get("adjusted_quarters") or []
        if len(raw)==4 and len(adjusted)==4 and all(numeric(v) for v in raw+adjusted):
            effects.append(sum(adjusted)-sum(raw))
    if len(effects)==2:
        effect=sum(effects)
        if abs(effect)<1e-9 and assessment.get("eligible") is not True:
            reason=str(assessment.get("status") or
                (adjustment.get("home") or {}).get("status") or "UNVERIFIED_NO_PLAYER_INPUTS")
            card5.append("Skor etkisi: 0.0 · model_input=False; doğrulanmış oyuncu girdisi yok ("+html.escape(reason)+").")
        else:
            card5.append(f"Skor etkisi (ev + dep): {effect:+.2f} sayı · kayıtlı ham/revize periyot farkı.")
    elif assessment.get("eligible") is not True:
        reason=str(assessment.get("status") or
            (adjustment.get("home") or {}).get("status") or "UNVERIFIED_NO_PLAYER_INPUTS")
        card5.append("Skor etkisi: 0.0 · model_input=False; doğrulanmış oyuncu girdisi uygulanmadı ("+html.escape(reason)+").")
    else:
        card5.append("Skor etkisi: VERİ YOK · kayıtlı ham/revize periyot farkı bulunmuyor.")
    identity=snapshot.get("prediction_identity") or {}
    v341=snapshot.get("v341_evidence") or {}
    card5.append("Tahmin motoru: "+html.escape(str(identity.get("prediction_engine") or "IDENTITY_UNVERIFIED"))
        +" · Model kimliği: "+html.escape(str(identity.get("model_id") or "TANIMLI DEĞİL"))
        +" · "+html.escape(str(identity.get("identity_status") or "LEGACY_IDENTITY"))
        +" · V3.4.1 yayın durumu: "+html.escape(str(snapshot.get("v341_publication_status") or v341.get("model_status") or "NOT_READY")))
    stored_calibration=snapshot.get("calibration_status")
    # Only a known status is shown; anything else can never read as calibrated.
    card5.append("Kalibrasyon: NOT_CALIBRATED"+("" if stored_calibration in (None,)+CALIBRATION_STATUSES
                 else " · kayıttaki kalibrasyon değeri tanınmadı (CALIBRATION_STATUS_UNRECOGNIZED)"))
    evidence=(snapshot.get("evidence_diagnostics") or {}).get("sources") or {}
    inventory=_unique_upstreams(evidence.get("sources") or [])
    iddaa_label=_queried_label(snapshot, inventory)
    card5.append("Veri veren kaynaklar: "+_delivered_text(snapshot))
    card5.append("Sorgulanan kaynak envanteri: "+(_source_count_text(inventory, iddaa_label)+f" (sayım üst sınırı {MAX_EVIDENCE_SOURCES})"
                                                 if inventory or iddaa_label else "VERİ YOK")
        +" · veri vermeyenler dahil; bağımsız doğrulama değildir")
    card5.extend(["<b>İLK TAHMİN — ARŞİV MÜHRÜ</b>","Snapshot SHA-256: "+html.escape(digest(snapshot)),
        html.escape(timeline_info) if timeline_info else "İlk arşiv zamanı / değişmez commit makbuzu: VERİ YOK"])
    return ["\n".join(card) for card in (card1,card2,card3,card4,card5)]


def present(report, cache, chat_id, timeline_info="", roster_participation=None):
    """Attach a cached five-card summary and read-only detail keyboard."""
    if not isinstance(report,dict):return report
    archived_readonly=(report.get("status")=="ABSTAIN" and report.get("archived_snapshot") is True
        and isinstance(report.get("snapshot"),dict) and isinstance(report["snapshot"].get("prediction"),dict))
    unavailable=report.get("status")=="ABSTAIN" and not archived_readonly
    if unavailable:
        league=str(report.get("requested_league") or "UNKNOWN")
        snapshot={"league":league,"fixture_id":"NOT_CREATED","prediction":{},"home":{},"away":{},
            "model_version":"NOT_CONFIGURED","model_digest":"NOT_AVAILABLE","provider":"NOT_VERIFIED"}
    else:
        if report.get("status")!="ANALYSIS_OK" and not archived_readonly:return report
        snapshot=report.get("snapshot")
        if not isinstance(snapshot,dict) or not isinstance(snapshot.get("prediction"),dict):return report
        league=str(snapshot.get("league") or "UNKNOWN")
    if unavailable:
        summary=("🏀 <b>ZEYNAL | "+html.escape(league)+" ANALİZ</b>\n"
            "<b>TAHMİN ÜRETİLMEDİ</b> · "+html.escape(str(report.get("html") or "VERİ YOK"))
            +"\nDetay düğmeleri yalnızca doğrulanmış kayıtlı veriyi gösterir.")
        summary_parts=split_html(summary,3200);sections=_sections(snapshot,timeline_info,roster_participation=roster_participation)
    else:
        live=report.get("live_provider_diagnostic")
        second=report.get("second_source_diagnostic")
        sections=_sections(snapshot,timeline_info,(live,) if type(live) is str and live and not archived_readonly else (),
            (second,) if type(second) is str and second and not archived_readonly else (),
            roster_participation=roster_participation)
        cards=_five_card_blocks(snapshot,timeline_info,archived_readonly=archived_readonly,
                                roster_participation=roster_participation)
        strength=report.get("strength_block")
        shadow=[strength] if type(strength) is str and strength and not archived_readonly else []
        state=report.get("current_state") if not archived_readonly else None
        now_block=[]
        if state:
            from hybrid_engine.current_state import text as current_text
            now_block=[current_text(snapshot,state)]
        blocks=now_block+cards+shadow
        summary_parts=split_blocks(fit_blocks(blocks,3600),limit=3600);summary="\n\n".join(blocks)
        from hybrid_engine.summary_card_app import card_view
        card=card_view(snapshot,cards,timeline_info,archived_readonly,strength=shadow[0] if shadow else None,
                       strength_values=report.get("strength_values") if shadow else None,current=state)
    pages={key:split_blocks(fit_blocks(value.splitlines(),3200),limit=3200) for key,value in sections.items()}
    token=secrets.token_hex(6)
    entry={"summary":summary if not unavailable else summary_parts[0],"summary_pages":list(summary_parts),"sections":sections,
        "section_pages":pages,"chat_id":chat_id,"tipoff_utc":snapshot.get("fixture_start_utc"),
        "decision_card":False,"league":league,"archived_snapshot":archived_readonly}
    if not unavailable:entry["card_view"]=card
    cache_report(cache,token,entry)
    from hybrid_engine.summary_card_app import with_button
    markup=keyboard(token) if unavailable else with_button(keyboard(token),token,chat_id)
    return dict(report,html_parts=summary_parts,html=summary_parts[0],reply_markup=markup,
        presentation_version="UNIVERSAL_V1_V3_PRODUCTION_UNAVAILABLE" if unavailable
            else "UNIVERSAL_V1_V3_PRODUCTION_V1")


def install(app):
    """Register cache-only zui callbacks for production /analyze reports."""
    from telegram.ext import CallbackQueryHandler

    async def callback(update, context):
        query = update.callback_query
        if query is None:
            return
        parts = (query.data or "").split(":")
        if len(parts) not in (3, 4) or parts[0] != "zui":
            return
        _, token, section = parts[:3]
        raw_page = parts[3] if len(parts) == 4 else "0"
        if not raw_page.isascii() or not raw_page.isdigit():
            await query.answer("Sayfa numarası geçersiz.", show_alert=True)
            return
        page = int(raw_page)
        cache = context.application.bot_data.get("premium_reports", {})
        entry = cache.get(token)
        if not entry or entry.get("chat_id") != update.effective_chat.id:
            await query.answer("Bu raporun oturumu sona erdi. /analyze ile tekrar açın.", show_alert=True)
            return
        if section not in ("summary", "period", "ranges", "market", "audit", "roster", "archive"):
            await query.answer("Bölüm bulunamadı.", show_alert=True)
            return
        try:
            body, count = page_view(entry, section, page, now=int(time.time()))
        except (KeyError, TypeError, ValueError):
            await query.answer("Sayfa bulunamadı.", show_alert=True)
            return
        await query.answer()
        try:
            markup = keyboard(token, section=section, page=page, pages=count)
            if entry.get("card_view"):
                from hybrid_engine.summary_card_app import with_button
                markup = with_button(markup, token, update.effective_chat.id)
            await query.edit_message_text(
                body, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup)
        except Exception as exc:
            if "Message is not modified" not in str(exc):
                raise

    app.add_handler(CallbackQueryHandler(
        callback,
        pattern=r"^zui:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive)(?::[0-9]{1,3})?$",
    ), group=-40)
