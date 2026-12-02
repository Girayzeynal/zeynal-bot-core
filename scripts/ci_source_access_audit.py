"""Read-only CI source access audit, distinct from fixture/player acceptance.

No forecasts, production storage, paid odds queries or credential logging.
A response, a parsed document and a verified player's availability are separate.
"""
import json
import os
import socket
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog
from providers.season_participants import participant_urls, parse_participants
from hybrid_engine.europe_native_roster_source import endpoint, fetch_native, parse_native
from hybrid_engine.current_roster import native_get, season_index, latest_report, NBA_COM_INJURY_INDEX, PREFIX
from hybrid_engine.iddaa_bulletin import Bulletin, COMPETITIONS, MARKETS, EVENTS
from hybrid_engine.provider_access import ProviderAccess, credentials
from hybrid_engine.boxes import url_for

ROWS = []
BLOCKED_HOSTS = {}
DNS = {}
ERRORS = (ValueError, KeyError, TypeError, OSError, RuntimeError, AttributeError, IndexError)


def dns(url):
    host = urlsplit(url).hostname
    if host not in DNS:
        try:
            DNS[host] = bool(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError:
            DNS[host] = False
    return DNS[host]


def add(name, url, status, ok=False, http=None, **extra):
    row = dict(source=name, url=url, dns_resolved=dns(url) if url else None,
               http_status=http, status=status, accepted=bool(ok),
               checked_at_utc=int(time.time()), **extra)
    ROWS.append(row)
    print(json.dumps(row, ensure_ascii=False, sort_keys=True), flush=True)
    return row


def native(name, provider, url, predicate):
    host = urlsplit(url).hostname
    if host in BLOCKED_HOSTS:
        add(name, url, "HOST_COOLDOWN_NO_REQUEST", blocked_by=BLOCKED_HOSTS[host])
        return None
    if not dns(url):
        add(name, url, "DNS_FAILED")
        return None
    try:
        receipt = fetch_document(provider, url)
        code = receipt.get("http_status")
        if code in (401, 403, 429):
            BLOCKED_HOSTS[host] = code
        ok = code == 200 and receipt.get("status") == "DOCUMENT_RECEIVED" and predicate(receipt["document"])
        add(name, url, "NATIVE_DOCUMENT_ACCEPTED" if ok else receipt.get("status","UNKNOWN") if code!=200 else "SCHEMA_REFUSED",
            ok, code, document_sha256=receipt.get("document_sha256"))
        return receipt if ok else None
    except ERRORS as exc:
        add(name, url, "SCHEMA_OR_TRANSPORT_ERROR", error_type=type(exc).__name__)
        return None


def core():
    local = datetime.now(ZoneInfo("Europe/Istanbul"))
    year = local.year if local.month >= 7 else local.year - 1
    season = f"{year}/{year+1}"
    # Native season participant sets and fixtures. Use exact returned IDs only.
    for league, provider, comp in (("NBA","ESPN",None),("EUROLEAGUE","EUROLEAGUE_LIVE","E"),
                                     ("EUROCUP","EUROLEAGUE_LIVE","U")):
        docs={}
        for name, url in participant_urls(league,year).items():
            r=native(league+"_PARTICIPANTS_"+name,provider,url,lambda d:isinstance(d,(dict,list)) and bool(d))
            if r is not None: docs[name]=r
        try:
            participants=parse_participants(league,year,docs)
            entries=participants["payload"]["participants"]
            add(league+"_PARTICIPANT_SCHEMA",None,"EXACT_SEASON_MEMBERSHIP_PARSED",bool(entries),count=len(entries))
        except ERRORS as exc:
            add(league+"_PARTICIPANT_SCHEMA",None,"MEMBERSHIP_UNVERIFIED",error_type=type(exc).__name__)
        url=(PREFIX+"scoreboard?dates="+local.strftime("%Y%m%d")+"&limit=1000" if league=="NBA" else
            f"https://api-live.euroleague.net/v2/competitions/{comp}/seasons/{comp}{year}/games")
        r=native(league+"_FIXTURES",provider,url,lambda d:isinstance(d,dict) and isinstance(d.get("events" if league=="NBA" else "data"),list))
        if r is None:
            for name in ("FIXTURE_SCHEMA","BOX_SCORE","ROSTER_HOME","ROSTER_AWAY"):
                add(league+"_"+name,None,"NOT_ATTEMPTED_PARENT_UNAVAILABLE")
            continue
        try:
            cat=archive_catalog(r["document"],provider=provider,season_start_year=year,
                observed_at_utc=r["observed_at_utc"],ingested_at_utc=r["ingested_at_utc"],competition_code=comp,
                regular_season_filter=True)
            fixtures=cat["payload"]["fixtures"]
            add(league+"_FIXTURE_SCHEMA",None,"FIXTURE_CATALOG_PARSED",bool(fixtures),count=len(fixtures))
            finished=[g for g in fixtures if g["completed"] and g["start_ts_utc"]<int(time.time())]
            candidate=max(finished,key=lambda g:g["start_ts_utc"]) if finished else None
            if candidate:
                box_url=url_for(dict(candidate,provider=provider,season=season))
                native(league+"_BOX_SCORE",provider,box_url,lambda d:isinstance(d,dict) and bool(d))
            else: add(league+"_BOX_SCORE",None,"NO_FINISHED_FIXTURE_IN_CATALOG")
            target=min((g for g in fixtures if not g["completed"] and g["start_ts_utc"]>int(time.time())),
                       key=lambda g:g["start_ts_utc"],default=candidate)
            for side in ("home","away"):
                label=league+"_ROSTER_"+side.upper()
                if target is None:
                    add(label,None,"NO_EXACT_FIXTURE_TEAM");continue
                club=target[side+"_team_id"]
                if league=="NBA":
                    roster_url=PREFIX+f"teams/{club}/roster?season={year+1}"
                    native(label,provider,roster_url,lambda d:isinstance(d,dict) and bool(d.get("athletes")))
                else:
                    roster_url=endpoint(league,season,club)
                    if urlsplit(roster_url).hostname in BLOCKED_HOSTS:
                        add(label,roster_url,"HOST_COOLDOWN_NO_REQUEST");continue
                    if not dns(roster_url):
                        add(label,roster_url,"DNS_FAILED");continue
                    receipt=fetch_native(roster_url)
                    code=receipt.get("http_status")
                    if code in (401,403,429):BLOCKED_HOSTS[urlsplit(roster_url).hostname]=code
                    roster=parse_native(receipt,league,season,club)
                    ok=roster["status"]=="OFFICIAL_SEASON_REGISTRATION_OBSERVED" and roster.get("mapped_player_ids",0)>0
                    add(label,roster_url,roster["status"],ok,200 if ok else code,
                        named_players=roster.get("named_players",0),mapped_player_ids=roster.get("mapped_player_ids",0))
        except ERRORS as exc:
            add(league+"_NATIVE_ADMISSION",None,"SCHEMA_OR_TRANSPORT_ERROR",error_type=type(exc).__name__)

    # Exact official NBA report URL from the current season index, not a guessed PDF.
    index_url=season_index(season)
    try:
        report=native_get(index_url,deadline=time.monotonic()+12) if dns(index_url) else {}
        add("NBA_OFFICIAL_INDEX",index_url,report.get("status","DNS_FAILED"),
            report.get("status")=="RECEIVED",200 if report.get("status")=="RECEIVED" else report.get("http_status"))
        if report.get("canonical_index_redirect_url")==NBA_COM_INJURY_INDEX:
            report=native_get(NBA_COM_INJURY_INDEX,deadline=time.monotonic()+12)
            add("NBA_OFFICIAL_CANONICAL_INDEX",NBA_COM_INJURY_INDEX,report.get("status","UNKNOWN"),
                report.get("status")=="RECEIVED",200 if report.get("status")=="RECEIVED" else report.get("http_status"))
        reference=latest_report(report["body"],int(time.time()),season) if report.get("status")=="RECEIVED" else None
        if reference:
            pdf_url=reference["source_url"]
            pdf=native_get(pdf_url,deadline=time.monotonic()+12)
            ok=pdf.get("status")=="RECEIVED" and pdf.get("body",b"").startswith(b"%PDF-")
            add("NBA_OFFICIAL_PDF",pdf_url,"PDF_BYTES_OBSERVED" if ok else pdf.get("status","UNKNOWN"),ok,
                200 if ok else pdf.get("http_status"),body_sha256=pdf.get("body_sha256"))
        else: add("NBA_OFFICIAL_PDF",None,"NO_FRESH_PDF_REFERENCE")
    except ERRORS as exc:
        add("NBA_OFFICIAL_PDF",None,"SOURCE_OR_SCHEMA_ERROR",error_type=type(exc).__name__)

    # Existing anonymous read-only market transport; no orders, no paid queries.
    with tempfile.TemporaryDirectory(prefix="zeynal-ci-") as tmp:
        bulletin=Bulletin(Path(tmp)/"iddaa")
        failed=False
        for label,url in (("IDDAA_COMPETITIONS",COMPETITIONS),("IDDAA_MARKETS",MARKETS),("IDDAA_EVENTS",EVENTS)):
            if failed:
                add(label,url,"NOT_ATTEMPTED_PARENT_UNAVAILABLE");continue
            try:
                stamp,doc,pin=bulletin.document(url,60,time.monotonic()+12)
                ok=(isinstance(doc,list) if label=="IDDAA_COMPETITIONS" else
                    isinstance(doc,dict) and isinstance(doc.get("m" if label=="IDDAA_MARKETS" else "events"),(list,dict)))
                add(label,url,"PUBLIC_DOCUMENT_OBSERVED" if ok else "SCHEMA_REFUSED",ok,200,document_sha256=pin)
                failed=not ok
            except Exception as exc:
                add(label,url,"ROBOTS_HTTP_OR_SCHEMA_UNAVAILABLE",error_type=type(exc).__name__)
                failed=True

    # Use existing credentials in headers only. No odds or paid event calls.
    try:
        access=ProviderAccess(credentials(),max_calls=2)
        for provider,path,origin in (("THE_ODDS_API","/v4/sports/","https://api.the-odds-api.com"),
                                     ("API_BASKETBALL","/status","https://v1.basketball.api-sports.io")):
            if access.configuration()[provider]!="CONFIGURED_NOT_TESTED":
                add(provider,origin+path,"KEY_NOT_AVAILABLE_IN_RUNNER");continue
            r=access.get(provider,path);doc=r.get("document")
            ok=r.get("status")=="DOCUMENT_RECEIVED" and r.get("http_status")==200 and (
                isinstance(doc,list) if provider=="THE_ODDS_API" else
                isinstance(doc,dict) and not doc.get("errors") and bool(doc.get("response")))
            add(provider,origin+path,"AUTHENTICATED_METADATA_ONLY" if ok else r.get("status","UNKNOWN"),ok,
                r.get("http_status"),quota=r.get("quota",{}),fixture_market_verified=False)
    except ERRORS as exc:
        add("AUTHENTICATED_PROVIDERS",None,"CONFIGURATION_OR_TRANSPORT_ERROR",error_type=type(exc).__name__)


def main():
    path=Path(sys.argv[1])
    try:
        core()
    finally:
        report=dict(git_sha=os.getenv("GITHUB_SHA"),run_id=os.getenv("GITHUB_RUN_ID"),
            completed_at_utc=int(time.time()),scope="REPRESENTATIVE_NATIVE_ENDPOINTS_AND_AUTH_METADATA",
            accepted=sum(r["accepted"] for r in ROWS),total=len(ROWS),results=ROWS,
            paid_market_calls=0,production_changed=False,actual_player_participation_verified=False)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    return 0 if ROWS and all(r["accepted"] for r in ROWS) else 1


if __name__=="__main__":
    raise SystemExit(main())
