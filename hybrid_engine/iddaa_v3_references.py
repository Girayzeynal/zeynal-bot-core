"""Read-only references to existing fixture-bound Iddaa observations.

Do not read providers, reconstruct settlement, assign probabilities or alter
the V3/P0 receipt. Native quote labels, direction uncertainty and source
clock remain explicit, even if a model distribution is unavailable.
"""
from datetime import datetime
import html
import json
import math
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from core.team_identity import digest
from telegram_delivery import tsi
from hybrid_engine.iddaa_bulletin import MARKET_SCHEMAS, matching, fixture_pages

IST=ZoneInfo("Europe/Istanbul")
LABELS={"TOTAL":"Toplam","HOME":"Ev TT","AWAY":"Dep TT","HANDICAP":"Handikap","WINNER":"Sonuç"}
PERIOD={"FULL":"MS","1H":"İY","2H":"2Y","1Q":"1Ç","2Q":"2Ç","3Q":"3Ç","4Q":"4Ç"}
NUM=r"[+-]?\d{1,4}(?:[.,]\d{1,8})?"
PIN=re.compile(r"[0-9a-f]{64}")
TITLE=re.compile(r"^(.+?) · (.+?) · (Uzatma dahil|Normal süre bölümü)(?: · [^#]+)? · #(\d{1,20})$")
READING=re.compile(r"^Son okuma (.+?) · Fiyat yayın saati bilinmiyor\.$")


def _plain(s):
    return html.unescape(re.sub(r"<[^>]+>","",s))


def _context(entry):
    # Decision fixture is derived from the immutable original by mobile UI.
    fixture=entry.get("decision_fixture")
    if not isinstance(fixture,dict) or fixture.get("league")!="NBA":
        return None
    tip=entry.get("tipoff_utc")
    if (type(tip) is not int or tip<=0 or
            not all(isinstance(fixture.get(k),str) and fixture[k] for k in ("fixture_id","home","away"))):
        return None
    return dict(league="NBA",fixture_id=fixture["fixture_id"],fixture_start_utc=tip,
                home=dict(official_name=fixture["home"]),away=dict(official_name=fixture["away"]))


def _header(text,ctx,now):
    lines=_plain(text).splitlines()
    for i,line in enumerate(lines[:-2]):
        if line!="🇹🇷 İddaa · NBA":
            continue
        end=" · "+tsi(ctx["fixture_start_utc"])
        fixture=lines[i+1]
        if not fixture.endswith(end):
            continue
        sides=fixture[:-len(end)].split(" – ")
        read=READING.fullmatch(lines[i+2])
        if len(sides)!=2 or read is None:
            continue
        try:
            stamp=int(datetime.strptime(read[1],"%d.%m.%Y %H:%M:%S TSİ").replace(tzinfo=IST).timestamp())
            if (0<stamp<=now and stamp<ctx["fixture_start_utc"] and
                    matching(dict(d=ctx["fixture_start_utc"],hn=sides[0],an=sides[1]),ctx)):
                return stamp,lines[i+3:]
        except (ValueError,TypeError,OverflowError,KeyError):
            continue
    return None


def _offer(title,prices,scope,native_id):
    title=" ".join(title.split())
    for template,period,kind,ot in MARKET_SCHEMAS.values():
        if period is None or kind not in LABELS:
            continue
        if (scope=="Uzatma dahil") is not ot:
            continue
        pattern=re.escape(" ".join(template.split()))
        pattern=pattern.replace(re.escape("{0}"),"("+NUM+")").replace(re.escape("{h}"),"("+NUM+")")
        m=re.fullmatch(pattern,title)
        if m is None:
            continue
        line=m[1] if m.groups() else None
        if line is not None:
            value=float(line.replace(",","."))
            if not math.isfinite(value) or abs(value)>=1000 or (kind!="HANDICAP" and value<=0):
                return None
        # Only a complete native outcome set. No guessing missing sides.
        expected={"Alt","Üst"} if kind in ("TOTAL","HOME","AWAY") else (
            {"1","0","2"} if kind=="WINNER" and period!="FULL" else {"1","2"})
        sides=[]
        for part in prices.split(" / "):
            quote=re.fullmatch(r"(Alt|Üst|1|0|2) (\d{1,4}(?:[.,]\d{1,8})?)",part)
            if quote is None:
                return None
            price=float(quote[2].replace(",","."))
            if not 1<price<=1001:
                return None
            sides.append(quote[1])
        if len(sides)!=len(expected) or set(sides)!=expected:
            return None
        return dict(period=period,kind=kind,line=line,scope="UZ" if ot else "NS",
                    prices=prices,native_id=int(native_id),
                    handicap_orientation_verified=kind!="HANDICAP")
    return None


def references(entry,now):
    """Exact fixture header plus known native offer scope; presentation only."""
    ctx=_context(entry)
    if ctx is None or type(now) is not int:
        return []
    pages=entry.get("section_pages",{}).get("iddaa",[])
    if not isinstance(pages,list) or len(pages)>128:
        return []
    groups={}
    for page in pages:
        if not isinstance(page,str) or len(page)>16000:
            continue
        h=_header(page,ctx,now)
        if h is None:
            continue
        stamp,lines=h
        group=groups.setdefault(stamp,{"rows":{},"conflicts":set()})
        for line in lines:
            match=TITLE.fullmatch(line)
            if match is None:
                continue
            row=_offer(*match.groups())
            if row is None:
                continue
            key=row["native_id"]
            old=group["rows"].get(key)
            if old is not None and old!=row:
                group["conflicts"].add(key)
            else:
                group["rows"][key]=row
    if not groups:
        return []
    stamp=max(groups)
    group=groups[stamp]
    expiry=entry.get("iddaa_bulletin_expires_at_utc")
    fresh=(type(expiry) is int and stamp<=now<min(expiry,stamp+60,ctx["fixture_start_utc"])
           and not entry.get("restored_archive_session"))
    return [dict(row,observed_at_utc=stamp,fresh=bool(fresh))
            for key,row in group["rows"].items() if key not in group["conflicts"]]


