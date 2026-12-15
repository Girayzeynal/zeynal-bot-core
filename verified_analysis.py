"""Shared NBA/EuroLeague score analysis from current, pinned native sources."""
import asyncio
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime,timedelta,timezone
import hashlib
import html
import json
import os
import platform
import re
import sqlite3
from pathlib import Path
from statistics import mean,pstdev
from math import isfinite
import time
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from core.team_identity import digest
from core.league_identity import resolve_league
from live_analysis_ledger import LiveAnalysisLedger
from prematch_monte_carlo import PrematchMonteCarloEngine,PrematchSimulationInput
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog
from universal_analysis import UniversalAnalyzeService,render_preflight,require_fresh_source
from verified_history import checked_fetch,nba_history
from hybrid_engine.period_decision_layer import build_period_layer


IST=ZoneInfo('Europe/Istanbul')
MODEL_VERSION='FAZ13_SCORE_MATCHUP_PERIODS_V1_MULTILAYER'
MODEL_DIGEST=digest({f:hashlib.sha256((Path(__file__).parent / f).read_bytes()).hexdigest()
    for f in ('verified_analysis.py','verified_history.py','prematch_monte_carlo.py',
        'hybrid_engine/period_decision_layer.py','hybrid_engine/player_inputs.py','hybrid_engine/player_minutes.py')})
_receipts=ContextVar('analysis_receipts',default=None)


def _europe_catalog_url(league, season_start_year):
    resolved = resolve_league(league)
    competition = resolved.competition_code
    if (resolved.code not in ('EUROLEAGUE', 'EUROCUP') or competition not in ('E', 'U') or
            type(season_start_year) is not int or not 2000 <= season_start_year <= 2100):
        raise ValueError('EUROPE_COMPETITION_CODE_UNCONFIGURED')
    return f'https://api-live.euroleague.net/v2/competitions/{competition}/seasons/{competition}{season_start_year}/games'


def _diagnostic_error_code(exc):
    """Return a bounded, non-sensitive reason code without changing admission."""
    value = str(exc)
    if isinstance(exc, ValueError) and re.fullmatch(r"[A-Z0-9_]{1,80}", value):
        return value
    return type(exc).__name__.upper()


def _admit_market_quotes(observations, target, prediction_generated_at_utc):
    """Return only fixture-bound native quotes available before prediction time."""
    from hybrid_engine.production_markets import odds_quotes
    admitted = []
    rejected = 0
    for observation in observations or []:
        try:
            rows = odds_quotes(observation, target, prediction_generated_at_utc)
            for row in rows:
                payload = row["payload"]
                if (payload.get("fixture_id") != target["fixture_id"] or
                        payload.get("fixture_start_utc") != target["fixture_start_utc"] or
                        payload.get("observed_at_utc", 0) > prediction_generated_at_utc or
                        payload.get("ingested_at_utc", 0) > prediction_generated_at_utc):
                    raise ValueError("MARKET_FIXTURE_OR_GENERATION_CLOCK_MISMATCH")
                admitted.append(row)
        except (ValueError, KeyError, TypeError):
            rejected += 1
    return admitted, rejected


def _admit_espn_market_quotes(receipts, target, prediction_generated_at_utc):
    """Admit only already-cached ESPN scoreboard quotes; never fetch or persist."""
    from hybrid_engine.observed_markets import observe_espn
    admitted = []
    rejected = 0
    provider_fixture_ids = {str(x) for x in target.get("provider_fixture_ids", [])}
    for receipt in receipts or []:
        try:
            if (not isinstance(receipt, dict) or receipt.get("provider") != "ESPN" or
                    receipt.get("status") != "DOCUMENT_RECEIVED" or receipt.get("http_status") != 200 or
                    not isinstance(receipt.get("document"), dict) or
                    digest(receipt["document"]) != receipt.get("document_sha256")):
                raise ValueError("ESPN_MARKET_RECEIPT_INVALID")
            observed = observe_espn(receipt, now_utc=prediction_generated_at_utc)
            for row in observed.get("quotes", []):
                payload = row.get("payload") if isinstance(row, dict) else None
                if not isinstance(payload, dict) or row.get("sha256") != digest(payload):
                    rejected += 1
                    continue
                if (payload.get("league") != target.get("league") or
                        payload.get("season") != target.get("season") or
                        payload.get("fixture_id") != target.get("fixture_id") or
                        str(payload.get("provider_fixture_id")) not in provider_fixture_ids or
                        payload.get("fixture_start_utc") != target.get("fixture_start_utc") or
                        payload.get("home_team_id") != target.get("home_team_id") or
                        payload.get("away_team_id") != target.get("away_team_id") or
                        payload.get("source_url") != receipt.get("source_url") or
                        type(payload.get("observed_at_utc")) is not int or
                        type(payload.get("ingested_at_utc")) is not int or
                        not (0 < payload["observed_at_utc"] <= payload["ingested_at_utc"] <=
                             prediction_generated_at_utc) or
                        prediction_generated_at_utc - payload["observed_at_utc"] > 300 or
                        prediction_generated_at_utc >= target["fixture_start_utc"] - 300):
                    rejected += 1
                    continue
                # Explicit provider identity is required by entity-level consensus.
                # The source remains an observed ESPN feed, not a signed bookmaker
                # quote; settlement_scope and closing_time_verified stay unchanged.
                payload["source_provider"] = "ESPN"
                # ESPN scoreboard offers are full-game markets; the parser emits
                # HOME_HANDICAP only after validating the native home/away line pair.
                payload["period"] = "FULL"
                if payload.get("market") == "HOME_HANDICAP":
                    payload["handicap_orientation_verified"] = True
                row["sha256"] = digest(payload)
                admitted.append(row)
        except (ValueError, KeyError, TypeError, AttributeError):
            rejected += 1
    unique = {}
    for row in admitted:
        unique[row["sha256"]] = row
    return list(unique.values()), rejected


def _iddaa_status_code(message):
    """Map bulletin outcomes without collapsing fixture, market and league failures."""
    if isinstance(message, dict):
        code = message.get('code')
        allowed = {'IDDAA_NO_EXACT_FIXTURE','IDDAA_AMBIGUOUS_FIXTURE',
                   'IDDAA_NO_SUPPORTED_MARKET','IDDAA_MARKET_SCHEMA_UNAVAILABLE',
                   'IDDAA_LEAGUE_IDENTITY_CONFLICT'}
        if code in allowed:
            return code
        message = message.get('message', '')
    value = str(message or '').casefold()
    if 'birden fazla kesin maç adayı' in value:
        return 'IDDAA_AMBIGUOUS_FIXTURE'
    if ('kesin maç eşleşmesi bulunamadı' in value or
            'aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi' in value):
        return 'IDDAA_NO_EXACT_FIXTURE'
    if 'desteklenen aktif market bulunamadı' in value:
        return 'IDDAA_NO_SUPPORTED_MARKET'
    if 'market şeması doğrulanamadı' in value:
        return 'IDDAA_MARKET_SCHEMA_UNAVAILABLE'
    if 'lig kimliği bültende doğrulanamadı' in value:
        return 'IDDAA_LEAGUE_IDENTITY_CONFLICT'
    if 'kaynak beklemede' in value:
        return 'IDDAA_COOLDOWN_OR_BUSY'
    if 'maç başladı' in value:
        return 'IDDAA_PREMATCH_CUTOFF'
    if any(x in value for x in ('kaynak doğrulanamadı', 'bülten alınamadı',
                                'beklenmeyen belge türü', 'kaynak erişim')):
        return 'IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE'
    return 'IDDAA_NO_VERIFIED_EXACT_QUOTE'


def _market_window_clock_views(window):
    """Render the same UTC provider window in TSİ and ET; never alter identity."""
    if not isinstance(window, dict):
        return {}
    result = {}
    for key in ("commenceTimeFrom", "commenceTimeTo"):
        raw = window.get(key)
        if not isinstance(raw, str):
            continue
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if value.tzinfo is None:
                continue
            result[key] = dict(
                utc=value.astimezone(timezone.utc).isoformat(),
                tsi=value.astimezone(IST).isoformat(),
                et=value.astimezone(ZoneInfo("America/New_York")).isoformat())
        except (ValueError, TypeError, OverflowError):
            continue
    return result


