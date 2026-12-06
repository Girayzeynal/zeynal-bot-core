"""Offline, opt-in observations and admission guards. Never imported by live services.

No acquisition, archive writes, coefficient updates, forecast or promotion route.
Local content pins prove consistency, not independent publisher attestation.
"""
import argparse
import json
import math
import re
import time
from collections import defaultdict
from pathlib import Path

from core.team_identity import digest
from hybrid_engine.data import Abstain, local_path

LEAGUES = frozenset(("NBA", "EUROLEAGUE", "EUROCUP"))
REQUIREMENTS = ("native_schema", "team_identity", "player_identity",
                "period_rules", "overtime_rules", "minute_rules",
                "independent_adapter_acceptance", "explicit_release_approval")
# Disjoint observation windows, in seconds of lead time. The last slot is
# strictly pregame; it is NOT a verified closing quote or a new capture job.
WINDOWS = (("-24h", 86400, 172800), ("-6h", 21600, 86400),
           ("-90m", 5400, 21600), ("-30m", 1800, 5400),
           ("-5m", 300, 1800), ("MATCH_PRETIP", 0, 300))
MAX_FILES = 128
MAX_BYTES = 32 * 1024 * 1024
MAX_ROWS = 8192


def require_supported_league(league):
    """Hard default-deny for this extension; no generic score fallback."""
    if league not in LEAGUES:
        raise Abstain("NEW_LEAGUE_ADAPTER_AND_RULE_EVIDENCE_REQUIRED")
    return league


def league_admission(league):
    try:
        require_supported_league(league)
    except Abstain:
        return dict(status="ABSTAIN_NEW_LEAGUE_UNVALIDATED",
                    required_evidence=list(REQUIREMENTS), score_authorized=False)
    return dict(status="EXISTING_LEAGUE_POLICY_UNCHANGED",
                score_authorized=False)


def sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("OFFLINE_SHA_REQUIRED")
    return value


def clock(value):
    if type(value) is not int or value <= 0:
        raise ValueError("OFFLINE_CLOCK_REQUIRED")
    return value


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("OFFLINE_FINITE_NUMBER_REQUIRED")
    return float(value)


def checked_asof(value):
    if clock(value) > int(time.time()):
        raise ValueError("OFFLINE_FUTURE_ASOF")
    return value