def reference_text(row):
    scope_label="Uzatma dahil" if row["scope"]=="UZ" else "Normal süre"
    text=PERIOD[row["period"]]+" "+LABELS[row["kind"]]+" ["+scope_label+"]"
    if row["line"] is not None:
        text+=" "+row["line"].replace(".",",")
    text+=" · "+row["prices"]
    if not row["handicap_orientation_verified"]:
        text+=" · H? yön teyitsiz"
    return "• "+html.escape(text+" · #"+str(row["native_id"]))


def reference_block(rows):
    if not rows:
        return []
    stamp=rows[0]["observed_at_utc"]
    return ["<b>İddaa — ayrı kaynak referansı (V3 olasılığı değil)</b>",
            ("Güncel okuma" if rows[0]["fresh"] else "Arşiv okuması")+" · "+tsi(stamp),
            "NS: normal süre · UZ: uzatma dahil · Yayın saati bilinmiyor.",
            *[reference_text(r) for r in rows],
            "Olasılık/edge bağlı değil · CLV=None."]


def period_view(entry,body,now):
    """Refresh display from already read references, never from a provider."""
    rows=[r for r in references(entry,now) if r["period"]!="FULL"]
    if not rows:
        return body
    if entry.get("p0_candidate_sha256"):
        # P0 is not V3. Keep the source entirely separate.
        extra=["<b>Ayrı piyasa gözlemi — P0 hesabına uygulanmadı</b>"]+reference_block(rows)
    else:
        labels={"1Q":"1. çeyrek","2Q":"2. çeyrek","3Q":"3. çeyrek","4Q":"4. çeyrek",
                "1H":"İlk yarı","2H":"İkinci yarı"}
        totals={}
        present={r['period'] for r in rows}
        for r in rows:
            if r["kind"]=="TOTAL" and r["scope"]=="NS":
                totals.setdefault(r["period"],[]).append(r)
        lines=[]
        for line in body.splitlines():
            for period,label in labels.items():
                if line.startswith("• <b>"+label+"</b> ") and line.endswith(" | geçerli bağlı barem yok") and period in totals:
                    # No probabilities or delta unless actual bound V3 row exists.
                    suffix=" | İddaa NS "+totals[period][0]["line"].replace(".",",")+" · kaynak referansı"
                    if len(totals[period])>1:suffix+=" · +"+str(len(totals[period])-1)+" alternatif"
                    line=line[:-len(" | geçerli bağlı barem yok")]+html.escape(suffix)
                    break
                if line.startswith("• <b>"+label+"</b> ") and line.endswith(" | geçerli bağlı barem yok") and period in present:
                    line=line[:-len(" | geçerli bağlı barem yok")]+" | toplam baremi yok; diğer İddaa gözlemleri aşağıda"
                    break
            lines.append(line)
        body="\n".join(lines)
        extra=reference_block(rows)
    candidate=body+"\n\n"+"\n".join(extra)
    if len(candidate.encode("utf-16-le"))//2>3400:
        candidate=body+"\n\nİddaa kapsamlı kaynak referansları Piyasa sekmesinde."
    return candidate


def with_cached_pages(entry,root,now):
    """Use an existing hash-pinned, fixture-specific bulletin only.

    Bounded read-only scan; refuse ambiguous/corrupt latest records. No
    provider object is constructed and no network transport is reachable.
    """
    ctx=_context(entry)
    if ctx is None:
        return entry
    old=references(entry,now)
    if old and old[0]["fresh"]:
        return entry
    root=Path(root).absolute()
    if not root.is_dir() or root.resolve()!=root:
        return entry
    paths=list(root.glob("bulletin-*.json"))
    if len(paths)>2048:
        return entry
    used=0;candidates=[]
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            size=path.stat().st_size
            if size>4*1024*1024:
                continue
            used+=size
            if used>32*1024*1024:
                return entry
            rec=json.loads(path.read_text())
            if (path.stem!="bulletin-"+digest(rec) or rec.get("platform")!="İddaa"
                    or rec.get("league")!="NBA" or rec.get("fixture_id")!=ctx["fixture_id"]
                    or rec.get("price_published_at_utc") is not None):
                continue
            stamp=rec.get("observed_at_utc")
            pins=rec.get("source_sha256")
            if (type(stamp) is not int or not 0<stamp<=now or stamp>=ctx["fixture_start_utc"]
                    or not isinstance(pins,dict) or set(pins)!={"competitions","market_definitions","events"}
                    or any(not isinstance(p,str) or PIN.fullmatch(p) is None for p in pins.values())):
                continue
            event,=rec["events"]
            if not matching(dict(d=event["start"],hn=event["home"],an=event["away"]),ctx):
                continue
            candidates.append((stamp,path.stem,rec))
        except (OSError,ValueError,KeyError,TypeError,OverflowError):
            continue
    if not candidates:
        return entry
    latest=max(x[0] for x in candidates)
    top=[x for x in candidates if x[0]==latest]
    if len(top)!=1 or old and old[0]["observed_at_utc"]>latest:
        return entry
    try:
        pages=fixture_pages(top[0][2])
        if not pages:
            return entry
        copy=dict(entry,section_pages=dict(entry.get("section_pages",{}),iddaa=pages),
                  iddaa_bulletin_expires_at_utc=min(latest+60,ctx["fixture_start_utc"]))
        return copy if references(copy,now) else entry
    except (ValueError,KeyError,TypeError,OverflowError):
        return entry