def _collect_market_evidence(target, iddaa_bulletin=None, espn_receipts=()):
    """Collect current provider quotes plus already-cached ESPN observations; no new ESPN request."""
    from hybrid_engine.provider_access import shared_provider_access
    from hybrid_engine.provider_bridge import ProviderBridge
    from hybrid_engine.evidence_consensus import summarize_market_coverage
    now = int(time.time())
    if target["fixture_start_utc"] - now <= 300:
        return dict(status="PREMATCH_CUTOFF_REACHED", quotes=[], rejected=0, source_pin=None,
                    prediction_generated_at_utc=now, diagnostics=dict(stage="MARKET_REVIEW",
                    source_summary=summarize_market_coverage([])))
    with TemporaryDirectory(prefix="zeynal-market-memory-") as root:
        from concurrent.futures import ThreadPoolExecutor
        context = dict(target, prediction_generated_at_utc=now)
        def collect_iddaa():
            fallback_quotes=[];fallback_status="NOT_CONFIGURED"
            if iddaa_bulletin is None:return fallback_quotes,fallback_status
            try:
                record=iddaa_bulletin.review(target["league"],context,return_observation=True)
                if isinstance(record,dict):
                    from hybrid_engine.production_markets import iddaa_quotes as parse_iddaa
                    fallback_quotes=parse_iddaa(record,context,target,int(time.time()))
                    fallback_quotes=[q for q in fallback_quotes if
                        q["payload"].get("fixture_id")==target["fixture_id"] and
                        q["payload"].get("fixture_start_utc")==target["fixture_start_utc"] and
                        q["payload"].get("source_provider")=="IDDAA" and
                        type(q["payload"].get("observed_at_utc")) is int and
                        type(q["payload"].get("ingested_at_utc")) is int and
                        0<q["payload"]["observed_at_utc"]<=q["payload"]["ingested_at_utc"]<=int(time.time())]
                    fallback_status="IDDAA_QUOTES_VERIFIED" if fallback_quotes else "NO_EXACT_IDDAA_QUOTES"
                else:
                    failure=getattr(iddaa_bulletin,'last_failure',None)
                    fallback_status=(failure.get('code') if isinstance(failure,dict) and failure.get('code')
                                     else _iddaa_status_code(record))
            except ValueError as exc:
                fallback_status=("CONFLICT" if str(exc) in
                    ("IDDAA_FIXTURE_BINDING","IDDAA_FIXTURE_OR_CLOCK")
                    else "IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE")
            except Exception:
                fallback_status="IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE"
            return fallback_quotes,fallback_status
        bridge = ProviderBridge(shared_provider_access(), root, extended=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            iddaa_future=pool.submit(collect_iddaa)
            report = bridge.collect(context, finalize_prediction_clock=True)
            fallback_quotes,fallback_status=iddaa_future.result()
        generated = report.get("prediction_utc")
        espn_quotes, espn_rejected = _admit_espn_market_quotes(
            espn_receipts, target, generated if type(generated) is int else now)
        pin = report.get("source_pin")
        if not isinstance(pin, str) or len(pin) != 64:
            fallback_quotes.extend(espn_quotes)
            summary=summarize_market_coverage(fallback_quotes)
            from hybrid_engine.evidence_maturity import market_evidence_state
            provider_rows=report.get("providers") or {}
            market_state=market_evidence_state(quotes=fallback_quotes,
                provider_statuses=[provider_rows.get("THE_ODDS_API",{}).get("status"),fallback_status],
                fixture_conflict=any("CONFLICT" in str(provider_rows.get("THE_ODDS_API",{}).get(k,""))
                    for k in ("status","error_codes")))
            provider_sources=[dict(source=k) for k,v in provider_rows.items()
                if v.get("status") not in ("KEY_NOT_AVAILABLE_IN_TEST_PROCESS","NOT_CONFIGURED")]
            odds_failure=provider_rows.get("THE_ODDS_API") or {}
            odds_status=odds_failure.get("status")
            odds_error=(odds_failure.get("error_codes") or [None])[0] or odds_status
            provider_failures=([dict(provider="THE_ODDS_API",status=odds_status,
                error_code=odds_error,http_status=odds_failure.get("http_status"))]
                if odds_status in {"AUTHENTICATION_FAILED","ACCESS_OR_PLAN_DENIED","RATE_LIMITED",
                    "PROVIDER_COOLDOWN","PROVIDER_NETWORK_OR_RESPONSE_ERROR",
                    "PROVIDER_QUOTA_EXHAUSTED","LOCAL_DAILY_REQUEST_BUDGET"} else [])
            return dict(status="VERIFIED_PREMATCH_QUOTES" if fallback_quotes else
                        (odds_status or report.get("status", "MARKET_EVIDENCE_UNAVAILABLE")),
                        quotes=fallback_quotes, rejected=espn_rejected, source_pin=None,
                        prediction_generated_at_utc=generated or now,
                        diagnostics=dict(stage="MARKET_REVIEW",iddaa_status=fallback_status,
                            iddaa_failure=getattr(iddaa_bulletin,'last_failure',None) if iddaa_bulletin is not None else None,
                            source_summary=summary,market_state=market_state,
                            provider_sources=provider_sources+([dict(source="ESPN",status="CACHED_SCOREBOARD_QUOTES",
                                quote_count=len(espn_quotes))] if espn_quotes else []),
                            espn_market_quote_count=len(espn_quotes),espn_market_rejected=espn_rejected,
                            provider_status=odds_status,error_code=None if fallback_quotes else odds_error,
                            provider_failures=provider_failures,
                            http_status=odds_failure.get("http_status"),
                            auth_fallback_status=odds_failure.get("auth_fallback_status")))
        saved = bridge.read_receipt(pin)
        if digest(saved) != pin or saved.get("fixture_id") != target["fixture_id"]:
            raise ValueError("MARKET_REPORT_FIXTURE_OR_HASH_CONFLICT")
        if not isinstance(generated, int) or generated >= target["fixture_start_utc"] - 300:
            return dict(status="PREMATCH_CUTOFF_REACHED", quotes=[], rejected=0, source_pin=pin,
                        prediction_generated_at_utc=generated or now,
                        diagnostics=dict(stage="MARKET_REVIEW",iddaa_status=fallback_status))
        provider = saved.get("providers", {}).get("THE_ODDS_API", {})
        quotes, rejected = _admit_market_quotes(provider.get("observations", []), target, generated)
        quotes.extend(fallback_quotes)
        quotes.extend(espn_quotes)
        rejected += espn_rejected
        fixture_diag = provider.get("fixture_diagnostic")
        summary=summarize_market_coverage(quotes)
        fixture_clock=dict(
            fixture_start_utc=datetime.fromtimestamp(target["fixture_start_utc"],timezone.utc).isoformat(),
            fixture_start_tsi=datetime.fromtimestamp(target["fixture_start_utc"],IST).isoformat(),
            fixture_start_et=datetime.fromtimestamp(target["fixture_start_utc"],ZoneInfo("America/New_York")).isoformat(),
            provider_window_utc=provider.get("discovery_window"),
            provider_window_tsi_et=_market_window_clock_views(provider.get("discovery_window")))
        from hybrid_engine.evidence_maturity import market_evidence_state
        market_state=market_evidence_state(quotes=quotes,
            provider_statuses=[provider.get("status"),fallback_status],
            fixture_conflict=bool(fixture_diag and fixture_diag.get("reason") in
                ("ONLY_REVERSED_PAIR_FOUND","AMBIGUOUS_EXACT_MATCH","MATCHING_TEAMS_DIFFERENT_START")))
        provider_status=provider.get("status")
        provider_error=(provider.get("error_codes") or [None])[0] or (
            provider_status if provider_status in {
                "AUTHENTICATION_FAILED","ACCESS_OR_PLAN_DENIED","RATE_LIMITED",
                "PROVIDER_COOLDOWN","PROVIDER_NETWORK_OR_RESPONSE_ERROR",
                "KEY_NOT_AVAILABLE_IN_TEST_PROCESS","PROVIDER_QUOTA_EXHAUSTED",
                "LOCAL_DAILY_REQUEST_BUDGET"} else None)
        diagnostic = dict(stage="EVENT_DISCOVERY", fixture_clock=fixture_clock, market_state=market_state,
            provider_status=provider_status,
            error_code=provider_error,http_status=provider.get("http_status"),
            auth_fallback_status=provider.get("auth_fallback_status"),
            fixture_reason=(fixture_diag or {}).get("reason"),
            fixture_diagnostic=fixture_diag,
            discovery_window=provider.get("discovery_window"),
            iddaa_status=fallback_status,
            iddaa_failure=getattr(iddaa_bulletin,'last_failure',None) if iddaa_bulletin is not None else None,
            source_summary=summary,
            provider_sources=([dict(source=k) for k,v in saved.get("providers",{}).items()
                if v.get("status") not in ("KEY_NOT_AVAILABLE_IN_TEST_PROCESS","NOT_CONFIGURED")]+
                ([dict(source="ESPN",status="CACHED_SCOREBOARD_QUOTES",quote_count=len(espn_quotes))]
                 if espn_quotes else [])),
            espn_market_quote_count=len(espn_quotes),espn_market_rejected=espn_rejected)
        return dict(status="VERIFIED_PREMATCH_QUOTES" if quotes else provider.get("status", "VERİ YOK"),
                    quotes=quotes, rejected=rejected, source_pin=pin,
                    prediction_generated_at_utc=generated, diagnostics=diagnostic)


def _configured_official_report_archive():
    """Resolve only an existing isolated read-only archive; never traverse /data."""
    configured=os.getenv('NBA_OFFICIAL_REPORT_ARCHIVE')
    if not configured:
        return None
    try:
        from hybrid_engine.data import local_path
        path=local_path(configured)
    except (ValueError,OSError):
        return None
    return path if path.is_dir() else None


def _collect_roster_evidence(target, reviewer=None):
    """League-aware, read-only roster evidence; registration is never availability."""
    league=target.get("league")
    if league in ("EUROLEAGUE","EUROCUP"):
        # The native EuroLeague API has a season-registration directory, not a
        # fixture-time injury/availability feed. Validate the exact official
        # club/season route without issuing extra requests or consuming the
        # shared provider quota/cache/cooldown budget.
        from hybrid_engine.europe_native_roster_source import endpoint as native_roster_endpoint
        context={k:target.get(k) for k in (
            "league","season","fixture_id","provider_fixture_ids","fixture_start_utc",
            "prediction_generated_at_utc","model_digest","home","away")}
        context["original_snapshot_sha256"]=digest(context)
        clubs={}
        for side in ("home","away"):
            club=(target.get(side) or {}).get("provider_id")
            try:
                clubs[side]=dict(status="EXACT_NATIVE_REGISTRATION_ROUTE_CONFIGURED",
                    endpoint_template=native_roster_endpoint(league,target.get("season"),club))
            except (TypeError,ValueError):
                clubs[side]=dict(status="OFFICIAL_CLUB_CODE_UNVERIFIED")
        return dict(status="ROSTER_SOURCE_CONFIGURED_REGISTRATION_ONLY",
            fixture_id=target.get("fixture_id"),
            prediction_generated_at_utc=target.get("prediction_generated_at_utc"),
            original_snapshot_sha256=context["original_snapshot_sha256"],
            records=[],player_candidates=[],pre_signals=[],model_input=False,
            unverified_player_effect=0.0,source_count=0,source_receipts=[],
            diagnostics=dict(stage="ROSTER_REVIEW",outcome="COMPLETED",
                source_adapter="EUROLEAGUE_NATIVE_SEASON_REGISTRATION",
                source_scope="SEASON_REGISTRATION_NOT_MATCH_AVAILABILITY",
                team_routes=clubs,source_observation="NOT_QUERIED_SHARED_BUDGET_PRESERVED",
                availability_status="UNVERIFIED_NO_PLAYER_INPUTS",
                model_input=False,unverified_player_effect=0.0,
                fixture_id=target.get("fixture_id"),
                prediction_generated_at_utc=target.get("prediction_generated_at_utc"),
                original_snapshot_sha256=context["original_snapshot_sha256"]))
    if league != "NBA":
        return dict(status="ROSTER_SOURCE_NOT_CONFIGURED_FOR_LEAGUE",records=[],
            player_candidates=[],pre_signals=[],model_input=False,
            unverified_player_effect=0.0,source_count=0,source_receipts=[],
            diagnostics=dict(stage="ROSTER_REVIEW",outcome="NOT_CONFIGURED",
                league=league,availability_status="UNVERIFIED_NO_PLAYER_INPUTS",
                model_input=False,unverified_player_effect=0.0))
    if reviewer is None:
        raise ValueError("NBA_ROSTER_REVIEWER_REQUIRED")
    from hybrid_engine.current_roster import PREFIX, team_key, _NBA_ABBREVIATIONS
    from hybrid_engine.roster_evidence import assess_roster_evidence
    context = {k: target[k] for k in (
        "league", "season", "fixture_id", "provider_fixture_ids", "fixture_start_utc",
        "prediction_generated_at_utc", "model_digest", "home", "away")}
    context["original_snapshot_sha256"] = digest(context)
    review = reviewer.review(context)
    receipts = review.get("sources", [])
    espn_receipt = next((x for x in receipts if x.get("url") == PREFIX+"summary?event="+target["provider_fixture_ids"][0]), None)
    official = review.get("official_report") or {}
    pdf_receipt = next((x for x in receipts if x.get("url") == official.get("source_url")), None)
    normalized = []
    paired = {}
    # Defense in depth: a fixture packet may contain only the exact two ESPN
    # team identities already bound by preflight. Never let a third team's
    # injury row enter assessment, consensus, candidates or preliminary UI.
    allowed_team_ids = {str(target[side].get("provider_id")) for side in ("home", "away")}
    allowed_team_ids.discard("None")
    allowed_team_names = {
        str(target[side].get("provider_id")): team_key(target[side]["official_name"])
        for side in ("home", "away")
        if (str(target[side].get("provider_id")) in allowed_team_ids
            and isinstance(target[side].get("official_name"), str)
            and target[side]["official_name"].strip())
    }
    allowed_team_display_names = {
        str(target[side].get("provider_id")): target[side]["official_name"]
        for side in ("home", "away")
        if str(target[side].get("provider_id")) in allowed_team_ids
        and isinstance(target[side].get("official_name"), str)
    }
    allowed_team_abbreviations = {
        team_id: _NBA_ABBREVIATIONS.get(allowed_team_names[team_id])
        for team_id in allowed_team_names
    }
    cross_team_rejected_count = 0
    status_names = {"Out": "OUT", "Doubtful": "DOUBTFUL", "Questionable": "QUESTIONABLE",
                    "Probable": "PROBABLE", "Available": "AVAILABLE"}
    for row in review.get("records", []):
        row_team_id = str(row.get("team_id"))
        row_team_name = row.get("team_name")
        # Bind both the provider team ID and, when supplied, the source team
        # name to the exact preflight fixture side. This catches a stale or
        # mis-associated player row even when its team ID was copied wrongly.
        if (row_team_id not in allowed_team_ids or
                (isinstance(row_team_name, str) and row_team_name.strip() and
                 team_key(row_team_name) != allowed_team_names.get(row_team_id))):
            cross_team_rejected_count += 1
            continue
        source = row.get("source")
        receipt = espn_receipt if source == "ESPN" else pdf_receipt if source == "NBA_OFFICIAL_PDF" else None
        if not receipt or not receipt.get("body_sha256") or not receipt.get("url"):
            continue
        status = status_names.get(row.get("status"))
        published = (row.get("status_updated_at_utc") if source == "ESPN"
                     else official.get("report_timestamp_utc"))
        if status is None or type(published) is not int:
            continue
        item = dict(team_id=row_team_id, team_name=row_team_name,
                    player_id=str(row.get("player_id") or ""),
                    status=status, published_at_utc=published, source_url=receipt["url"],
                    source=source, source_sha256=receipt["body_sha256"],
                    observed_at_utc=receipt.get("observed_at_utc"))
        if source == "NBA_OFFICIAL_PDF" and review.get("official_pdf_clock_verified") is not True:
            continue
        item["official_clock_verified"] = (source == "NBA_OFFICIAL_PDF" and
            review.get("official_pdf_clock_verified") is True)
        item["player_name"] = str(row.get("player_name") or row.get("player_id") or "Kimliği eşleşmeyen oyuncu")
        normalized.append(dict(fixture_id=target["fixture_id"],team_id=item["team_id"],
            team_name=item.get("team_name"),player_id=item["player_id"],
            player_name=item["player_name"],status=item["status"],
            published_at_utc=item["published_at_utc"],source_url=item["source_url"],source=source,
            official_clock_verified=item["official_clock_verified"]))
        if item["player_id"]:
            paired.setdefault((item["team_id"],item["player_id"]),[]).append(item)
    # Source collection completes after initial preflight. Its receipt clock
    # must be included in the actual forecast publication clock.
    evidence_available_at_utc = max(target["prediction_generated_at_utc"],
        review.get("observed_at_utc", target["prediction_generated_at_utc"]))
    assessed = assess_roster_evidence(normalized,
        prediction_utc=evidence_available_at_utc,
        fixture_start_utc=target["fixture_start_utc"],
        home_team_id=str(target["home_team_id"]), away_team_id=str(target["away_team_id"]))
    from hybrid_engine.evidence_consensus import summarize_observations, source_inventory
    source_consensus = summarize_observations(normalized,
        entity_fields=("fixture_id","team_id","player_id"),value_field="status")
    consensus_by_player = {(x["entity"]["fixture_id"],x["entity"]["team_id"],x["entity"]["player_id"]):x
        for x in source_consensus["entities"]}
    candidates = []
    for (team_id, player_id), rows in paired.items():
        consensus = consensus_by_player.get((target["fixture_id"],team_id,player_id),{})
        # Candidate admission is stricter than preliminary display: only an
        # exact same-player, same-status two-source consensus may proceed.
        # Single-source rows remain visible as unconfirmed pre-signals only.
        if consensus.get("status") != "CONSENSUS":
            continue
        by_source = {x["source"]:x for x in rows}
        pdf = by_source.get("NBA_OFFICIAL_PDF")
        espn = by_source.get("ESPN")
        if (not pdf or not espn or pdf["status"] != "OUT" or
                espn["status"] != "OUT" or
                type(pdf["observed_at_utc"]) is not int or
                type(espn["observed_at_utc"]) is not int):
            continue
        corroborated = True
        source_hashes = [pdf["source_sha256"]]
        if corroborated:
            source_hashes.append(espn["source_sha256"])
        candidates.append(dict(fixture_id=target["fixture_id"], team_id=team_id,
            player_id=player_id, status=pdf["status"], model_input=True,
            source_verified=True, source_type="OFFICIAL",
            published_at_utc=max(pdf["published_at_utc"], espn["published_at_utc"]) if corroborated else pdf["published_at_utc"],
            observed_at_utc=max(pdf["observed_at_utc"], espn["observed_at_utc"]) if corroborated else pdf["observed_at_utc"],
            status_source_sha256=digest(sorted(source_hashes)),
            status_source_url=pdf["source_url"],
            source_corroborated=corroborated,
            source_consensus_status=consensus.get("status","SINGLE_SOURCE_UNCONFIRMED"),
            independent_source_count=consensus.get("source_count",1),
            availability_probability=next((x.get("availability_probability") for x in review.get("records",[])
                if str(x.get("team_id"))==team_id and str(x.get("player_id"))==player_id
                and type(x.get("availability_probability")) in (int,float)
                and 0.0 <= x["availability_probability"] <= 1.0),None),
            player=next((x.get("player_name") for x in review.get("records",[])
                if str(x.get("team_id"))==team_id and str(x.get("player_id"))==player_id),player_id)))
    # Preliminary observations are surfaced independently from model candidates.
    # They are not passed to project_scores/player_inputs and never alter the frozen forecast.
    from hybrid_engine.evidence_maturity import roster_maturity
    pre_signal_groups={}
    for row in normalized:
        # Final admission guard at the actual pre-signal boundary. It is
        # intentionally repeated after normalization so future upstream
        # changes cannot bypass fixture team binding.
        team_id = str(row.get("team_id"))
        team_name = row.get("team_name")
        if (team_id not in allowed_team_ids or
                (isinstance(team_name, str) and team_name.strip() and
                 team_key(team_name) != allowed_team_names.get(team_id))):
            cross_team_rejected_count += 1
            continue
        identity=row.get("player_id") or ("NAME:"+re.sub(r"[^a-z0-9]+","",str(row.get("player_name","")).casefold()))
        pre_signal_groups.setdefault((team_id,identity),[]).append(row)
    pre_signals=[]
    candidate_keys={(c["team_id"],c["player_id"]) for c in candidates}
    for (team_id, identity), rows in pre_signal_groups.items():
        player_id=identity if not identity.startswith("NAME:") else None
        consensus=consensus_by_player.get((target["fixture_id"],team_id,player_id),{}) if player_id else {}
        by_source={x["source"]:x for x in rows}
        official_row=by_source.get("NBA_OFFICIAL_PDF")
        confirmed=bool(official_row and official_row.get("official_clock_verified"))
        statuses={x["status"] for x in rows}
        conflict=(consensus.get("status")=="CONFLICT" or len(statuses)>1)
        maturity=roster_maturity(now_utc=evidence_available_at_utc,
            tipoff_utc=target["fixture_start_utc"],observations=rows,
            official_clock_verified=confirmed,conflict=conflict,
            consensus_status=consensus.get("status","SINGLE_SOURCE_UNCONFIRMED"))
        if maturity["tier"]=="CONFIRMED_EVIDENCE" and player_id and (team_id,player_id) in candidate_keys:
            continue
        latest=max(rows,key=lambda x:(x.get("observed_at_utc") or 0,x.get("published_at_utc") or 0))
        pre_signals.append(dict(team_id=team_id,
            team_name=latest.get("team_name") or allowed_team_display_names.get(team_id),
            team_abbreviation=allowed_team_abbreviations.get(team_id),
            player_id=player_id,
            player=latest.get("player_name") or player_id or "Kimliği eşleşmeyen oyuncu",
            status=latest["status"],source_status=maturity["status"],
            evidence_tier=maturity["tier"],uncertainty=maturity["uncertainty"],
            sources=maturity.get("sources",[]),delta_seconds=maturity.get("delta_seconds"),
            model_effect_applied=False))
    entity_rows=source_consensus.get("entities",[])
    all_entities_consensus=bool(entity_rows) and all(x.get("status")=="CONSENSUS" for x in entity_rows)
    roster_maturity_summary=roster_maturity(now_utc=evidence_available_at_utc,
        tipoff_utc=target["fixture_start_utc"],observations=normalized,
        official_clock_verified=review.get("official_pdf_clock_verified") is True,
        conflict=bool(source_consensus.get("counts",{}).get("CONFLICT",0)),
        consensus_status=("CONFLICT" if source_consensus.get("counts",{}).get("CONFLICT",0)
                          else "CONSENSUS" if all_entities_consensus
                          else "SINGLE_SOURCE_UNCONFIRMED"))
    roster_source_rows=[]
    for receipt in receipts:
        url=receipt.get("url","")
        if isinstance(url,str) and url.startswith(PREFIX):
            roster_source_rows.append(dict(source="ESPN"))
        elif isinstance(url,str) and (url.startswith("https://official.nba.com/") or
                                      url.startswith("https://www.nba.com/players/injury-report") or
                                      url.startswith("https://ak-static.cms.nba.com/")):
            roster_source_rows.append(dict(source="NBA_OFFICIAL_PDF"))
    return dict(status=review.get("status","ROSTER_REVIEW_UNAVAILABLE"),
        records=assessed["records"], rejected_count=assessed["rejected_count"],
        conflict_count=assessed["conflict_count"], player_candidates=candidates,
        pre_signals=pre_signals, evidence_maturity=roster_maturity_summary,
        first_five_status="VERİ YOK", first_five_observations=[],
        model_input=False, source_count=len(receipts),
        review_sha256=digest(review), official_report=official.get("source_url"),
        evidence_available_at_utc=evidence_available_at_utc,
        diagnostics=dict(stage="ROSTER_EVIDENCE_JOIN", outcome="COMPLETED",
            official_extraction_status=review.get("official_extraction_status"),
            official_parsed_rows=review.get("official_parsed_rows", 0),
            official_fixture_rows=review.get("official_fixture_rows", 0),
            official_pdf_clock_verified=review.get("official_pdf_clock_verified") is True,
            official_report_timestamp_utc=official.get("report_timestamp_utc"),
            official_report_discovered=bool(official.get("source_url")),
            official_stage=review.get("official_stage"),
            official_code=review.get("official_code"),
            official_http_status=review.get("official_http_status"),
            official_discovery_mode=review.get("official_discovery_mode"),
            latest_report_verified=review.get("latest_report_verified"),
            index_failure=review.get("index_failure"),
            review_observed_at_utc=review.get("observed_at_utc"),
            candidate_count=len(candidates), pre_signal_count=len(pre_signals),
            evidence_maturity=roster_maturity_summary,
            player_id_verified_count=sum(bool(c.get("player_id")) for c in candidates),
            source_consensus=source_consensus,
            source_inventory=source_inventory(roster_source_rows),
            cross_team_rejected_count=cross_team_rejected_count,
            allowed_fixture_team_ids=sorted(allowed_team_ids),
            allowed_fixture_team_names=sorted(set(allowed_team_names.values())),
            candidate_block_reason=(None if candidates else
                "CONFLICTING_INDEPENDENT_PLAYER_STATUS" if source_consensus.get("counts",{}).get("CONFLICT",0)
                else "UNVERIFIED_NO_PLAYER_INPUTS" if review.get("official_pdf_clock_verified") is not True
                else "SINGLE_SOURCE_UNCONFIRMED" if source_consensus.get("counts",{}).get("SINGLE_SOURCE_UNCONFIRMED",0)
                else "NO_VERIFIED_OFFICIAL_OUT_DOUBTFUL_PLAYER_IDS")))



def _source_inventory_summaries(model_input_pins, all_pins, series, roster_evidence, market_evidence):
    """Keep model-history providers distinct from post-forecast evidence sources."""
    from hybrid_engine.evidence_consensus import source_inventory

    def rows(pins):
        result=[]
        for pin in pins or []:
            source=pin.get('provider') or pin.get('source')
            if not source and isinstance(pin.get('source_url'),str):
                from urllib.parse import urlsplit
                source=urlsplit(pin['source_url']).hostname
            if source:
                result.append(dict(source=str(source).upper()))
        return result

    model_rows=rows(model_input_pins)
    evidence_rows=rows(all_pins)
    for source in series.get('agent_sources',[]) if isinstance(series,dict) else []:
        if isinstance(source,str) and source.strip():
            row=dict(source=source.strip().upper())
            model_rows.append(row);evidence_rows.append(row)
    for source in roster_evidence.get('diagnostics',{}).get('source_inventory',{}).get('sources',[]):
        evidence_rows.append(dict(source=source))
    for source in market_evidence.get('diagnostics',{}).get('provider_sources',[]):
        evidence_rows.append(source)
    for quote in market_evidence.get('quotes',[]):
        source=quote.get('payload',{}).get('source_provider')
        if source:evidence_rows.append(dict(source=source))
    return source_inventory(evidence_rows),source_inventory(model_rows)

def _et_day(timestamp):
    return datetime.fromtimestamp(int(timestamp), ZoneInfo('America/New_York')).date()


def _rest_adjustment(history, team_id, fixture_start_utc):
    """ET-calendar rest features; estimate only a shrunk, explicitly non-causal effect."""
    rows=sorted([g for g in history if team_id in (g['home_team_id'],g['away_team_id'])
                 and type(g.get('start_ts_utc')) is int and g['start_ts_utc'] < fixture_start_utc],
                key=lambda g:(g['start_ts_utc'],g['canonical_id']))
    if not rows:
        return dict(rest_days=None,b2b=None,score_delta=0.0,coefficient=0.0,
                    status='REST_HISTORY_UNAVAILABLE',timezone='America/New_York')
    target_rest=max(0,(_et_day(fixture_start_utc)-_et_day(rows[-1]['start_ts_utc'])).days-1)
    window_start=fixture_start_utc-7*86400
    schedule_rows=[g for g in rows if window_start < g['start_ts_utc'] < fixture_start_utc]
    schedule_coverage_verified=(len(rows)>=10 and rows[-10]['start_ts_utc'] <= window_start)
    schedule_status=('SCHEDULE_COVERAGE_INSUFFICIENT' if not schedule_coverage_verified else
                     'VERIFIED_4_IN_7' if len(schedule_rows)>=4 else
                     'VERIFIED_NOT_4_IN_7')
    samples=[]; previous_day=None
    for game in rows:
        day=_et_day(game['start_ts_utc'])
        rest=0 if previous_day is None else max(0,(day-previous_day).days-1)
        if previous_day is not None and _has_complete_regulation_periods(game):
            side='home' if game['home_team_id']==team_id else 'away'
            samples.append((rest,float(sum(game['periods'][side][:4]))))
        # Keep every scheduled game in the rest-day chronology even when its
        # period-score row is incomplete and excluded from scoring estimates.
        previous_day=day
    b2b=[score for rest,score in samples if rest==0]
    rested=[score for rest,score in samples if rest>=1]
    if len(b2b)>=3 and len(rested)>=3:
        coefficient=max(-2.0,min(2.0,(mean(b2b)-mean(rested))*0.25))
    else:
        coefficient=0.0
    rest_coefficient=0.0
    if len(samples)>=8 and len({rest for rest,_ in samples})>=2:
        xs=[float(rest) for rest,_ in samples];ys=[score for _,score in samples]
        xbar=mean(xs);ybar=mean(ys)
        variance=sum((x-xbar)**2 for x in xs)
        if variance>1e-9:
            raw=sum((x-xbar)*(y-ybar) for x,y in zip(xs,ys))/variance
            rest_coefficient=max(-0.75,min(0.75,raw*0.25))
    if target_rest==0:
        delta=coefficient
    else:
        delta=rest_coefficient*(min(target_rest,3)-1)
    status=('SHRUNK_HISTORICAL_ASSOCIATION_NOT_CAUSAL'
            if coefficient or rest_coefficient else 'REST_EFFECT_NOT_ESTIMABLE')
    return dict(rest_days=target_rest,b2b=target_rest==0,score_delta=delta,
                games_in_prior_7_days=len(schedule_rows),fourth_game_in_7_days=(len(schedule_rows)>=4 if schedule_coverage_verified else None),
                schedule_coverage_verified=schedule_coverage_verified,schedule_status=schedule_status,
                coefficient=coefficient,rest_day_coefficient=rest_coefficient,
                observations=len(samples),b2b_samples=len(b2b),rested_samples=len(rested),
                status=status,timezone='America/New_York',
                local_target_date=str(_et_day(fixture_start_utc)),
                turkey_target_date=str(datetime.fromtimestamp(fixture_start_utc,IST).date()))


def _has_complete_regulation_periods(game):
    """Accept only history rows with four finite, non-negative regulation scores per side."""
    if not isinstance(game,dict):
        return False
    periods=game.get('periods')
    if not isinstance(periods,dict):
        return False
    for side in ('home','away'):
        values=periods.get(side)
        if not isinstance(values,(list,tuple)) or len(values)<4:
            return False
        for value in values[:4]:
            if type(value) not in (int,float) or not isfinite(value) or value<0:
                return False
    return True


def _verified_regulation_history(history):
    """Filter malformed/partial historical games without weakening the four-quarter invariant."""
    rows=[game for game in history if _has_complete_regulation_periods(game)]
    return rows,len(history)-len(rows)


def project_scores(history,home_id,away_id,player_inputs=None,market_quotes=None,fixture_start_utc=None):
    input_history=history
    input_history_count=len(history)
    history,rejected_period_rows=_verified_regulation_history(history)
    series={}
    for side,tid in [('home',home_id),('away',away_id)]:
        games=[g for g in history if tid in (g['home_team_id'],g['away_team_id'])]
        games=sorted(games,key=lambda g:(g['start_ts_utc'],g['canonical_id']))[-10:]
        if len(games)<6:
            raise ValueError('INSUFFICIENT_VERIFIED_REGULATION_PERIOD_HISTORY' if rejected_period_rows else 'INSUFFICIENT_VERIFIED_HISTORY')
        pf=[g['periods']['home' if g['home_team_id']==tid else 'away'][:4] for g in games]
        pa=[g['periods']['away' if g['home_team_id']==tid else 'home'][:4] for g in games]
        series[side]=dict(n_games=len(games),game_ids=[g['canonical_id'] for g in games],
            provider_game_ids=[g['provider_fixture_ids'] for g in games],
            points_for=mean(sum(p) for p in pf),points_against=mean(sum(p) for p in pa),
            points_for_std=pstdev(sum(p) for p in pf),
            quarters_for=[mean(p[q] for p in pf) for q in range(4)],
            quarters_against=[mean(p[q] for p in pa) for q in range(4)])
    h=(series['home']['points_for']+series['away']['points_against'])/2
    a=(series['away']['points_for']+series['home']['points_against'])/2
    rest={}
    if type(fixture_start_utc) is int:
        rest={'home':_rest_adjustment(input_history,home_id,fixture_start_utc),
              'away':_rest_adjustment(input_history,away_id,fixture_start_utc)}
        h+=rest['home']['score_delta'];a+=rest['away']['score_delta']
    quarters={s:[(series[s]['quarters_for'][q]+series['away' if s=='home' else 'home']['quarters_against'][q])/2
        + (rest.get(s,{}).get('score_delta',0.0)/4.0) for q in range(4)] for s in ('home','away')}
    multilayer=build_period_layer(history,home_id,away_id,quarters,player_inputs=player_inputs,
                                  market_quotes=market_quotes,model_scores=(h,a),fixture_start_utc=fixture_start_utc)
    multilayer['historical_period_quality']=dict(input_games=input_history_count,
        accepted_games=len(history),rejected_incomplete_or_invalid_games=rejected_period_rows,
        policy='FOUR_COMPLETE_REGULATION_PERIODS_PER_HISTORICAL_GAME')
    for side in ('home','away'):
        adjusted=multilayer['injury_rotation'][side]['adjusted_quarters']
        delta=sum(adjusted)-sum(quarters[side])
        if side=='home':h+=delta
        else:a+=delta
        quarters[side]=list(adjusted)
    halves={s:[sum(quarters[s][:2]),sum(quarters[s][2:])] for s in ('home','away')}
    multilayer['rest_adjustment']=rest or {'status':'REST_FIXTURE_CLOCK_UNAVAILABLE'}
    multilayer['context_evidence']['verified'] = {
        'player_inputs': {side: multilayer['injury_rotation'][side]['status'] for side in ('home','away')},
        'rest_schedule': {side: (rest.get(side,{}).get('schedule_status','VERİ YOK')) for side in ('home','away')},
        'coach_change': 'VERİ YOK',
        'venue_neutral_site': 'VERİ YOK',
    }
    multilayer['context_evidence']['scenario'] = {
        'coach_change': {'status':'NOT_SUPPLIED', 'score_effect':0.0},
        'neutral_site': {'status':'NOT_SUPPLIED', 'score_effect':0.0},
        'unverified_player_effect': 0.0,
        'applied_to_projection': False,
    }
    from hybrid_engine.period_decision_layer import market_consensus
    multilayer['market_decision'].update(market_consensus(
        market_quotes or [],model_total=h+a,model_margin=h-a))
    simulation=None
    if min(series[s]['points_for_std'] for s in series)>0:
        simulation=asdict(PrematchMonteCarloEngine().simulate(PrematchSimulationInput(
            home_mean=h,away_mean=a,home_std=series['home']['points_for_std'],away_std=series['away']['points_for_std'],
            score_correlation=0.0,shared_pace_std=0.0,simulations=10000,seed=20261108)))
    return dict(home=h,away=a,total=h+a,margin=h-a,home_handicap=-h+a,quarters=quarters,halves=halves,
        simulation=simulation,home_win_probability=None if simulation is None else simulation['home_regulation_win_probability'],
        multilayer=multilayer),series


class VerifiedAnalyzeService:
    def __init__(self,ledger,fetcher=fetch_document,*,release_sha='UNKNOWN',ledger_factory=None,configuration_error=None):
        self.ledger=ledger;self.transport=fetcher;self.release_sha=release_sha;self.cache={}
        self.ledger_factory=ledger_factory
        self.configuration_error=configuration_error
        self.cache_sizes={}
        self.identity=UniversalAnalyzeService(fetcher=self.fetch)
        self._roster_evidence_tmp=TemporaryDirectory(prefix='zeynal-roster-evidence-')
        self._market_evidence_tmp=TemporaryDirectory(prefix='zeynal-market-evidence-')
        from hybrid_engine.iddaa_bulletin import Bulletin
        self._iddaa_bulletin=Bulletin(Path(self._market_evidence_tmp.name)/'iddaa')
        self._nba_roster_reviewer=None

    def fetch(self,provider,url):
        now=int(time.time())
        for key,value in list(self.cache.items()):
            if not 0<=now-value['observed_at_utc']<240:
                self.cache.pop(key,None);self.cache_sizes.pop(key,None)
        cached=self.cache.get((provider,url))
        if cached and 0<=now-cached['observed_at_utc']<240:r=deepcopy(cached)
        else:
            r=self.transport(provider,url)
            if r.get('status')=='DOCUMENT_RECEIVED':
                size=len(json.dumps(r['document']).encode())
                while self.cache and (len(self.cache)>=32 or sum(self.cache_sizes.values())+size>16*1024*1024):
                    oldest=min(self.cache,key=lambda k:self.cache[k]['observed_at_utc'])
                    self.cache.pop(oldest);self.cache_sizes.pop(oldest,None)
                if size<=16*1024*1024:
                    self.cache[(provider,url)]=deepcopy(r);self.cache_sizes[(provider,url)]=size
        receipts=_receipts.get()
        if receipts is not None and r.get('status')=='DOCUMENT_RECEIVED':receipts.append({k:v for k,v in r.items() if k!='document'})
        return r

    async def list_nba_games(self,day):
        from nba_command import parse_espn_scoreboard,utc_dates_for_turkey_day
        games={}
        for date in utc_dates_for_turkey_day(day):
            u='https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+date.replace('-','')+'&limit=1000'
            r=await asyncio.to_thread(checked_fetch,self.fetch,'ESPN',u)
            statuses={e['id']:e.get('status',{}).get('type',{}) for e in r['document']['events']}
            for g in parse_espn_scoreboard(r['document'],day):
                status=statuses[g['id']]
                g['status']=('Tamamlandı' if status.get('completed') is True else 'Canlı' if status.get('state')=='in' else
                    'Başlamadı' if status.get('name')=='STATUS_SCHEDULED' else 'Ertelendi / durum doğrulanmalı')
                games[g['id']]=g
        return sorted(games.values(),key=lambda g:g['start'])

    async def analyze(self,league,day,home,away):
        token=_receipts.set([])
        try:
            if self.configuration_error:return dict(status='ABSTAIN',html=html.escape(self.configuration_error))
            code = resolve_league(league).code
            if code not in ('NBA','EUROLEAGUE','EUROCUP'):
                return dict(status='ABSTAIN',html='Bu lig için doğrulanmış analiz motoru henüz bağlı değil. LEAGUE_MODEL_NOT_CONFIGURED')
            report=await self.identity.preflight(league,day,home,away)
            ready=(report['status']=='VERIFIED_NBA_FIXTURE' or report.get('reason')=='VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED')
            archive_replay=(not ready and report.get('status')=='ABSTAIN'
                and report.get('stage')=='TIME'
                and report.get('reason')=='FIXTURE_ALREADY_STARTED_OR_COMPLETED'
                and isinstance(report.get('fixture'),dict))
            if not ready and not archive_replay:
                if code == 'NBA' and report.get('reason') == 'FIXTURE_NOT_UNIQUELY_VERIFIED':
                    from hybrid_engine.fixture_rejection_diagnostic import enrich_fixture_rejection, render_fixture_rejection
                    diagnostic_report = await enrich_fixture_rejection(report, day, self.fetch)
                    diagnostic_text = render_fixture_rejection(diagnostic_report)
                    if diagnostic_text:
                        report = diagnostic_report
                        return dict(status='ABSTAIN', html=html.escape(render_preflight(report)) + diagnostic_text,
                                    preflight=report, requested_league=code)
                return dict(status='ABSTAIN',html=html.escape(render_preflight(report)),preflight=report,requested_league=code)
            if self.ledger is None and self.ledger_factory is not None:self.ledger=await asyncio.to_thread(self.ledger_factory)
            if self.ledger is None:return dict(status='ABSTAIN',html='Kalıcı tahmin arşivi kullanılamıyor; tahmin kaydedilmedi. ARCHIVE_UNAVAILABLE')
            g=report['fixture'];code=report['league']
            if archive_replay:
                try:
                    old=await asyncio.to_thread(self.ledger.get,code,g['canonical_id'],MODEL_DIGEST)
                    if old is not None:
                        actual=(old.get('league'),old.get('fixture_id'),old.get('model_digest'),
                            old.get('fixture_start_utc'),(old.get('home') or {}).get('provider_id'),
                            (old.get('away') or {}).get('provider_id'))
                        expected=(code,g['canonical_id'],MODEL_DIGEST,g['start_ts_utc'],
                            report['home']['provider_id'],report['away']['provider_id'])
                        if actual!=expected:raise ValueError('ARCHIVED_FIXTURE_IDENTITY_CONFLICT')
                except (ValueError,KeyError,TypeError,sqlite3.Error):
                    return dict(status='ABSTAIN',html='Maç başladı/bitti; kayıtlı snapshot kimlik, SHA-256 veya değişmez commit makbuzundan doğrulanamadı. Yeni tahmin üretilmedi. ARCHIVED_SNAPSHOT_UNVERIFIED',
                        preflight=report,requested_league=code)
                if old is not None:
                    rendered=render_analysis(old)
                    return dict(status='ABSTAIN',snapshot=old,archived_snapshot=True,new_record=False,
                        html=rendered,html_parts=split_analysis_html(rendered),preflight=report,requested_league=code,
                        abstain_reason='FIXTURE_ALREADY_STARTED_OR_COMPLETED')
                return dict(status='ABSTAIN',html=html.escape(render_preflight(report))+'\\nKayıtlı snapshot bulunamadı; yeni tahmin üretilmedi. ARCHIVED_SNAPSHOT_NOT_FOUND',
                    preflight=report,requested_league=code)
            year=int(report['season_id'].split('/')[0])
            old=await asyncio.to_thread(self.ledger.get,code,g['canonical_id'],MODEL_DIGEST)
            if old:
                if int(time.time())>=g['start_ts_utc']:raise ValueError('TIPOFF_BEFORE_CACHED_RESPONSE')
                rendered=render_analysis(old)
                return dict(status='ANALYSIS_OK',snapshot=old,new_record=False,
                            html=rendered,html_parts=split_analysis_html(rendered))
            snapshot=await asyncio.to_thread(self.identity.participants.load,code,year)
            inputs=list(snapshot['payload']['source_pins'].values())
            if code=='NBA':
                games=[]
                for team in (report['home'],report['away']):
                    rows,pins=await asyncio.to_thread(nba_history,self.fetch,team['provider_id'],year,int(time.time()),
                        result_sink=lambda b:self.ledger.reconcile(b,trusted_sha256=b['sha256']))
                    games.extend(rows);inputs.extend(pins)
                unique={}
                for row in games:
                    cid=row['canonical_id']
                    if cid in unique and unique[cid]!=row:raise ValueError('CONFLICTING_TEAM_HISTORY_SOURCES')
                    unique[cid]=row
                games=list(unique.values())
            else:
                competition=resolve_league(code).competition_code
                url=_europe_catalog_url(code,year)
                r=await asyncio.to_thread(checked_fetch,self.fetch,'EUROLEAGUE_LIVE',url)
                cat=archive_catalog(r['document'],provider='EUROLEAGUE_LIVE',season_start_year=year,
                    competition_code=competition,observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'])
                await asyncio.to_thread(self.ledger.reconcile,cat,trusted_sha256=cat['sha256'])
                games=[v for v in cat['payload']['fixtures'] if v['completed'] and v['periods'] is not None and v['start_ts_utc']<int(time.time())]
            # Freeze the exact source pins used by the score/history model before
            # adding post-forecast roster and market observations to the receipt set.
            model_input_pins=list(inputs)
            if g['start_ts_utc']-int(time.time())<=300:
                raise ValueError('PREMATCH_PUBLICATION_CUTOFF_REACHED')
            prediction_generated_at_utc=int(time.time())
            roster_target=dict(league=code,season=report['season_id'],fixture_id=g['canonical_id'],
                provider_fixture_ids=g['provider_fixture_ids'],home=report['home'],away=report['away'],
                home_team_id=report['home']['provider_id'],away_team_id=report['away']['provider_id'],
                fixture_start_utc=g['start_ts_utc'],prediction_generated_at_utc=prediction_generated_at_utc,
                model_digest=MODEL_DIGEST)
            try:
                if code=='NBA':
                    if self._nba_roster_reviewer is None:
                        from hybrid_engine.current_roster import CurrentRosterReview
                        # Read-only fallback: consume only already archived, hash-pinned
                        # official CDN links. /analyze never creates or mutates this archive.
                        report_archive=_configured_official_report_archive()
                        self._nba_roster_reviewer=CurrentRosterReview(
                            Path(self._roster_evidence_tmp.name)/'nba', report_archive=report_archive)
                    roster_evidence=await asyncio.to_thread(_collect_roster_evidence,roster_target,self._nba_roster_reviewer)
                    prediction_generated_at_utc=max(prediction_generated_at_utc,
                        roster_evidence.get("evidence_available_at_utc", prediction_generated_at_utc))
                else:
                    roster_evidence=dict(status='ROSTER_SOURCE_NOT_CONFIGURED_FOR_LEAGUE',records=[],
                        player_candidates=[],model_input=False,source_count=0)
            except Exception as exc:
                roster_evidence=dict(status='ROSTER_EVIDENCE_UNAVAILABLE',records=[],player_candidates=[],
                    model_input=False,source_count=0,
                    diagnostics=dict(stage='ROSTER_REVIEW',outcome='ERROR',
                        error_code=_diagnostic_error_code(exc)))
            else:
                roster_evidence.setdefault('diagnostics',dict(stage='ROSTER_REVIEW',outcome='COMPLETED'))
            market_target=dict(league=code,season=report['season_id'],fixture_id=g['canonical_id'],
                provider_fixture_ids=g['provider_fixture_ids'],
                home_team_id=report['home']['provider_id'],away_team_id=report['away']['provider_id'],
                fixture_start_utc=g['start_ts_utc'],home=report['home'],away=report['away'],
                model_version=MODEL_VERSION,model_digest=MODEL_DIGEST,input_clocks=inputs)
            try:
                cached_espn_receipts=[deepcopy(value) for (provider,url),value in self.cache.items()
                    if provider=="ESPN" and "/apis/site/v2/sports/basketball/nba/scoreboard?" in url]
                market_evidence=await asyncio.to_thread(_collect_market_evidence,market_target,
                    self._iddaa_bulletin,cached_espn_receipts)
                prediction_generated_at_utc=market_evidence.get('prediction_generated_at_utc') or int(time.time())
            except Exception as exc:
                prediction_generated_at_utc=int(time.time())
                market_evidence=dict(status='MARKET_EVIDENCE_UNAVAILABLE',quotes=[],rejected=0,source_pin=None,
                    diagnostics=dict(stage='MARKET_REVIEW',outcome='ERROR',
                        error_code=_diagnostic_error_code(exc)))
            else:
                market_evidence.setdefault('diagnostics',dict(stage='MARKET_REVIEW',outcome='COMPLETED'))
            # Join official status to six completed, fixture-bound ESPN player boxes.
            # The same service fetcher provides the central positive cache and source receipts.
            rotation_before=len(roster_evidence.get('player_candidates',[]))
            rotation_diagnostics=dict(stage='ROTATION_HISTORY',outcome='NOT_RUN_NO_CANDIDATES',
                candidates_before=rotation_before,candidates_after=rotation_before,required_games=6,
                source_consensus_status=roster_evidence.get('diagnostics',{}).get('source_consensus',{}).get('status','VERİ YOK'),
                independent_source_count=roster_evidence.get('diagnostics',{}).get('source_consensus',{}).get('source_count',0),
                error_code=(roster_evidence.get('diagnostics',{}).get('candidate_block_reason')
                    if rotation_before==0 else None))
            if code=='NBA' and rotation_before:
                try:
                    from hybrid_engine.player_minutes import verified_rotation_inputs
                    rotation_capture_clock=int(time.time())
                    roster_evidence['player_candidates']=await asyncio.to_thread(
                        verified_rotation_inputs,roster_evidence['player_candidates'],games,self.fetch,
                        season=report['season_id'],
                        prediction_generated_at_utc=rotation_capture_clock,
                        minimum_games=6)
                    prediction_generated_at_utc=max(prediction_generated_at_utc,int(time.time()))
                    rotation_diagnostics.update(outcome='COMPLETED',
                        candidates_after=len(roster_evidence['player_candidates']))
                except (ValueError,KeyError,TypeError,OSError) as exc:
                    roster_evidence['player_candidates']=[]
                    rotation_diagnostics.update(outcome='ERROR',candidates_after=0,
                        error_code=_diagnostic_error_code(exc))
            roster_evidence['diagnostics']['rotation']=rotation_diagnostics
            # Both official OUT/DOUBTFUL and complete pinned rotation history are
            # required by the admission gate; missing either remains fail-closed.
            from hybrid_engine.player_inputs import assess_player_input_eligibility
            player_assessment=assess_player_input_eligibility(roster_evidence.get('player_candidates',[]),
                fixture_id=g['canonical_id'],prediction_generated_at_utc=prediction_generated_at_utc,
                fixture_start_utc=g['start_ts_utc'],home_team_id=report['home']['provider_id'],
                away_team_id=report['away']['provider_id'])
            prediction,series=await asyncio.to_thread(project_scores,games,report['home']['provider_id'],
                report['away']['provider_id'],player_assessment['players'],market_evidence.get('quotes',[]),g['start_ts_utc'])
            # Fresh authoritative fixture recheck before the short SQLite transaction.
            for key in list(self.cache):
                if '/scoreboard?' in key[1] or key[1].endswith('/games'):
                    self.cache.pop(key,None);self.cache_sizes.pop(key,None)
            checked=await self.identity.preflight(code,day,home,away)
            if checked.get('fixture')!=g or checked.get('reason') not in (None,'VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED'):
                raise ValueError('FIXTURE_CHANGED_DURING_ANALYSIS')
            inputs.extend(_receipts.get())
            pins=sorted({digest(p):p for p in inputs}.values(),key=digest)
            for pin in pins:require_fresh_source(pin)
            payload=dict(record_type='LIVE_PREMATCH_PREDICTION',evaluation_class='LIVE_RECORDED',actual=None,
                league=code,season=report['season_id'],fixture_id=g['canonical_id'],provider_fixture_ids=g['provider_fixture_ids'],
                fixture_start_utc=g['start_ts_utc'],home=report['home'],away=report['away'],scope='REGULATION_ONLY',
                record_deadline_utc=g['start_ts_utc']-300,prediction_generated_at_utc=prediction_generated_at_utc,
                model_version=MODEL_VERSION,model_digest=MODEL_DIGEST,release_sha=self.release_sha,
                runtime_python=platform.python_version(),
                prediction=prediction,history=series,input_clocks=pins,source_digest=digest(pins),provider=report['provider'],
                market_snapshot=market_evidence.get('quotes',[]),market_evidence_status=market_evidence.get('status','VERİ YOK'),
                roster_evidence=roster_evidence,
                evidence_diagnostics=dict(
                    roster=roster_evidence.get('diagnostics',{}),
                    rotation=roster_evidence.get('diagnostics',{}).get('rotation',{}),
                    market=dict(stage='MARKET_QUOTES',outcome='VERIFIED' if market_evidence.get('quotes') else 'NO_VERIFIED_QUOTES',
                        accepted=len(market_evidence.get('quotes',[])),
                        rejected=market_evidence.get('rejected',0),
                        status=market_evidence.get('status','VERİ YOK'),
                        error_code=(market_evidence.get('diagnostics',{}).get('error_code') or
                            (market_evidence.get('status') if market_evidence.get('status') in {
                                'AUTHENTICATION_FAILED','ACCESS_OR_PLAN_DENIED','RATE_LIMITED',
                                'PROVIDER_COOLDOWN','PROVIDER_NETWORK_OR_RESPONSE_ERROR',
                                'KEY_NOT_AVAILABLE_IN_TEST_PROCESS','PROVIDER_QUOTA_EXHAUSTED',
                                'LOCAL_DAILY_REQUEST_BUDGET'} else None)),
                        provider_failures=market_evidence.get('diagnostics',{}).get('provider_failures',[]),
                        http_status=market_evidence.get('diagnostics',{}).get('http_status'),
                        fixture_reason=market_evidence.get('diagnostics',{}).get('fixture_reason'),
                        fixture_diagnostic=market_evidence.get('diagnostics',{}).get('fixture_diagnostic'),
                        provider_status=market_evidence.get('diagnostics',{}).get('provider_status'),
                        discovery_window=market_evidence.get('diagnostics',{}).get('discovery_window'),
                        fixture_clock=market_evidence.get('diagnostics',{}).get('fixture_clock',{}),
                        market_state=market_evidence.get('diagnostics',{}).get('market_state',{}),
                        provider_sources=market_evidence.get('diagnostics',{}).get('provider_sources',[]),
                        iddaa_failure=market_evidence.get('diagnostics',{}).get('iddaa_failure'),
                        source_summary=market_evidence.get('diagnostics',{}).get('source_summary',{}),
                        iddaa_status=market_evidence.get('diagnostics',{}).get('iddaa_status','NOT_CONFIGURED'))),
                missing_data=(['pace'] + ([] if player_assessment.get('eligible') is True else ['injuries','lineups','rotation']) + ([] if market_evidence.get('quotes') else ['market'])),
                player_input_assessment=player_assessment,calibration_status='NOT_CALIBRATED')
            from hybrid_engine.evidence_consensus import source_inventory
            source_summary,model_source_summary=_source_inventory_summaries(
                model_input_pins,pins,series,roster_evidence,market_evidence)
            payload['evidence_diagnostics']['sources']=source_summary
            payload['evidence_diagnostics']['model_sources']=model_source_summary
            payload['evidence_diagnostics']['market']['source_summary']=market_evidence.get('diagnostics',{}).get('source_summary',{})
            payload['evidence_diagnostics']['market']['iddaa_status']=market_evidence.get('diagnostics',{}).get('iddaa_status','NOT_CONFIGURED')
            saved,created=await asyncio.to_thread(self.ledger.commit,payload)
            rendered=render_analysis(saved)
            return dict(status='ANALYSIS_OK',snapshot=saved,new_record=created,
                        html=rendered,html_parts=split_analysis_html(rendered))
        except (ValueError,KeyError,TypeError,OSError) as exc:
            return dict(status='ABSTAIN',html='Analiz kaydedilmedi: '+html.escape(str(exc) if isinstance(exc,ValueError) else 'SOURCE_OR_ARCHIVE_ERROR'))
        except sqlite3.Error:
            return dict(status='ABSTAIN',html='Analiz kaydedilmedi: ARCHIVE_LOCKED_OR_UNAVAILABLE')
        finally:_receipts.reset(token)


def render_analysis(p):
    esc=html.escape;x=p['prediction'];h=esc(p['home']['official_name']);a=esc(p['away']['official_name'])
    start=datetime.fromtimestamp(p['fixture_start_utc'],IST);created=datetime.fromtimestamp(p['created_at_utc'],IST)
    generated=p.get('prediction_generated_at_utc')
    generation_line=(f"Üretim: {datetime.fromtimestamp(generated,IST):%d.%m.%Y %H:%M:%S} TSİ | Kalıcı kayıt: {created:%d.%m.%Y %H:%M:%S} TSİ" if type(generated) is int and generated>0 else f"Kayıt: {created:%d.%m.%Y %H:%M:%S} TSİ | Tahmin üretim saati: ayrı kaydedilmedi")
    lines=[f"<b>🏀 {esc(p['league'])} | MAÇ ÖNCESİ ANALİZ</b>",f'{h} – {a}',
        f"Başlangıç: {start:%d.%m.%Y %H:%M} TSİ | Normal süre: {'48' if p['league']=='NBA' else '40'} dk",
        f"<b>Skor: {x['home']:.2f} – {x['away']:.2f} | Toplam: {x['total']:.2f}</b>",
        f"Ev sahibi farkı: {x['margin']:+.2f} | Model handikabı (ev): {x['home_handicap']:+.2f}",
        f"1H: {x['halves']['home'][0]:.2f} – {x['halves']['away'][0]:.2f}",
        f"2H: {x['halves']['home'][1]:.2f} – {x['halves']['away'][1]:.2f}"]
    lines.extend(f"{q+1}Q: {x['quarters']['home'][q]:.2f} – {x['quarters']['away'][q]:.2f}" for q in range(4))
    layer=x.get('multilayer')
    if layer:
        profile=layer['historical_profile'];adjust=layer['injury_rotation'];cov=layer['covariance_simulation']
        lines.append(f"<b>10 MAÇ ÇEYREK MATRİSİ</b> | En net: {profile['clearest_period']} | En riskli: {profile['riskiest_period']}")
        quality=layer.get('historical_period_quality',{})
        if quality:
            lines.append(f"Geçmiş maç periyot veri filtresi: {quality.get('accepted_games',0)}/{quality.get('input_games',0)} kabul | {quality.get('rejected_incomplete_or_invalid_games',0)} eksik/geçersiz kayıt atlandı | {esc(quality.get('policy','FOUR_COMPLETE_REGULATION_PERIODS_PER_HISTORICAL_GAME'))}")
        lines.append(f"1H veri güveni: {profile['first_half_confidence']} (kalibre edilmiş olasılık değildir)")
        lines.append('HAM TARİHSEL EŞLEŞME: son 10 maçın eşleşme matrisi; dinlenme ve oyuncu düzeltmesi uygulanmaz.')
        lines.append('MODEL PERİYOT PROJEKSİYONU: üstteki çeyrek skorları; dinlenme düzeltmesi ve doğrulanmış oyuncu girdisi varsa onun etkisi uygulanır.')
        tie=profile.get('clearest_period_tie_break','ROUNDED_SNR_THEN_LOWEST_VARIANCE_THEN_EARLIEST_PERIOD')
        candidates=', '.join(profile.get('clearest_period_candidates',[])) or profile['clearest_period']
        lines.append(f"S/G eşitlik kuralı: {esc(tie)} | adaylar {esc(candidates)} | eşitlikte düşük varyans, sonra erken periyot.")
        rest=layer.get('rest_adjustment',{})
        if rest:
            for side,label in (('home','Ev'),('away','Dep')):
                item=rest.get(side,{})
                lines.append(f"PERİYOT PROJEKSİYONU dinlenme düzeltmesi {label}: dinlenme {item.get('rest_days','VERİ YOK')} gün | B2B {item.get('b2b','VERİ YOK')} | skor Δ {float(item.get('score_delta',0.0)):+.2f} | {esc(item.get('status','REST_HISTORY_UNAVAILABLE'))} ({esc(item.get('timezone','America/New_York'))})")
        for q in range(4):
            row=profile['matchup'][q]
            lines.append(f"{row['period']} HAM TARİHSEL: {row['home_expected']:.1f}-{row['away_expected']:.1f} | fark {row['expected_margin']:+.1f} | varyans {row.get('margin_variance',0.0):.2f} | S/G {row.get('signal_to_noise',0.0):.3f}")
            projected_home=adjust['home']['adjusted_quarters'][q]
            projected_away=adjust['away']['adjusted_quarters'][q]
            lines.append(f"{row['period']} MODEL PROJEKSİYONU: {projected_home:.2f}-{projected_away:.2f} | ham tarihsel satırdan ayrı; dinlenme/oyuncu düzeltmesi uygulanmış değer")
        lines.append('<b>Sakatlık/rotasyon düzeltmesi</b>')
        for side,label in (('home','Ev'),('away','Dep')):
            raw=adjust[side]['raw_quarters'];rev=adjust[side]['adjusted_quarters']
            lines.append(f"{label}: ham {sum(raw):.1f} → revize {sum(rev):.1f} | {adjust[side]['status']}")
            lines.extend(adjust[side]['reasons'])
        lines.append(f"Deterministik periyot toplamı: {sum(x['quarters']['home']):.2f}-{sum(x['quarters']['away']):.2f}")
        lines.append(f"Kovaryanslı simülasyon: {cov['simulations']:,} | varsayım {cov['covariance_assumption']}")
        lines.append(f"Simülasyon örneklem ortalaması: {sum(cov['home_quarters']):.1f}-{sum(cov['away_quarters']):.1f} | 1H {cov['home_1h']:.1f}-{cov['away_1h']:.1f} | 2H {cov['home_2h']:.1f}-{cov['away_2h']:.1f}")
        dispersion=cov.get('dispersion',{})
        for key,label in (('total','TOPLAM'),('margin','PUAN FARKI')):
            item=dispersion.get(key)
            if item:
                lines.append(f"{label} DAĞILIMI: σ {item['sigma']:.2f} | P05–P95 {item['p05']:.1f}–{item['p95']:.1f} | n={item['samples']} | NOT_CALIBRATED")
        for period,item in dispersion.get('quarter_margins',{}).items():
            lines.append(f"{period} FARK DAĞILIMI: σ {item['sigma']:.2f} | P05–P95 {item['p05']:.1f}–{item['p95']:.1f}")
        for period,item in dispersion.get('half_margins',{}).items():
            lines.append(f"{period} FARK DAĞILIMI: σ {item['sigma']:.2f} | P05–P95 {item['p05']:.1f}–{item['p95']:.1f}")
        h2h=layer.get('head_to_head_profile',{})
        lines.append(f"H2H ÇEYREK MATRİSİ: {h2h.get('status','VERİ YOK')} | maç {h2h.get('n_games',0)}")
        for row in h2h.get('quarters',[]):
            lines.append(f"{row['period']} H2H: {row['home_points_for']:.1f}-{row['away_points_for']:.1f} | fark {row['expected_margin']:+.1f} | σ {row['margin_sigma']:.2f} | S/G {row['signal_to_noise']:.3f}")
        for period, row in h2h.get('halves',{}).items():
            lines.append(f"{period} H2H: fark {row['expected_margin']:+.1f} | σ {row['margin_sigma']:.2f} | S/G {row['signal_to_noise']:.3f}")
        form=layer.get('recent_form_profile',{})
        for side,label in (('home','Ev'),('away','Dep')):
            item=form.get(side,{})
            lines.append(f"{label} SON MAÇ FORMU: {item.get('status','VERİ YOK')} | son 5 fark ort. {item.get('recent_margin_mean','VERİ YOK')} | önceki maçlar baz çizgisi {item.get('baseline_margin_mean','VERİ YOK')} | trend Δ {item.get('trend_delta','VERİ YOK')} | son maç anomali {item.get('anomaly_status','VERİ YOK')} | model girdisi HAYIR")
        for side,label in (('home','Ev'),('away','Dep')):
            item=rest.get(side,{})
            lines.append(f"{label} fikstür yoğunluğu: son 7 günde {item.get('games_in_prior_7_days','VERİ YOK')} maç | 4/7 {item.get('schedule_status','VERİ YOK')}")
        lines.append(f"Kupon korelasyonu: {cov.get('coupon_correlation_status','VERİ YOK')} | farklı maç ortak yolları olmadan bağımsızlık varsayımı yapılmadı.")
        line_view=cov.get('market_line_comparisons',{})
        if not line_view.get('lines'):
            lines.append("PERİYOT/TAKIM PİYASA ÇİZGİLERİ: VERİ YOK | model dağılımı ile kıyaslanacak doğrulanmış barem bulunamadı.")
        for item in line_view.get('lines',[]):
            probs=item['raw_probabilities']
            lines.append(f"PİYASA {item['period']} {item['market']} {item['line']:+g}: model {item['model_mean']:.2f} | edge {item['edge_points']:+.2f} | σ {item['model_sigma']:.2f} | P05–P95 {item['model_p05']:.1f}–{item['model_p95']:.1f} | ham dağılım {probs} | implied {item['implied_probabilities_with_vig'] or 'VERİ YOK'} | no-vig olasılık {item['no_vig_probabilities'] or 'VERİ YOK'} | adil oran {item['no_vig_fair_decimal_odds'] or 'VERİ YOK'} | NOT_CALIBRATED")
        context=layer.get('context_evidence',{})
        lines.append(f"BAĞLAM VERIFIED: oyuncu Ev={context.get('verified',{}).get('player_inputs',{}).get('home','VERİ YOK')} / Dep={context.get('verified',{}).get('player_inputs',{}).get('away','VERİ YOK')} | dinlenme/7g fikstür Ev={context.get('verified',{}).get('rest_schedule',{}).get('home','VERİ YOK')} / Dep={context.get('verified',{}).get('rest_schedule',{}).get('away','VERİ YOK')} | koç={context.get('verified',{}).get('coach_change','VERİ YOK')} | saha/nötr={context.get('verified',{}).get('venue_neutral_site','VERİ YOK')}")
        lines.append(f"BAĞLAM SCENARIO: koç/saha senaryosu projeksiyona uygulanmadı | doğrulanmamış oyuncu etkisi 0.0 | senaryo etkisi 0.0 | {context.get('scenario',{}).get('applied_to_projection',False)}")
        lines.append('Kümülatif fark Δ1→Δ2→Δ3→Δ4: '+' → '.join(f"{v:+.1f}" for v in cov['cumulative_margin']))
        lines.append('Senaryolar: '+' | '.join(f"{k} {v}" for k,v in sorted(cov['scenario_counts'].items())))
        lines.append(f"Piyasa: {layer['market_decision']['market_status']} | {layer['market_decision']['decision']}")
    diagnostics=p.get('evidence_diagnostics',{})
    roster_diag=diagnostics.get('roster',{})
    rotation_diag=diagnostics.get('rotation',{})
    market_diag=diagnostics.get('market',{})
    if diagnostics:
        lines.append('<b>KANIT KABUL/RET TANISI</b>')
        src=diagnostics.get('sources',{})
        model_src=diagnostics.get('model_sources',{})
        lines.append(f"MODEL / KAYNAK: {esc(model_src.get('status','VERİ YOK'))} | {model_src.get('source_count',0)}/16 | {esc(', '.join(model_src.get('sources',[])) or 'VERİ YOK')} (tarihsel model girdisi)")
        lines.append(f"ÇOK KAYNAKLI KANIT HAVUZU: {esc(src.get('status','VERİ YOK'))} | {src.get('source_count',0)}/16 | {esc(', '.join(src.get('sources',[])) or 'VERİ YOK')}")
        consensus=roster_diag.get('source_consensus',{})
        roster_sources=roster_diag.get('source_inventory',{})
        lines.append(f"Kadrolar: {esc(roster_diag.get('outcome','NOT_RECORDED'))} | {esc(consensus.get('status','VERİ YOK'))} | aktif kaynak {roster_sources.get('source_count',0)}/16 ({esc(', '.join(roster_sources.get('sources',[])) or 'VERİ YOK')}) | uzlaşma {consensus.get('counts',{}).get('CONSENSUS',0)} | çelişki {consensus.get('counts',{}).get('CONFLICT',0)} | tek kaynak {consensus.get('counts',{}).get('SINGLE_SOURCE_UNCONFIRMED',0)} | durum {esc(roster_diag.get('error_code') or p.get('roster_evidence',{}).get('status','UNKNOWN'))}")
        maturity=roster_diag.get('evidence_maturity',{})
        lines.append(f"Kadro bilgi olgunluğu: {esc(maturity.get('status','VERİ YOK'))} | katman {esc(maturity.get('tier','NO_OBSERVATION'))} | maça kalan Δt {maturity.get('delta_seconds')} sn | belirsizlik {esc(maturity.get('uncertainty','HIGH'))}")
        for signal in p.get('roster_evidence',{}).get('pre_signals',[])[:12]:
            team_label=signal.get('team_abbreviation') or signal.get('team_name') or 'TAKIM BİLİNMİYOR'
            lines.append(f"ÖN SİNYAL · {esc(signal.get('player','Oyuncu kimliği yok'))} ({esc(str(team_label))}) | {esc(signal.get('status','DURUM YOK'))} | {esc(signal.get('source_status','ÖN SİNYAL'))} | kaynak {esc(', '.join(signal.get('sources',[])) or 'VERİ YOK')} | model etkisi YOK")
        roster_payload=p.get('roster_evidence',{})
        lines.append('İlk beş / starting five: '+esc(roster_payload.get('first_five_status','VERİ YOK'))+
            ' | doğrulanmış gözlem '+str(len(roster_payload.get('first_five_observations',[])))+
            ' | bu sürümde doğrulanmış ilk beş kaynağı bağlı değil.')
        lines.append(f"NBA RESMÎ PDF: aşama {esc(roster_diag.get('official_stage') or 'NOT_REACHED')} | kod {esc(roster_diag.get('official_code') or 'NO_CODE')} | ayrıştırılan satır {roster_diag.get('official_parsed_rows',0)} | maç satırı {roster_diag.get('official_fixture_rows',0)} | saat doğrulandı {'EVET' if roster_diag.get('official_pdf_clock_verified') is True else 'HAYIR'} | en güncel rapor doğrulandı {'EVET' if roster_diag.get('latest_report_verified') is True else 'HAYIR'}")
        lines.append(f"Rotasyon: {esc(rotation_diag.get('outcome','NOT_RECORDED'))} | kaynak {esc(rotation_diag.get('source_consensus_status','VERİ YOK'))} ({rotation_diag.get('independent_source_count',0)}) | aday {rotation_diag.get('candidates_before',0)} → {rotation_diag.get('candidates_after',0)} | gereken geçmiş maç {rotation_diag.get('required_games',6)} | neden {esc(rotation_diag.get('error_code') or 'YOK')}")
        market_sources=market_diag.get('source_summary',{})
        market_state=market_diag.get('market_state',{})
        lines.append(f"Piyasa kanıt durumu: {esc(market_state.get('status','VERİ YOK'))} | {esc(market_state.get('code','NO_VERIFIED_EXACT_MARKET_QUOTE'))} | doğrulanmış teklif {market_state.get('quote_count',0)}")
        fixture_clock=market_diag.get('fixture_clock',{})
        if fixture_clock:
            lines.append('Fikstür saati UTC: '+esc(fixture_clock.get('fixture_start_utc','VERİ YOK'))+
                ' | TSİ: '+esc(fixture_clock.get('fixture_start_tsi','VERİ YOK'))+
                ' | ET: '+esc(fixture_clock.get('fixture_start_et','VERİ YOK')))
        lines.append(f"Piyasa: {esc(market_diag.get('outcome','NOT_RECORDED'))} | {esc(market_sources.get('status','VERİ YOK'))} | kaynak {market_sources.get('source_count',0)} | kabul {market_diag.get('accepted',0)} | ret {market_diag.get('rejected',0)} | IDDAA {esc(market_diag.get('iddaa_status','NOT_CONFIGURED'))} | durum {esc(market_diag.get('error_code') or market_diag.get('status','UNKNOWN'))}")
        if market_diag.get('fixture_reason'):
            lines.append('Piyasa alt nedeni: '+esc(market_diag['fixture_reason']))
        window=market_diag.get('discovery_window')
        if isinstance(window,dict) and window.get('commenceTimeFrom') and window.get('commenceTimeTo'):
            lines.append('Sağlayıcı olay sorgu penceresi UTC: '+esc(window['commenceTimeFrom'])+' → '+esc(window['commenceTimeTo']))
        iddaa_failure=market_diag.get('iddaa_failure')
        if isinstance(iddaa_failure,dict) and iddaa_failure.get('http_status') is not None:
            lines.append('İddaa erişim tanısı: '+esc(str(iddaa_failure.get('code')))+' | HTTP '+str(iddaa_failure['http_status']))
    sim=x.get('simulation')
    if sim:
        lines.extend([f"Monte Carlo: {sim['simulations']:,} senaryo | seed {sim['seed']}",
            f"Normal süre: Ev %{100*sim['home_regulation_win_probability']:.1f} | Dep %{100*sim['away_regulation_win_probability']:.1f} | Eşitlik %{100*sim['regulation_tie_probability']:.1f}",
            f"Toplam P05–P95: {sim['total_quantiles']['p05']:.1f}–{sim['total_quantiles']['p95']:.1f}"])
    else:lines.append('Monte Carlo: doğrulanmış skor varyansı yetersiz; hesaplanmadı.')
    lines.extend([f"Geçmiş maç: Ev {p['history']['home']['n_games']} | Dep {p['history']['away']['n_games']}",
        f"Kaynak kapsamı: {esc(', '.join(p.get('evidence_diagnostics',{}).get('sources',{}).get('sources',[])) or p['provider'])} | Tempo, kadro, sakatlık, rotasyon ve piyasa kanıtları ayrı kapılardan değerlendirilir.",
        'Skor modeli geçmiş atılan/yenilen sayıları kullanır; çeyrekler geçmiş periyot ortalamalarıdır.',
        'Olasılıklar kalibre edilmedi; skor korelasyonu 0 varsayımıdır. Uzatma dahil değil.',
        f"{generation_line} | LIVE_PREMATCH_PREDICTION",
        f"Model: {esc(p['model_version'])} | SHA {p['model_digest'][:12]}",
        f"Kaynak SHA: {p['source_digest'][:12]} | Kayıt SHA: {digest(p)[:12]}"])
    return '\n'.join(lines)


def split_analysis_html(value, limit=3600):
    """Split rendered HTML on line/word boundaries below Telegram's UTF-16 cap."""
    if type(limit) is not int or not 256 <= limit <= 4096:
        raise ValueError("TELEGRAM_SPLIT_LIMIT_INVALID")
    def units(text):
        return len(text.encode("utf-16-le")) // 2
    lines = str(value).split("\n")
    parts = []
    current = ""
    for line in lines:
        if units(line) > limit:
            if current:
                parts.append(current)
                current = ""
            words = line.split(" ")
            chunk = ""
            for word in words:
                candidate = word if not chunk else chunk + " " + word
                if units(candidate) <= limit:
                    chunk = candidate
                else:
                    if chunk:
                        parts.append(chunk)
                    if units(word) > limit:
                        # A single pathological token is split without dropping data.
                        start = 0
                        while start < len(word):
                            end = start + max(1, limit // 2)
                            parts.append(word[start:end])
                            start = end
                        chunk = ""
                    else:
                        chunk = word
            if chunk:
                parts.append(chunk)
            continue
        candidate = line if not current else current + "\n" + line
        if units(candidate) <= limit:
            current = candidate
        else:
            if current:
                parts.append(current)
            current = line
    if current:
        parts.append(current)
    return parts or [""]


def production_service():
    path=os.getenv('PREDICTION_LEDGER_DB','/data/prediction_ledger.sqlite')
    p=Path(path).absolute()
    sha=os.getenv('ZEYNAL_RELEASE_SHA','UNKNOWN')
    if re.fullmatch('[0-9a-f]{40}',sha) is None:
        return VerifiedAnalyzeService(None,release_sha=sha,configuration_error='RELEASE_SHA_NOT_CONFIGURED')
    def existing_ledger():
        if os.path.ismount('/data') and Path('/data') in p.parents and p.resolve()==p and p.is_file():
            return LiveAnalysisLedger(p,require_legacy=True)
        return None
    # /nba and startup stay available during a transient database lock; analysis
    # retries this factory and still refuses to send an unarchived prediction.
    return VerifiedAnalyzeService(None,release_sha=sha,ledger_factory=existing_ledger)