class ArchiveReader:
    """Explicit bounded files only. Reject symlinks and /data via local_path."""
    def __init__(self):
        self.bytes = 0
        self.files = 0

    def read(self, path):
        path = local_path(path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("OFFLINE_ARCHIVE_FILE_REQUIRED")
        self.files += 1
        if self.files > MAX_FILES:
            raise ValueError("OFFLINE_FILE_BUDGET")
        with path.open("rb") as stream:
            raw = stream.read(min(3 * 1024 * 1024, MAX_BYTES-self.bytes)+1)
        self.bytes += len(raw)
        if len(raw) > 3 * 1024 * 1024 or self.bytes > MAX_BYTES:
            raise ValueError("OFFLINE_BYTE_BUDGET")
        return json.loads(raw)

    def wrapper(self, path, expected=None):
        w = self.read(path)
        pin = sha(w["sha256"])
        if digest(w["payload"]) != pin or (expected is not None and pin != expected):
            raise ValueError("OFFLINE_ARCHIVE_PIN")
        return w["payload"]

    def provider(self, root, pin):
        pin = sha(pin)
        name = "provider-"+pin+".json"
        legacy = local_path(Path(root)/name)
        shard = local_path(Path(root)/"segments"/pin[:2]/name)
        if legacy.exists() and shard.exists():
            a, b = self.wrapper(legacy, pin), self.wrapper(shard, pin)
            if a != b:
                raise ValueError("OFFLINE_PROVIDER_DUPLICATE_CONFLICT")
            return a
        return self.wrapper(legacy if legacy.exists() else shard, pin)


def _row(fixture, provider, book, period, market, scope, line, prices,
         observed, available, published, pin, *, orientation=None):
    if period not in ("FULL", "1H", "2H", "1Q", "2Q", "3Q", "4Q"):
        raise ValueError("OFFLINE_PERIOD")
    if market not in ("TOTAL", "HOME", "AWAY", "HOME_HANDICAP", "HANDICAP", "WINNER"):
        raise ValueError("OFFLINE_MARKET")
    if line is not None and abs(number(line)) >= 1000:
        raise ValueError("OFFLINE_LINE")
    if not isinstance(prices, dict) or not prices or any(
            not isinstance(k, str) or not 1 < number(v) <= 1001 for k,v in prices.items()):
        raise ValueError("OFFLINE_DECIMAL_PRICES")
    if not clock(observed) <= clock(available) or (published is not None and clock(published)>observed):
        raise ValueError("OFFLINE_SOURCE_CLOCK")
    return dict(fixture=fixture, provider=provider, bookmaker=book,
                period=period, market=market, scope=scope, orientation=orientation,
                line=line, prices=dict(prices), observed_at_utc=observed,
                available_at_utc=available, published_at_utc=published, source_sha256=sha(pin))


def iddaa_rows(reader, path, snapshot):
    from hybrid_engine.iddaa_bulletin import matching, MARKET_SCHEMAS
    from hybrid_engine.provider_bridge import fixture_for
    fixture = fixture_for(snapshot)
    require_supported_league(fixture["league"])
    doc = reader.read(path)
    pin = digest(doc)
    if Path(path).name != "bulletin-"+pin+".json":
        raise ValueError("OFFLINE_BULLETIN_PIN")
    if doc["platform"] != "İddaa" or doc["league"] != fixture["league"]:
        raise ValueError("OFFLINE_BULLETIN_SCOPE")
    if doc.get("fixture_id") not in (None, fixture["fixture_id"]):
        raise ValueError("OFFLINE_BULLETIN_FIXTURE")
    if doc.get("opening_verified") is not False or doc.get("price_published_at_utc") is not None:
        raise ValueError("OFFLINE_UNEXPECTED_BULLETIN_CLOCK")
    for k in ("competitions", "market_definitions", "events"):
        sha(doc["source_sha256"][k])
    events = [e for e in doc["events"] if matching(
        dict(d=e["start"], hn=e["home"], an=e["away"]), snapshot)]
    if not events:
        return []
    if len(events) != 1:
        raise ValueError("OFFLINE_BULLETIN_AMBIGUOUS_FIXTURE")
    e = events[0]
    out = []
    def add(period, market, ot, line, prices, orientation=None):
        out.append(_row(fixture, "IDDAA", "IDDAA", period, market,
                        "LABEL_OT" if ot else "LABEL_REGULATION", line, prices,
                        doc["observed_at_utc"], doc["observed_at_utc"], None, pin,
                        orientation=orientation))
    for q in e.get("quotes", []):
        if q["period"] not in ("FULL_OT", "1H") or set(q["native_odd"]) != {"Alt","Üst"}:
            raise ValueError("OFFLINE_BULLETIN_TOTAL_SCHEMA")
        add("FULL" if q["period"]=="FULL_OT" else "1H", "TOTAL",
            q["period"]=="FULL_OT", q["line"],
            dict(under=q["native_odd"]["Alt"], over=q["native_odd"]["Üst"]))
    for q in e.get("normalized_markets", []):
        schema = MARKET_SCHEMAS.get((q["native_type"],q["native_subtype"]))
        if schema is None or q["market"] == "WINNER_TOTAL":
            continue
        _, period, market, ot = schema
        if (q["market"] != market or q["include_overtime"] is not ot or
                (q["period"] != period if period else q["period"] not in ("1Q","2Q","3Q","4Q")) or
                q.get("settlement_status") != "UNVERIFIED" or q.get("price_published_at_utc") is not None):
            raise ValueError("OFFLINE_BULLETIN_NORMALIZED_SCHEMA")
        # Unknown native handicap orientation: keep native line, not home-cover direction.
        if market == "HANDICAP" and q.get("handicap_orientation") != "UNVERIFIED":
            raise ValueError("OFFLINE_BULLETIN_HANDICAP_ORIENTATION")
        if market in ("TOTAL","HOME","AWAY") and set(q["prices"]) != {"under","over"}:
            raise ValueError("OFFLINE_BULLETIN_PRICE_SIDES")
        add(q["period"], market, ot, q["line"], q["prices"],
            "UNVERIFIED" if market=="HANDICAP" else None)
    return list({digest(r):r for r in out}.values())


def provider_review_rows(reader, path, root, snapshot):
    """Use a journal only as locator, replay the pinned native price receipts."""
    from hybrid_engine.provider_bridge import fixture_for, odds_observations
    p = reader.wrapper(path)
    native = p["native_price_context"]
    fixture = fixture_for(snapshot)
    if p["format"] != "CURRENT_MARKET_REVIEW_BATCH_V1" or fixture_for(native) != fixture:
        raise ValueError("OFFLINE_PROVIDER_REVIEW_FIXTURE")
    require_supported_league(fixture["league"])
    out = []
    pairs = set()
    for review in p["reviews"]:
        s = review["source"]
        if s["provider_id"] != "THE_ODDS_API":
            continue
        binding = s["event_clock_binding"]["payload"]
        pairs.add((sha(binding["discovery_receipt_sha256"]), sha(s["receipt_sha256"])))
    for d, r in sorted(pairs):
        discovery, detail = reader.provider(root,d), reader.provider(root,r)
        observations, _ = odds_observations(detail,native,discovery=discovery)
        for w in observations:
            o = w["payload"]
            if digest(o) != w["sha256"] or o["fixture"] != fixture:
                raise ValueError("OFFLINE_PROVIDER_OBSERVATION_PIN")
            s = o["source"]
            for q in o["quotes"]:
                out.append(_row(fixture,s["provider_id"],o["bookmaker"]["id"],q["period"],
                                q["market"],"UNKNOWN",q["line"],q["prices"],
                                s["captured_at_utc"],o["available_at_utc"],s["published_at_utc"],w["sha256"],
                                orientation="HOME_LINE" if q["market"]=="HOME_HANDICAP" else None))
                if len(out)>MAX_ROWS:
                    raise ValueError("OFFLINE_ROW_BUDGET")
    return out


def movement_report(rows, *, asof_utc):
    """No forward fill, no main-line guessing, no CLV or calibrated outputs."""
    checked_asof(asof_utc)
    groups = defaultdict(list)
    if len(rows)>MAX_ROWS:
        raise ValueError("OFFLINE_ROW_BUDGET")
    for r in rows:
        tip = clock(r["fixture"]["tipoff_utc"])
        require_supported_league(r["fixture"]["league"])
        if not 0 < r["observed_at_utc"] <= r["available_at_utc"] <= asof_utc or r["available_at_utc"] >= tip:
            continue
        key = (digest(r["fixture"]),r["provider"],r["bookmaker"],r["period"],r["market"],r["scope"],r["orientation"])
        groups[key].append(r)
    result=[]
    for key, values in sorted(groups.items(),key=lambda item:repr(item[0])):
        tip=values[0]["fixture"]["tipoff_utc"]
        slots={}
        for name,low,high in WINDOWS:
            hits=[r for r in values if low<=tip-r["observed_at_utc"]<high]
            if not hits:
                slots[name]=None
                continue
            stamp=max(r["observed_at_utc"] for r in hits)
            latest=[r for r in hits if r["observed_at_utc"]==stamp]
            offers=defaultdict(dict)
            for r in latest:
                offers[r["line"]][digest(r["prices"])]=r["prices"]
            conflict=any(len(v)>1 for v in offers.values())
            slots[name]=dict(observed_at_utc=stamp,lead_seconds=tip-stamp,
                available_at_utc=max(r["available_at_utc"] for r in latest),
                source_sha256=sorted({r["source_sha256"] for r in latest}),
                status="CONFLICT" if conflict else "OBSERVED",
                offers=None if conflict else [dict(line=line,prices=next(iter(ps.values())))
                    for line,ps in sorted(offers.items(),key=lambda x:repr(x[0]))])
        seen=[(k,v) for k,v in slots.items() if v is not None]
        changes=[]
        for (a,x),(b,y) in zip(seen,seen[1:]):
            if x["offers"] is None or y["offers"] is None:
                changes.append(dict(start=a,end=b,status="ABSTAIN_CONFLICT"))
                continue
            xo,yo=x["offers"],y["offers"]
            delta=None
            if (len(xo)==len(yo)==1 and xo[0]["line"] is not None and yo[0]["line"] is not None
                    and key[-1]!="UNVERIFIED"):
                delta=yo[0]["line"]-xo[0]["line"]
            before={r["line"]:r["prices"] for r in xo}
            after={r["line"]:r["prices"] for r in yo}
            odds=[dict(line=line,decimal_price_delta={s:after[line][s]-before[line][s]
                    for s in sorted(before[line].keys() & after[line].keys())})
                  for line in sorted(before.keys() & after.keys(),key=repr)]
            changes.append(dict(start=a,end=b,observed_line_delta=delta,
                                same_line_decimal_price_changes=odds,
                                status="OBSERVED_MOVEMENT_NOT_CLV"))
        result.append(dict(fixture=values[0]["fixture"],provider=key[1],bookmaker=key[2],
            period=key[3],market=key[4],scope=key[5],orientation=key[6],slots=slots,changes=changes))
    return dict(format="OFFLINE_OBSERVED_MARKET_MOVEMENT_V1",asof_utc=asof_utc,
        windows=[dict(name=k,min_lead_seconds=a,max_lead_seconds_exclusive=b) for k,a,b in WINDOWS],
        groups=result,status="OBSERVED_MOVEMENT_NOT_CLV" if result else "NO_ARCHIVED_OBSERVATIONS",
        opening_verified=False,closing_verified=False,closing_line_value=None,
        settlement_verified=False,calibration_status="NOT_CALIBRATED",
        source_requests=0,odds_api_requests=0,production_changed=False,
        evidence_limit="LOCAL_ARCHIVE_OBSERVATION_NOT_PUBLISHER_OPEN_CLOSE_OR_PIT_ATTESTATION")


def calibration_admission(training, future, *, asof_utc):
    """New extension only. Strict existing record checks; never authorize a write."""
    from hybrid_engine.calibration_guard import eligible_records, cohort_key
    checked_asof(asof_utc)
    a,b=(eligible_records(r,asof_utc=asof_utc) for r in (training,future))
    base=dict(calibration_status="NOT_CALIBRATED",automatic_coefficient_update=False,
              automatic_refit=False,automatic_promotion=False,production_changed=False)
    identity=lambda r:(cohort_key(r),sha(r["model_digest"]),r["season"])
    if len({identity(r) for r in a+b})>1 or any(r["data_class"]!="REAL_CAPTURED_PREMATCH" for r in a+b):
        return dict(base,status="ABSTAIN_MIXED_OR_NON_NATIVE_COHORT")
    if {r["fixture_id"] for r in a} & {r["fixture_id"] for r in b}:
        return dict(base,status="ABSTAIN_TRAIN_TEST_OVERLAP")
    if a and b and max(r["label_available_utc"] for r in a)>=min(r["prediction_utc"] for r in b):
        return dict(base,status="ABSTAIN_FUTURE_LABEL_LEAKAGE")
    def cell(r):
        p=r["probabilities"];return (max(range(3),key=lambda i:p[i]),min(9,int(max(p)*10)))
    cells=defaultdict(int)
    for r in a:cells[cell(r)]+=1
    missing=sorted({cell(r) for r in b if cells[cell(r)]<30})
    days=len({(r["tipoff_utc"]+10800)//86400 for r in b})
    status=("ABSTAIN_INSUFFICIENT_FUTURE_EVIDENCE" if len(a)<100 or len(b)<100 or days<20 else
            "SHADOW_PROBABILITY_CELL_INSUFFICIENT" if missing else "MANUAL_REVIEW_ONLY")
    return dict(base,status=status,training_n=len(a),future_n=len(b),days=days,
                insufficient_cells=[list(c) for c in missing])


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot",required=True,help="existing {payload,sha256} native snapshot")
    p.add_argument("--iddaa",action="append",default=[])
    p.add_argument("--review",action="append",default=[])
    p.add_argument("--provider-root")
    p.add_argument("--asof-utc",type=int,default=int(time.time()))
    args=p.parse_args()
    reader=ArchiveReader()
    snapshot=reader.wrapper(args.snapshot)
    require_supported_league(snapshot["league"])
    rows=[]
    for path in args.iddaa:
        rows.extend(iddaa_rows(reader,path,snapshot))
    if args.review and not args.provider_root:p.error("--review requires --provider-root")
    for path in args.review:
        rows.extend(provider_review_rows(reader,path,args.provider_root,snapshot))
    print(json.dumps(movement_report(rows,asof_utc=args.asof_utc),ensure_ascii=False,allow_nan=False,indent=2))


if __name__=="__main__":
    main()
