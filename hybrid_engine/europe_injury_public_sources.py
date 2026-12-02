"""Bounded, robots-gated EuroLeague public-source INDEX discovery only.

Official league news and native season roster are separate existing adapters.
These three editorial sources and two exact-match club news indexes are
observational candidates, never claims of fixture-specific player availability.
No login, paid feed, RotoWire, X scraping, medical inference, score changes,
or access-control bypass. HTTP/network failures are explicit.
"""
import hashlib
import base64
import json
from datetime import datetime
from zoneinfo import ZoneInfo
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlsplit,urljoin,quote
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
import requests

VERSION="PUBLIC_EUROPE_NEWS_CANDIDATE_HUB_V1"
SITE_URLS=(
    ("BASKETBALL_SPHERE","https://basketballsphere.com/en/injuries/euroleague/"),
    ("EUROHOOPS","https://www.eurohoops.net/en/euroleague/"),
    ("BASKETLOGY","https://basketlogy.com/basketbol-sakatlik-raporu/"),
)
UA="ZeynalBasketballSourceAudit/1.0"
MAX_BYTES=256*1024
MAX_INDEX_BYTES=1024*1024
MAX_ROBOTS=32768
MAX_FETCH_SECONDS=2.0
COOLDOWN=900
TIME_BUDGET=3.8
MAX_CLUB_SITES=2
_NAME=re.compile(r"[^a-z0-9]+")


def name_key(value):
    if not isinstance(value,str):
        return ""
    norm=unicodedata.normalize("NFKD",value).casefold()
    return _NAME.sub("","".join(c for c in norm if not unicodedata.combining(c)))


# Explicitly reviewed sponsor/official-display aliases only. Never infer a
# club from a city substring or an arbitrary fuzzy-name similarity score.
KNOWN_ALIASES={
    "panathinaikosaktorathens":"euroleague_panathinaikos_athens",
    "panathinaikosaktor":"euroleague_panathinaikos_athens",
    "fenerbahcebeko":"euroleague_fenerbahce_istanbul",
    "fenerbahcebekoistanbul":"euroleague_fenerbahce_istanbul",
    "fenerbahcetarfinistanbul":"euroleague_fenerbahce_istanbul",
    "crvenazvezdameridianbetbelgrade":"euroleague_crvena_zvezda_belgrade",
    "anadoluefes":"euroleague_anadolu_efes_istanbul",
    "anadoluefesistanbul":"euroleague_anadolu_efes_istanbul",
    "olympiacospiraeus":"euroleague_olympiacos",
    "partizanmozzartbet":"euroleague_partizan_belgrade",
    "partizanmozzartbetbelgrade":"euroleague_partizan_belgrade",
    "zalgiriskaunas":"euroleague_zalgiris",
    "crvenazvezdameridianbet":"euroleague_crvena_zvezda_belgrade",
    "maccabirapydtelaviv":"euroleague_maccabi_tel_aviv",
    "realmadrid":"euroleague_real_madrid",
}


def sources_for(ctx):
    """Relevant clubs by canonical identity and explicit sponsor aliases.

    The 82-entry directory is the team registry, NOT an injury source.
    EuroLeague additionally reviews three editorial indexes; EuroCup gets
    its exact two official club indexes, never EuroLeague-specific articles.
    """
    league=ctx.get("league") if isinstance(ctx,dict) else None
    if league not in ("EUROLEAGUE","EUROCUP"):
        return []
    rows=([dict(name=name,url=url,kind="SECONDARY_EDITORIAL")
           for name,url in SITE_URLS] if league=="EUROLEAGUE" else [])
    from hybrid_engine.official_all_82_club_batch import load_all_82
    clubs=[c for c in load_all_82() if c["league"]==league]
    by_name={name_key(c["official_team_name"]):c for c in clubs}
    by_key={c["club_key"]:c for c in clubs}
    selected=set()
    for side in ("home","away"):
        name=name_key(ctx.get(side,{}).get("official_name"))
        club=by_name.get(name)
        if club is None and league=="EUROLEAGUE":
            key=KNOWN_ALIASES.get(name)
            club=by_key.get(key) if key else None
        if club is not None:
            selected.add(club["club_key"])
    rows.extend(dict(name=c["club_key"],url=c["official_news_entry_url"],
                     kind="OFFICIAL_CLUB_INDEX") for c in clubs
                if c["club_key"] in selected)
    return rows


# Bind secondary-source names only to a known official team registry identity.
# Never infer matches by city substring, player name, or edit distance.
def _official_team_key(league, name):
    from hybrid_engine.official_all_82_club_batch import load_all_82
    key=name_key(name)
    if not key or league not in ("EUROLEAGUE","EUROCUP"):
        return None
    matches={c["club_key"] for c in load_all_82()
             if c["league"]==league and name_key(c["official_team_name"])==key}
    if len(matches)==1:
        return next(iter(matches))
    if league=="EUROLEAGUE":
        aliases=dict(KNOWN_ALIASES)
        # Only curated aliases that unambiguously identify a club.
        aliases.update({
            "panathinaikos":"euroleague_panathinaikos_athens",
            "zalgiris":"euroleague_zalgiris",
            "fenerbahce":"euroleague_fenerbahce_istanbul",
            "baskonia":"euroleague_baskonia_vitoria_gasteiz",
            "asvel":"euroleague_ldlc_asvel_villeurbanne",
            "barcelona":"euroleague_fc_barcelona",
            "bayern":"euroleague_fc_bayern_munich",
            "besiktas":"euroleague_besiktas_istanbul",
            "dubai":"euroleague_dubai_basketball",
            "fenerbahce":"euroleague_fenerbahce_istanbul",
            "maccabitelaviv":"euroleague_maccabi_tel_aviv",
            "milano":"euroleague_ea7_emporio_armani_milan",
            "olympiacos":"euroleague_olympiacos",
            "paris":"euroleague_paris_basketball",
            "partizan":"euroleague_partizan_belgrade",
            "realmadrid":"euroleague_real_madrid",
            "valencia":"euroleague_valencia_basket",
            "virtus":"euroleague_virtus_bologna",
            "hapoeltelaviv":"euroleague_hapoel_tel_aviv",
            "crvenazvezda":"euroleague_crvena_zvezda_belgrade",
            "anadoluefes":"euroleague_anadolu_efes_istanbul",
            "efes":"euroleague_anadolu_efes_istanbul",
        })
        candidate=aliases.get(key)
        known={c["club_key"] for c in load_all_82() if c["league"]==league}
        return candidate if candidate in known else None
    return None


def _article_matches_index_competition(source_url, candidate_url):
    """Reject generic injury categories and links to another competition.

    A same-host URL is not sufficient proof of topic relevance.
    """
    parent=urlsplit(source_url)
    child=urlsplit(candidate_url)
    path=child.path.lower().rstrip("/")+"/"
    host=parent.hostname or ""
    # A pagination index is not an injury article. Previously /page/2 and
    # /page/3 were shown as articles merely because the parent URL contained
    # "injuries". Do not read or label these navigation pages as news.
    if re.search(r"/page/[1-9][0-9]*/$",path):
        return False
    # A global category portal is not a specific report; do not follow
    # another competition's injury pages regardless of which source linked it.
    if (path in ("/en/injuries/","/injuries/","/en/injury/",
                 "/en/injuries/nba/","/en/injuries/eurocup/") or
        any(route in path for route in ("/nba/","/injuries/nba/",
                                        "/injuries/eurocup/"))):
        return False
    if "basketballsphere.com" in host:
        return (path.startswith("/en/injuries/euroleague/") and
                path!="/en/injuries/euroleague/")
    if "eurohoops.net" in host:
        return not any(x in path for x in ("/nba/","/eurocup/","/bcl/"))
    if "basketlogy.com" in host:
        return not any(x in path for x in ("/nba/","/eurocup/"))
    return True


def _safe_url(value):
    u=urlsplit(value)
    return (u.scheme=="https" and bool(u.hostname) and u.username is None and
            u.password is None and u.port is None and not u.query and not u.fragment and
            u.hostname not in ("localhost","127.0.0.1","0.0.0.0") and
            all(c.isascii() and (c.isalnum() or c in "-.") for c in u.hostname))


def request(url,*,mime="text/html",limit=MAX_BYTES):
    """Small fixed HTTPS request: no redirects, HTML-only, no exception leaks."""
    if not _safe_url(url):
        return dict(status="URL_REFUSED")
    try:
        began=time.monotonic()
        with requests.get(url,headers={"User-Agent":UA,"Accept":mime},
                          timeout=(0.5,0.8),allow_redirects=False,stream=True) as r:
            if r.status_code!=200:
                return dict(status=("SOURCE_RATE_LIMITED" if r.status_code==429 else
                                    "SOURCE_HTTP_NOT_200"),http_status=r.status_code,
                            retry_after=r.headers.get("Retry-After","")[:128])
            reported=r.headers.get("Content-Type","").split(";",1)[0].strip().lower()
            if reported!=mime:
                return dict(status="SOURCE_UNEXPECTED_MIME",mime=reported[:50])
            parts=[];total=0
            for buf in r.iter_content(chunk_size=8192):
                if time.monotonic()-began>MAX_FETCH_SECONDS:
                    return dict(status="SOURCE_DEADLINE")
                total+=len(buf)
                if total>limit:
                    # Discarding all already received text made large but
                    # accessible Eurohoops/club indexes falsely look empty.
                    # Keep ONLY the bounded first HTML bytes; do not treat
                    # an incomplete robots policy as permission to fetch.
                    if mime!="text/html":
                        return dict(status="SOURCE_OVERSIZE")
                    available=max(0,limit-(total-len(buf)))
                    if available:parts.append(buf[:available])
                    return dict(status="RECEIVED_PARTIAL",body=b"".join(parts),
                                truncated=True)
                parts.append(buf)
        return dict(status="RECEIVED",body=b"".join(parts),http_status=200)
    except requests.Timeout:
        return dict(status="SOURCE_TIMEOUT")
    except requests.RequestException:
        return dict(status="SOURCE_UNREACHABLE")


def _title(body):
    soup=BeautifulSoup(body[:MAX_INDEX_BYTES],"html.parser")
    title=soup.title.get_text(" ",strip=True) if soup.title else ""
    return re.sub(r"\s+"," ",title)[:160]


def _page_candidates(body,source_url,*,participation=False):
    """Unverified *public index* hints only; not player/fixture identities.

    Whitelist table statuses, drop conflicting duplicates and retain short
    metadata only. Article links are same HTTPS host and never followed here.
    """
    soup=BeautifulSoup(body[:MAX_INDEX_BYTES],"html.parser")
    statuses={"out":"OUT_SITE_REPORTED","doubtful":"DOUBTFUL_SITE_REPORTED",
              "day to day":"DAY_TO_DAY_SITE_REPORTED","cleared":"CLEARED_SITE_REPORTED",
              "questionable":"QUESTIONABLE_SITE_REPORTED","uncertain":"QUESTIONABLE_SITE_REPORTED",
              "game-time":"QUESTIONABLE_SITE_REPORTED","game time":"QUESTIONABLE_SITE_REPORTED",
              "game-time decision":"QUESTIONABLE_SITE_REPORTED","ready":"CLEARED_SITE_REPORTED",
              "oynamayacak":"OUT_SITE_REPORTED","şüpheli":"QUESTIONABLE_SITE_REPORTED"}
    found={};conflicts=set()
    # Basketball Sphere has TWO distinct layouts: newest league-wide
    # Player/Team/Status rows and 20 per-club Player/Status tables. Formerly
    # only the first six tables were inspected and all club sections missed.
    host=urlsplit(source_url).hostname
    club_sections=(host=="basketballsphere.com" and urlsplit(source_url).path.startswith("/en/injuries/euroleague/")) or host in ("basketnews.com","www.euroleaguebasketball.net")
    labels={"player":("player","playername","oyuncu","oyuncuadi"),
            "team":("team","club","takim"),
            "status":("status","injurystatus","availability","durum","injury")}
    for table in soup.find_all("table")[:32]:
        header=table.find("tr")
        if header is None:continue
        headings=[name_key(x.get_text(" ",strip=True))
                  for x in header.find_all(["th","td"])]
        chosen={field:next((i for i,h in enumerate(headings) if h in variants),None)
                for field,variants in labels.items()}
        if chosen["player"] is None or chosen["status"] is None:continue
        fixed_team=None
        if chosen["team"] is None:
            if not club_sections:continue
            # A table without a Team column MUST be directly preceded by
            # a recognized club heading, not merely a generic league heading.
            prior=table.find_previous(["h2","h3","h4"])
            if prior is None or (not participation and prior.name not in ("h3","h4") and host=="basketballsphere.com"):continue
            label=prior.get_text(" ",strip=True)
            if _official_team_key("EUROLEAGUE",label) is None:
                continue
            fixed_team=label
        for tr in table.find_all("tr")[1:81]:
            cells=tr.find_all(["th","td"])
            if len(cells)<=max(x for x in chosen.values() if x is not None):
                continue
            player=cells[chosen["player"]].get_text(" ",strip=True)
            team=(cells[chosen["team"]].get_text(" ",strip=True)
                  if chosen["team"] is not None else fixed_team)
            status=cells[chosen["status"]].get_text(" ",strip=True)
            official_key=_official_team_key("EUROLEAGUE",team) if club_sections else None
            key=(name_key(player),official_key or name_key(team))
            if not all(key) or len(player)>85 or len(team)>90:continue
            mapped=statuses.get(status.casefold().strip())
            if mapped is None:continue
            round_index=next((i for i,h in enumerate(headings) if h in ("round","gameround","matchday")),None)
            round_match=re.fullmatch(r"(?:Round\s+)?([1-9][0-9]?)",cells[round_index].get_text(" ",strip=True),re.I) if round_index is not None and round_index<len(cells) else None
            value=dict(player_text=player[:85],team_text=team[:90],
                       source_round=int(round_match.group(1)) if round_match else None,
                       source_reported_status=mapped,
                       official_player_id=None,fixture_id=None,
                       source_publication_verified=False,
                       match_availability_verified=False,model_input=False)
            if participation and host=="basketballsphere.com":
                # Only the actual injury-column anchor is a report lead;
                # player profile/expected return links are not report proof.
                injury_index=next((i for i,h in enumerate(headings) if h in ("injury","injuryreason")),None)
                if injury_index is not None and injury_index<len(cells):
                    cell=cells[injury_index]
                    value["source_injury_text"]=cell.get_text(" ",strip=True)[:200]
                    reports=[]
                    for anchor in cell.find_all("a",href=True):
                        href=urljoin(source_url,anchor["href"])
                        parsed=urlsplit(href)
                        if (_safe_url(href) and parsed.hostname==host
                            and re.fullmatch(r"/en/[a-z0-9-]{5,200}/?",parsed.path)
                            and not parsed.path.startswith("/en/players/")):
                            reports.append(href)
                    value["source_report_urls"]=sorted(set(reports))[:4]
            if participation:
                # Preserve distinct statuses and round evidence; conflicting
                # reports are resolved by the binder, not silently deleted.
                key=(*key,mapped,value["source_round"])
            if key in found and found[key]["source_reported_status"]!=mapped:
                conflicts.add(key)
            # Preserve first table evidence when the same status occurs in
            # the club section; never select between conflicting statuses.
            if key not in found:
                found[key]=value
            elif participation and host=="basketballsphere.com":
                prior=found[key]
                prior["source_report_urls"]=sorted(set(prior.get("source_report_urls",[])+value.get("source_report_urls",[])))[:4]
                if not prior.get("source_injury_text") and value.get("source_injury_text"):
                    prior["source_injury_text"]=value["source_injury_text"]
    rows=[v for k,v in found.items() if k not in conflicts][:(160 if participation else 96)]
    root=urlsplit(source_url)
    links=[];seen=set()
    for a in soup.find_all("a",href=True):
        label=a.get_text(" ",strip=True)
        raw_href=a["href"]
        if not isinstance(raw_href,str) or len(raw_href)>512:
            continue
        if not any(word in name_key(label+" "+raw_href) for word in ("injur","sakat","absenc","sidelin","ruledout","willmiss","rosterupdate","formagiyemeyecek")):
            continue
        href=urljoin(source_url,raw_href)
        parsed=urlsplit(href)
        if (parsed.scheme!="https" or parsed.hostname!=root.hostname or
            parsed.query or parsed.fragment or not parsed.path.startswith("/") or
            not _article_matches_index_competition(source_url,href)):
            continue
        if href not in seen and href!=source_url:
            seen.add(href)
            links.append(dict(url=href,title=re.sub(r"\s+"," ",label)[:100],
                              article_read=False,publication_time_verified=False))
        if len(links)>=4:break
    return rows,links


def _word_text(value):
    if not isinstance(value,str):return ""
    raw=unicodedata.normalize("NFKD",value).casefold().replace("ı","i")
    return re.sub(r"[^a-z0-9]+"," ","".join(c for c in raw if not unicodedata.combining(c))).strip()


def _contains_words(text,value):
    key=_word_text(value)
    return bool(key and (" "+key+" ") in (" "+_word_text(text)+" "))


def _opponent_names(ctx,side):
    other="away" if side=="home" else "home"
    name=ctx.get(other,{}).get("official_name","")
    key=_official_team_key(ctx.get("league"),name)
    reviewed={
        "euroleague_anadolu_efes_istanbul":("Anadolu Efes","Anadolu Efes Istanbul"),
        "euroleague_valencia_basket":("Valencia Basket","Valencia Basketball"),
    }
    return tuple(x for x in (name,*reviewed.get(key,())) if x)


def _efes_embedded_news(soup):
    """Decode bounded JSON from the actual archived Next.js newsData prop.
    No JavaScript execution, invented API, cross-host or redirect following.
    startDate lacks an offset in the observed source: discovery only.
    """
    rows={}
    for tag in soup.find_all("script")[:96]:
        raw=tag.string or tag.get_text()
        if not raw or len(raw)>MAX_INDEX_BYTES:continue
        match=re.fullmatch(r"self\.__next_f\.push\((\[.*\])\)\s*;?",raw.strip(),re.S)
        if not match:continue
        try:frame=json.loads(match[1])
        except (ValueError,TypeError,RecursionError):continue
        if not isinstance(frame,list) or len(frame)!=2 or frame[0]!=1 or not isinstance(frame[1],str):continue
        for line in frame[1].splitlines():
            if '"newsData"' not in line or ":" not in line:continue
            prefix,value=line.split(":",1)
            if not re.fullmatch(r"[0-9a-f]+",prefix):continue
            try:tree=json.loads(value)
            except (ValueError,TypeError,RecursionError):continue
            stack=[(tree,0)]
            while stack:
                node,depth=stack.pop()
                if depth>32:continue
                if isinstance(node,list):
                    stack.extend((v,depth+1) for v in node[:128])
                elif isinstance(node,dict):
                    items=node.get("newsData")
                    if isinstance(items,list):
                        for item in items[:60]:
                            if not isinstance(item,dict):continue
                            ident=item.get("id");title=item.get("title");desc=item.get("shortDescription")
                            if (not isinstance(ident,str) or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}={0,2}",ident)
                                or not isinstance(title,str) or not 0<len(title)<=250
                                or not isinstance(desc,str) or len(desc)>2000 or item.get("redirectUrl") not in ("",None)):continue
                            tags=item.get("tags")
                            if not isinstance(tags,list):continue
                            labels=[x.get("key") for x in tags if isinstance(x,dict)]
                            rows[ident]=dict(id=ident,title=title,description=desc,tags=labels,startDate=item.get("startDate"))
                    stack.extend((v,depth+1) for k,v in node.items() if k!="newsData")
    return list(rows.values())[:60]


def _sphere_fixture_heading(text,ctx):
    if ctx.get("league")!="EUROLEAGUE" or type(ctx.get("fixture_start_utc")) is not int:return False
    d=datetime.fromtimestamp(ctx["fixture_start_utc"],ZoneInfo("Europe/Istanbul"))
    # Publisher's English fixture preview headline, with native calendar day.
    # No inferred publication timestamp and no round invented from a date.
    key=_word_text(text)
    months=("January","February","March","April","May","June","July","August","September","October","November","December")
    expected=_word_text(months[d.month-1]+" "+str(d.day)+" "+str(d.year))
    if not _contains_words(key,expected) or not _contains_words(key,"euroleague"):return False
    sides=re.split(r"\bvs\b",key,maxsplit=1)
    def exact_team(side,phrase):
        expected=ctx[side]["official_name"]
        key=_official_team_key("EUROLEAGUE",expected)
        # The source uses the short club display name in its fixture heading.
        # Require the exact canonical team mapping, not a city substring.
        if _official_team_key("EUROLEAGUE",phrase)==key and key:return True
        reviewed={"euroleague_anadolu_efes_istanbul":("anadolu efes","anadolu efes istanbul"),
                  "euroleague_valencia_basket":("valencia","valencia basket","valencia basketball")}
        return _word_text(phrase) in {_word_text(expected),*reviewed.get(key,())}
    if len(sides)!=2:return False
    left=re.sub(r"^en\s+","",sides[0]).strip()
    right=re.split(r"\b(?:prediction|predictions|odds|euroleague)\b",sides[1],maxsplit=1)[0].strip()
    return exact_team("home",left) and exact_team("away",right)


def _article_links_for_fixture(body,spec,ctx):
    """Same-origin, matchup-oriented article discovery. URLs are leads only."""
    if spec["name"]=="BASKETBALL_SPHERE":
        teams={_official_team_key(ctx.get("league"),ctx.get(side,{}).get("official_name")) for side in ("home","away")}
        teams.discard(None)
        rows,_=_page_candidates(body,spec["url"],participation=True)
        leads={}
        for row in rows:
            if _official_team_key(ctx.get("league"),row.get("team_text")) not in teams:continue
            for url in row.get("source_report_urls",[]):
                leads[url]=dict(title=row["player_text"]+" | "+row.get("source_injury_text",""),url=url)
        return [leads[url] for url in sorted(leads)[:12]]
    if spec["name"]=="BASKETBALL_SPHERE_MATCH_REPORTS":
        soup=BeautifulSoup(body[:MAX_INDEX_BYTES],"html.parser")
        leads={}
        for a in soup.find_all("a",href=True):
            try:
                url=urljoin(spec["url"],a["href"]);p=urlsplit(url)
                if not _safe_url(url) or p.hostname!="basketballsphere.com" or not re.fullmatch(r"/en/[a-z0-9-]{12,200}/?",p.path):continue
            except (TypeError,ValueError):continue
            label=a.get_text(" ",strip=True)
            if not (_sphere_fixture_heading(label,ctx) or _sphere_fixture_heading(p.path,ctx)):continue
            leads[url]=dict(title=label[:120],url=url)
        return [leads[url] for url in sorted(leads)[:4]]
    if spec["kind"]!="OFFICIAL_CLUB_INDEX" and spec["name"] not in ("EUROHOOPS","EUROHOOPS_REPORTS","BASKETNEWS","OFFICIAL_LEAGUE"):return []
    soup=BeautifulSoup(body[:MAX_INDEX_BYTES],"html.parser")
    root=urlsplit(spec["url"])
    side=next((s for s in ("home","away")
               if _official_team_key(ctx.get("league"),ctx.get(s,{}).get("official_name"))==spec["name"]),None)
    names=_opponent_names(ctx,side) if side else ()
    found={}
    if spec["name"]=="euroleague_anadolu_efes_istanbul" and side:
        for item in _efes_embedded_news(soup):
            if not any(name_key(label) in ("euroleague","atakim") for label in item["tags"]):continue
            key=_word_text(item["title"]+" "+item["description"])
            if not any(_contains_words(key,n) for n in names) and not any(term in key for term in ("sakatlik","sakat","medical report","injury","kadro")):continue
            url=urljoin(spec["url"],"/tr/news/"+quote(item["id"],safe=""))
            if urlsplit(url).hostname!=root.hostname or not _safe_url(url):continue
            score=8 if any(_contains_words(key,n) for n in names) else 1
            found[url]=(score,item["title"][:120],url)
    for anchor in soup.find_all("a",href=True):
        raw=anchor["href"]
        if not isinstance(raw,str) or not 0<len(raw)<=512:continue
        try:
            url=urljoin(spec["url"],raw)
            parsed=urlsplit(url)
            if not _safe_url(url) or parsed.hostname!=root.hostname or url.rstrip("/")==spec["url"].rstrip("/"):continue
        except ValueError:continue
        label=" ".join(anchor.get_text(" ",strip=True).split())
        parent=anchor.find_parent(["article","li"]) or anchor.parent
        nearby=" ".join(parent.get_text(" ",strip=True).split()) if parent else ""
        if len(nearby)>500:nearby=""
        key=_word_text(label+" "+parsed.path+" "+nearby)
        if side:
            # A preview may not mention injury in its headline.
            if not any(_contains_words(key,n) for n in names) and not any(term in key for term in ("injury","injur","sakatlik","sakat","lesion","parte medico","medical report","roster update","kadro")):continue
            if spec["name"]=="euroleague_anadolu_efes_istanbul" and not re.fullmatch(r"/(?:(?:tr|en)/)?(?:news|haberler|haber)/[^/]{5,200}/?",parsed.path):continue
            if spec["name"]=="euroleague_valencia_basket":
                route=re.sub(r"^/(?:es|en|va|ca)/","/",parsed.path).rstrip("/")
                if route.startswith(("/news-team-","/newslist","/noticias-equipo-")):continue
                if not re.fullmatch(r"/(?:(?:es|en|va|ca)/)?(?:(?:news|noticias)/)?[a-zA-Z0-9-]{12,180}/?",parsed.path):continue
        elif not (spec["name"]=="BASKETNEWS" and parsed.path=="/news-212393-euroleague-injury-report-updated.html"):
            if (not any(x in key for x in ("injury report","injury update","sakatlik raporu"))
                or type(ctx.get("native_round")) is not int
                or not re.search(rf"\bround\s+{ctx['native_round']}\b",key)):
                continue
        if not _article_matches_index_competition(spec["url"],url):continue
        score=sum(term in key for term in ("injur","sakat","lesion","baja","preview","previa","mac oncesi","round","jornada","kadro"))
        if side and any(_contains_words(key,n) for n in names):score+=8
        found[url]=(score,label[:120],url)
    return [dict(title=title,url=url) for _,title,url in sorted(found.values(),key=lambda x:(-x[0],x[2]))[:12]]


def _capture_fixture_article(spec,link,requester,now):
    """Use the same robots/HTTP gate as the index. No redirect or bypass."""
    # Bound the nested receipt to 256 KiB to preserve the 2 MiB archive envelope.
    def bounded(url,**kw):
        kw["limit"]=min(kw.get("limit",MAX_BYTES),MAX_BYTES)
        return requester(url,**kw)
    article=probe(dict(spec,url=link["url"]),requester=bounded,now=now,
                  capture_participation=True,allow_wider=False)
    # Retain exact raw bytes, digest and access state; discard nested hints.
    return {k:article.get(k) for k in ("source","kind","url","status","http_status","retry_after",
              "observed_at_utc","document_sha256","participation_body_b64","incomplete_html","robots_evidence")}


def probe(spec,*,requester=request,now=None,read_article=False,capture_participation=False,
          participation_context=None,allow_wider=True,seen_articles=(),remaining_requests=None):
    """Robots must be readable and allow the index URL BEFORE fetching."""
    timestamp=int(time.time()) if now is None else int(now)
    name=spec.get("name");url=spec.get("url")
    result=dict(source=name,url=url,kind=spec.get("kind"),status="NOT_ATTEMPTED",
                observed_at_utc=timestamp,document_sha256=None,title=None,
                player_status_verified=False,fixture_verified=False,
                source_publication_clock_verified=False,model_input=False)
    if not isinstance(url,str) or not _safe_url(url):
        return dict(result,status="SOURCE_URL_REFUSED")
    parsed=urlsplit(url)
    robots_url="https://"+parsed.hostname+"/robots.txt"
    policy=requester(robots_url,mime="text/plain",limit=MAX_ROBOTS)
    # RFC 9309: robots 404/410 means policy unavailable by absence, not
    # a blanket prohibition. 401/403/429/5xx remain fail-closed.
    robots_absent=(policy.get("http_status") in (404,410))
    result["observed_at_utc"]=policy.get("observed_at_utc",timestamp)
    if not robots_absent:
        if policy.get("status")!="RECEIVED" or not isinstance(policy.get("body"),bytes):
            return dict(result,status="SOURCE_ROBOTS_UNAVAILABLE",
                        robots_status=policy.get("status"),http_status=policy.get("http_status"),retry_after=policy.get("retry_after"))
        try:
            robot=RobotFileParser()
            robots_text=policy["body"].decode("utf-8","replace")
            # Never treat an HTML challenge or malformed nonempty policy as allow.
            if robots_text.strip() and not re.search(r'(?im)^\s*(user-agent|sitemap)\s*:',robots_text):
                return dict(result,status="SOURCE_ROBOTS_INVALID")
            robot.parse(robots_text.splitlines())
            if not robot.can_fetch(UA,url):
                return dict(result,status="SOURCE_ROBOTS_DISALLOW")
        except (ValueError,TypeError,UnicodeError):
            return dict(result,status="SOURCE_ROBOTS_INVALID")
    response=requester(url,mime="text/html",limit=MAX_BYTES)
    # Only an actual truncated HTML receipt allows one larger bounded read.
    # Never retry an access denial, 429, robots refusal or network timeout.
    limit=MAX_BYTES
    prefix=response.get("body")
    if (allow_wider and (remaining_requests is None or remaining_requests()>=1)
            and response.get("status")=="RECEIVED_PARTIAL" and
            type(prefix) is bytes and len(prefix)==MAX_BYTES):
        wider=requester(url,mime="text/html",limit=MAX_INDEX_BYTES)
        if (wider.get("status") in ("RECEIVED","RECEIVED_PARTIAL")
                and type(wider.get("body")) is bytes and len(wider["body"])<=MAX_INDEX_BYTES
                and (len(wider["body"])>len(prefix) or
                     (wider["status"]=="RECEIVED" and len(wider["body"])==len(prefix)))):
            response=wider;limit=MAX_INDEX_BYTES
    result["observed_at_utc"]=response.get("observed_at_utc",timestamp)
    if response.get("status") not in ("RECEIVED","RECEIVED_PARTIAL"):
        return dict(result,status=response.get("status","SOURCE_UNREACHABLE"),
                    http_status=response.get("http_status"),retry_after=response.get("retry_after"))
    partial=response.get("status")=="RECEIVED_PARTIAL"
    body=response.get("body")
    if type(body) is not bytes or len(body)>limit:
        return dict(result,status="SOURCE_BODY_INVALID")
    if any(x in (_title(body)+" "+body[:8192].decode("utf-8","replace")).casefold() for x in ("just a moment...","checking your browser","verify you are human","attention required! | cloudflare")):
        return dict(result,status="SOURCE_ANTI_BOT_CHALLENGE",http_status=response.get("http_status"))
    candidates,links=_page_candidates(body,url,participation=capture_participation)
    articles=[]
    if read_article and links:
        # An index link is NOT an article. Fetch one bounded article separately
        # under that article's own robots policy; never follow a redirect.
        from hybrid_engine.europe_injury_article_source import observe_article
        articles=[observe_article(spec,links[0],requester=requester,now=timestamp)]
    captured={}
    if capture_participation and not partial:
        captured["participation_body_b64"]=base64.b64encode(body).decode("ascii")
        policy_body=policy.get("body",b"")
        if isinstance(policy_body,bytes) and len(policy_body)<=MAX_ROBOTS:
            captured["robots_evidence"]=dict(url=robots_url,http_status=policy.get("http_status"),
                observed_at_utc=policy.get("observed_at_utc",timestamp),body_b64=base64.b64encode(policy_body).decode("ascii"),
                document_sha256=hashlib.sha256(policy_body).hexdigest())
        captured["http_status"]=response.get("http_status")
        if participation_context is not None:
            leads=_article_links_for_fixture(body,spec,participation_context)
            captured["fixture_article_links"]=leads
            captured["article_fixture_id"]=participation_context.get("fixture_id")
            pending=[lead for lead in leads if lead["url"] not in seen_articles]
            # Refresh a previously seen article when every discovered link has
            # had a turn. One bounded article read per source attempt.
            selected=(pending or leads)[:1]
            # A deferred link is not an observed article. Keep the index
            # and discovery proof intact without manufacturing a child clock.
            if selected and remaining_requests is not None and remaining_requests()<2:
                captured["participation_articles"]=[]
                captured["article_fetch_status"]="ARTICLE_DEFERRED_CYCLE_BUDGET"
            else:
                captured["participation_articles"]=[_capture_fixture_article(spec,lead,requester,timestamp) for lead in selected]
                captured["article_fetch_status"]="ARTICLE_ATTEMPTED" if selected else "NO_TARGET_ARTICLE_LINK"
    return dict(result,**captured,status=("SOURCE_INDEX_PARTIAL_CANDIDATES_ONLY" if partial
                                else "SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY"),
                incomplete_html=partial,captured_bytes=len(body),index_byte_limit=limit,
                title=_title(body),document_sha256=hashlib.sha256(body).hexdigest(),
                published_at_utc=None,source_publication_clock_verified=False,
                unverified_player_candidates=candidates,
                unverified_injury_article_links=links,
                inspected_articles=articles,
                candidate_count=len(candidates)+sum(
                    len(a.get("unverified_player_candidates",[])) for a in articles))


class PublicEuroInjuryNewsHub:
    """One bounded look-up shared across callbacks; no persistent source text."""
    def __init__(self,*,clock=time.time,requester=request,enabled=False):
        self.clock=clock
        self.requester=requester
        self.enabled=enabled is True
        self._lock=threading.Lock()
        self._cache={}
        self._source_cache={}
        self._valid_until=0
        self._last=[]
    def public_status(self):
        # No network, and no provider secrets.
        with self._lock:
            return dict(enabled=self.enabled,source_names=[x[0] for x in SITE_URLS],
                        last_statuses=[dict(source=x.get("source"),status=x.get("status"),
                                            http_status=x.get("http_status"))
                                       for x in self._last],cached_until_utc=self._valid_until,
                        model_input=False,fixture_player_status_verified=False)
    def review(self,ctx):
        if not self.enabled:
            return dict(status="PUBLIC_NEWS_HUB_DISABLED",sources=[],
                        player_status_verified=False,model_input=False)
        if not isinstance(ctx,dict) or ctx.get("league") not in ("EUROLEAGUE","EUROCUP"):
            return dict(status="UNSUPPORTED_LEAGUE",sources=[],
                        player_status_verified=False,model_input=False)
        when=int(self.clock())
        if type(ctx.get("fixture_start_utc")) is not int or when>=ctx["fixture_start_utc"]:
            return dict(status="POST_TIPOFF_NO_NEW_NEWS",sources=[],
                        player_status_verified=False,model_input=False)
        with self._lock:
            key=(ctx.get("fixture_id"),tuple(ctx.get(x,{}).get("official_name") for x in ("home","away")))
            if key in self._cache and when<self._valid_until:
                return dict(self._cache[key])
            specs=sources_for(ctx)
            # Share observations between matches without changing their clocks.
            # Each source has its own TTL; failed sources also cool down.
            self._source_cache={k:v for k,v in self._source_cache.items() if when<v[0]}
            missing=[x for x in specs if x["url"] not in self._source_cache]
            if missing:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    futures=[pool.submit(probe,x,requester=self.requester,now=when,read_article=True) for x in missing]
                    for future,spec in zip(futures,missing):
                        try:row=future.result(timeout=TIME_BUDGET)
                        except Exception:
                            row=dict(source=spec["name"],url=spec["url"],kind=spec["kind"],
                                     status="SOURCE_TIMEOUT_OR_INVALID",observed_at_utc=when,
                                     player_status_verified=False,model_input=False)
                        self._source_cache[spec["url"]]=(when+COOLDOWN,row)
            rows=[self._source_cache[x["url"]][1] for x in specs]
            report=dict(status="PUBLIC_NEWS_SOURCES_REVIEWED_CANDIDATES_ONLY",
                        league=ctx["league"],
                        selected_team_keys=[x["name"] for x in specs
                                            if x["kind"]=="OFFICIAL_CLUB_INDEX"],
                        sources=rows,observed_at_utc=when,
                        player_status_verified=False,verified_player_records=[],
                        lineup_verified=False,rotation_minutes_verified=False,
                        model_input=False,original_forecast_modified=False)
            self._last=rows
            self._cache={key:report}
            self._valid_until=min([when+COOLDOWN,ctx["fixture_start_utc"]]+
                                  [self._source_cache[x["url"]][0] for x in specs])
            return dict(report)



def review_current_team_news(league,home_name,away_name,*,requester=request,now=None):
    """On-demand official/editorial current news, NO manufactured fixture.

    Intended for production /injurynews where no verified tipoff/fixture
    context is supplied. The returned result is deliberately source context
    only, never a player packet or numerical model input.
    """
    if league not in ("EUROLEAGUE","EUROCUP"):
        raise ValueError("EUROPE_NEWS_LEAGUE_REQUIRED")
    for name in (home_name,away_name):
        if not isinstance(name,str) or not 2<=len(name)<=100 or name!=name.strip():
            raise ValueError("EUROPE_NEWS_TEAM_IDENTITY_REQUIRED")
    when=int(time.time() if now is None else now)
    ctx=dict(league=league,home=dict(official_name=home_name),
             away=dict(official_name=away_name))
    specs=sources_for(ctx)
    matches=[x["name"] for x in specs if x["kind"]=="OFFICIAL_CLUB_INDEX"]
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures=[pool.submit(probe,x,requester=requester,now=when,read_article=True)
                 for x in specs]
        rows=[]
        for future,spec in zip(futures,specs):
            try:
                rows.append(future.result(timeout=TIME_BUDGET))
            except Exception:
                rows.append(dict(source=spec["name"],url=spec["url"],
                                 status="SOURCE_TIMEOUT_OR_INVALID",
                                 player_status_verified=False,model_input=False))
    return dict(status="CURRENT_TEAM_NEWS_NOT_FIXTURE_VERIFIED",
                source_checked_at_utc=when,league=league,
                official_club_matches=matches,selected_team_keys=matches,
                sources=rows,
                fixture_id=None,player_status_verified=False,
                verified_player_records=[],model_input=False,
                production_score_modified=False,
                historical_forecasts_modified=False)


def render(report):
    lines=["KAMUYA AÇIK KADRO / SAKATLIK HABER KAYNAKLARI (GÖZLEM)"]
    scoped="selected_team_keys" in report
    relevant=set(report.get("selected_team_keys") or ())
    league=report.get("league")
    for r in report.get("sources",[]):
        line=(r["source"]+" / "+r["status"]+
              (" HTTP "+str(r["http_status"]) if r.get("http_status") else ""))
        lines.append(line)
        if r.get("title"):
            lines.append("Sayfa başlığı: "+r["title"])
        if r.get("incomplete_html"):
            limit=r.get("index_byte_limit",MAX_BYTES)
            captured=r.get("captured_bytes")
            amount=(str(captured)+" bayt" if type(captured) is int and 0<=captured<=limit
                    else "miktarı doğrulanmadı")
            lines.append("UYARI: Kısmi HTML; okunan içerik: "+amount+
                         " (okuma üst sınırı "+str(limit//1024)+
                         " KB). Eksik bilgiler sağlıklı/uygun kadro kanıtı DEĞİLDİR.")
        # Only short, explicitly UNVERIFIED secondary player hints. Never
        # attribute these to the requested fixture or infer healthy status.
        candidates=r.get("unverified_player_candidates",[])
        visible=([c for c in candidates
                  if _official_team_key(league,c.get("team_text")) in relevant]
                 if scoped else candidates)
        omitted=len(candidates)-len(visible)
        for candidate in visible[:2]:
            lines.append(("İLGİLİ KULÜP HABER ADAYI" if scoped else
                          "GENEL LİG ADAYI")+" / MAÇ DOĞRULANMADI: "+
                         candidate["player_text"]+" · "+candidate["team_text"]+
                         " · "+candidate["source_reported_status"])
        if omitted:
            lines.append(str(omitted)+
                         " farklı kulübe ait aday bu maç panelinden çıkarıldı.")
        for link in r.get("unverified_injury_article_links",[])[:2]:
            lines.append("Haber bağlantı adayı: "+link["url"])
        for article in r.get("inspected_articles",[]):
            lines.append("Makale erişimi: "+article["status"]+
                         ((" · "+str(article["http_status"])) if article.get("http_status") else ""))
            if article.get("source_published_at_utc") is not None:
                lines.append("Kaynak yayın UTC: "+str(article["source_published_at_utc"]))
            else:
                lines.append("Makale yayın saati doğrulanmadı.")
            # Only club-owned story text has a club association. Editorial
            # article text without team binding cannot become a matchup hint.
            if scoped and r.get("kind")!="OFFICIAL_CLUB_INDEX":
                if article.get("unverified_player_candidates"):
                    lines.append("Editoryal makale oyuncuları maça/kulübe bağlanamadı; gösterilmedi.")
                continue
            for candidate in article.get("unverified_player_candidates",[])[:4]:
                lines.append("HABER METNİNDE OYNAMAYACAK ADAYI / MAÇ DOĞRULANMADI: "+
                             candidate["player_name_text"]+" · "+candidate["source_reported_status"])
    lines.extend(["EuroLeague resmî kaynağı ve resmî sezon kimlik adaptörü ayrıca çalışır.",
                  "X/kulüp sosyal medya API'si: YETKİLİ ERİŞİM YOK, OTOMATİK SORGULANMIYOR.",
                  "Kaynak sayfası bulunması oyuncunun maçta OUT/AVAILABLE olduğunu kanıtlamaz.",
                  "Yayın anı ve maça özel oyuncu eşleştirmesi doğrulanmadan skor değişmez."])
    return "\n".join(lines)


# A separate admission policy in the existing public-source adapter.
# Observed reports are never a medical or match-appearance attestation.
PARTICIPATION_PRIORITY={"OFFICIAL_LEAGUE":0,"OFFICIAL_CLUB_INDEX":0,"BASKETNEWS":1,
                        "BASKETBALL_SPHERE":2,"BASKETBALL_SPHERE_MATCH_REPORTS":2,
                        "EUROHOOPS":3,"EUROHOOPS_REPORTS":3,"BASKETLOGY":4}
PARTICIPATION_MAX_AGE=1800
PARTICIPATION_STATUSES={"OUT_SITE_REPORTED":"OUT","OUT_TEXT_CANDIDATE":"OUT",
    "DOUBTFUL_SITE_REPORTED":"QUESTIONABLE","DAY_TO_DAY_SITE_REPORTED":"QUESTIONABLE",
    "QUESTIONABLE_SITE_REPORTED":"QUESTIONABLE","CLEARED_SITE_REPORTED":"CLEARED"}


def participation_sources(ctx):
    rows=[x for x in sources_for(ctx) if x["name"] in ("BASKETBALL_SPHERE","EUROHOOPS","BASKETLOGY") or x["kind"]=="OFFICIAL_CLUB_INDEX"]
    if ctx.get("league")=="EUROLEAGUE":
        rows.extend([dict(name="OFFICIAL_LEAGUE",url="https://www.euroleaguebasketball.net/en/euroleague/injury-report/",kind="OFFICIAL_LEAGUE"),
                     dict(name="BASKETNEWS",url="https://basketnews.com/leagues/25-euroleague/injured.html",kind="SECONDARY_EDITORIAL"),
                     dict(name="EUROHOOPS_REPORTS",url="https://www.eurohoops.net/basket/injury-report/",kind="SECONDARY_EDITORIAL"),
                     dict(name="BASKETBALL_SPHERE_MATCH_REPORTS",url="https://basketballsphere.com/en/picks/euroleague/",kind="SECONDARY_EDITORIAL")])
    return rows


def participation_priority(spec):
    return PARTICIPATION_PRIORITY.get(spec.get("name"),PARTICIPATION_PRIORITY.get(spec.get("kind"),99))


def _basketlogy_card_candidates(body,ctx,names):
    """Exact roster-name/team binding for the observed Turkish card layout.
    Mirror reports are advisory and never independent official confirmation."""
    from hybrid_engine.europe_injury_advisory import name_key as player_key
    soup=BeautifulSoup(body[:MAX_INDEX_BYTES],"html.parser")
    pieces=list(soup.stripped_strings)[:12000]
    statuses={"oynamayacak":"OUT_SITE_REPORTED","supheli":"QUESTIONABLE_SITE_REPORTED",
              "oynamasi supheli":"QUESTIONABLE_SITE_REPORTED","oynayabilir":"QUESTIONABLE_SITE_REPORTED"}
    found={}
    for i,part in enumerate(pieces):
        key=_word_text(part)
        if key=="euroleague" and i+1<len(pieces):
            state=statuses.get(_word_text(pieces[i+1]));start=i+2
        elif key.startswith("euroleague "):
            state=statuses.get(key[len("euroleague "):]);start=i+1
        else:continue
        if state is None:continue
        block=[]
        for x in pieces[start:start+10]:
            k=_word_text(x)
            if k.startswith(("sakatlik","tahmini","euroleague","nba")):break
            block.append(x)
        text=" ".join(block)
        for (side,pid),name in names.items():
            official=ctx[side]["official_name"]
            teamkey=_official_team_key(ctx["league"],official)
            aliases=[official]
            if teamkey=="euroleague_anadolu_efes_istanbul":aliases.append("Anadolu Efes")
            if teamkey=="euroleague_valencia_basket":aliases.append("Valencia")
            if name and any(_contains_words(text,name+" "+alias) for alias in aliases):
                found[(side,pid,state)]=dict(player_text=name,team_text=official,
                    source_reported_status=state,source_round=None)
    return list(found.values())


def parse_participation_metadata(body,*,observed_at_utc,source_url):
    """Only article-specific published/modified clocks; never infer timezone."""
    from hybrid_engine.official_club_sources import _utc_timestamp
    soup=BeautifulSoup(body[:MAX_INDEX_BYTES],"html.parser")
    dates={"published":set(),"modified":set(),"collection_published":set(),"collection_modified":set()}
    invalid=set()
    collection_source=(source_url.rstrip("/")=="https://basketballsphere.com/en/injuries/euroleague")
    # A listing/category is not a particular injury article, even if the
    # publisher labels it NewsArticle (observed on the archived Eurohoops page).
    category_source=source_url.rstrip("/") in (
        "https://www.eurohoops.net/en/euroleague","https://www.eurohoops.net/basket/injury-report",
        "https://basketballsphere.com/en/picks/euroleague")
    publication_date=None
    if urlsplit(source_url).hostname=="www.valenciabasket.com":
        details=soup.select("section.news-detail")
        if len(details)==1:
            dates_visible=details[0].select(".news-detail__header__date")
            if len(dates_visible)==1:
                date_text=dates_visible[0].get_text(" ",strip=True)
                # Actual archive uses a day/month/year label, with no clock.
                # Parse the day only, never construct a midnight timestamp.
                m=re.fullmatch(r"([0-9]{1,2}) ([A-Za-z]{3}) ([0-9]{4})",date_text)
                months=("Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec")
                if m and m[2] in months:
                    try:publication_date=datetime(int(m[3]),months.index(m[2])+1,int(m[1])).date().isoformat()
                    except ValueError:pass
    def add(kind,value):
        if not isinstance(value,str) or not value.strip():return
        at=_utc_timestamp(value)
        if at is None:invalid.add(kind)
        else:dates[kind].add(at)
    published_keys={"article:published_time","datepublished","article:published","pubdate","publishdate","dc.date.issued"}
    modified_keys={"article:modified_time","datemodified","last-modified","dc.date.modified"}
    tags=list(soup.head.find_all("meta")) if soup.head else []
    # Time elements on a list/index may belong to unrelated articles.
    articles=soup.find_all("article")
    if len(articles)==1:tags.extend(articles[0].find_all("time"))
    if urlsplit(source_url).hostname=="www.valenciabasket.com":
        details=soup.select("section.news-detail")
        if len(details)==1:
            # Explicitly labelled machine-readable publication only. The
            # visible date alone and hreflang alternate clocks are not pins.
            tags.extend(details[0].select("[itemprop=datePublished],[itemprop=dateModified]"))
    for tag in tags:
        key=str(tag.get("property") or tag.get("name") or tag.get("itemprop") or "").casefold()
        if key in published_keys:add("published",tag.get("content") or tag.get("datetime"))
        if key in modified_keys:add("modified",tag.get("content") or tag.get("datetime"))
    def nodes(value,depth=0):
        if depth>5:return
        if isinstance(value,list):
            for item in value[:30]:yield from nodes(item,depth+1)
        elif isinstance(value,dict):
            yield value
            if "@graph" in value:yield from nodes(value["@graph"],depth+1)
            if "mainEntity" in value:yield from nodes(value["mainEntity"],depth+1)
    for tag in soup.find_all("script",type="application/ld+json")[:12]:
        raw=tag.string or tag.get_text()
        if not raw or len(raw)>128*1024:continue
        try:obj=json.loads(raw)
        except (ValueError,TypeError,RecursionError):continue
        for node in nodes(obj):
            types=node.get("@type",[])
            if isinstance(types,str):types=[types]
            if not isinstance(types,list):continue
            is_collection=collection_source and "CollectionPage" in types
            is_article=any(t in ("Article","NewsArticle","BlogPosting","ReportageNewsArticle","SportsArticle") for t in types)
            if not (is_collection or is_article):continue
            url=node.get("url") or node.get("mainEntityOfPage")
            if isinstance(url,dict):url=url.get("@id") or url.get("url")
            if not isinstance(url,str) or urljoin(source_url,url).rstrip("/")!=source_url.rstrip("/"):continue
            if is_collection:
                add("collection_published",node.get("datePublished"));add("collection_modified",node.get("dateModified"))
            elif not (collection_source or category_source):
                add("published",node.get("datePublished"));add("modified",node.get("dateModified"))
    if collection_source or category_source:
        dates["published"].clear();dates["modified"].clear()
    cp=dates["collection_published"];cm=dates["collection_modified"]
    collection_published=next(iter(cp)) if len(cp)==1 else None
    collection_modified=next(iter(cm)) if len(cm)==1 else None
    collection_valid=(type(collection_published) is int and type(collection_modified) is int
        and not ({"collection_published","collection_modified"} & invalid)
        and 0<collection_published<=collection_modified<=observed_at_utc
        and observed_at_utc-collection_modified<=48*3600)
    p=dates["published"];m=dates["modified"]
    published=next(iter(p)) if len(p)==1 else None
    modified=next(iter(m)) if len(m)==1 else None
    status=("ARTICLE_PUBLICATION_CONFLICT" if len(p)>1 or len(m)>1 else
        "ARTICLE_PUBLICATION_TIME_MISSING" if published is None or "published" in invalid or "modified" in invalid else
        "ARTICLE_PUBLICATION_CLOCK_REFUSED" if published>observed_at_utc or
            (modified is not None and not published<=modified<=observed_at_utc) else
        "ARTICLE_EVIDENCE_EXPIRED" if observed_at_utc-published>48*3600 else
        "PRECISE_PAGE_PUBLICATION_TIME")
    return dict(publication_time_status=status,published_utc=published,modified_utc=modified,
        publication_date=publication_date,
        collection_published_utc=collection_published if collection_valid else None,
        collection_modified_utc=collection_modified if collection_valid else None,
        collection_time_status="COLLECTION_PAGE_CLOCK_VERIFIED_NOT_PLAYER_PUBLICATION" if collection_valid else
            "COLLECTION_PAGE_CLOCK_UNAVAILABLE" if collection_source else "NOT_APPLICABLE")


def _verified_robots(receipt):
    """Replay the actual persisted robots response for the exact requested URL."""
    try:
        r=receipt["robots_evidence"];url=receipt["url"]
        if r["url"]!="https://"+urlsplit(url).hostname+"/robots.txt":return False
        stamp=r["observed_at_utc"]
        if type(stamp) is not int or not 0<stamp<=receipt["observed_at_utc"] or receipt["observed_at_utc"]-stamp>1800:return False
        raw=base64.b64decode(r["body_b64"],validate=True)
        if len(raw)>MAX_ROBOTS or hashlib.sha256(raw).hexdigest()!=r["document_sha256"]:return False
        if r["http_status"] in (404,410):return raw==b""
        if r["http_status"]!=200:return False
        policy=raw.decode("utf-8","strict")
        if policy.strip() and not re.search(r"(?im)^\s*(user-agent|sitemap)\s*:",policy):return False
        robot=RobotFileParser();robot.parse(policy.splitlines())
        return robot.can_fetch(UA,url)
    except (KeyError,TypeError,ValueError,UnicodeError,AttributeError):return False


def _club_article_rows(body,ctx,spec,names,published,stamp,diagnostics=None,*,diagnostic_only=False,aliases=None):
    """Extract explicit statements in an unambiguous fixture section.
    Exact roster names, no fuzzy matches, training return is not clearance.
    """
    counts=diagnostics if diagnostics is not None else {}
    def reject(reason):counts[reason]=counts.get(reason,0)+1
    if spec["kind"]!="OFFICIAL_CLUB_INDEX" or (not diagnostic_only and
        (type(published) is not int or not 0<=stamp-published<=48*3600)):
        reject("ARTICLE_EVIDENCE_EXPIRED");return []
    side=next((s for s in ("home","away") if _official_team_key(ctx["league"],ctx[s]["official_name"])==spec["name"]),None)
    rnd=ctx.get("native_round")
    if side is None or type(rnd) is not int:
        reject("ARTICLE_FIXTURE_SCOPE_MISMATCH");return []
    soup=BeautifulSoup(body,"html.parser")
    for tag in soup(["script","style","nav","footer","header","form","noscript","aside"]):tag.decompose()
    if spec["name"]=="euroleague_valencia_basket":
        # The archived page's first article is an unrelated newsblock.
        # Require one specific detail and one content element plus a matching
        # headline; never read recommendations or the club's news index.
        details=soup.select("section.news-detail")
        if len(details)!=1:
            reject("ARTICLE_MAIN_CONTENT_MISSING");return []
        titles=details[0].select("h1.news-detail__title")
        bodies=details[0].select(".news-detail__content")
        og=soup.find("meta",property="og:title")
        if (len(titles)!=1 or len(bodies)!=1 or og is None
            or not _contains_words(og.get("content",""),titles[0].get_text(" ",strip=True))):
            reject("ARTICLE_MAIN_CONTENT_IDENTITY_REFUSED");return []
        main=bodies[0];selected_heading=titles[0].get_text(" ",strip=True)
    else:
        # Generic pages must have a single article containing the headline;
        # an arbitrary first article (e.g. related news) is insufficient.
        articles=soup.find_all("article")
        mains=soup.find_all("main")
        candidates=[tag for tag in articles if tag.find("h1")] or [tag for tag in mains if tag.find("h1")]
        if not candidates:
            # A genuinely single article with a document title was already
            # supported; do not break unrelated publishers or fixtures.
            candidates=articles if len(articles)==1 else mains if not articles and len(mains)==1 else []
        if len(candidates)!=1:
            reject("ARTICLE_MAIN_CONTENT_MISSING");return []
        main=candidates[0]
        title_tag=main.find("h1") or soup.title
        if title_tag is None:
            reject("ARTICLE_MAIN_CONTENT_IDENTITY_REFUSED");return []
        selected_heading=title_tag.get_text(" ",strip=True)
    text=" ".join(main.get_text(" ",strip=True).split())[:24000]
    heading=selected_heading
    if soup.title:heading+=" "+soup.title.get_text(" ",strip=True)
    opp=_opponent_names(ctx,side)
    # Match scope comes from the title and lead, not past-round references
    # elsewhere in the article. A later player's clause is checked separately.
    lead=" ".join(p.get_text(" ",strip=True) for p in main.find_all("p",limit=2))
    norm=_word_text(heading+" "+lead)
    rounds={int(x) for x in re.findall(r"\b(?:round|jornada|hafta)\s+([1-9][0-9]?)\b",norm)}
    rounds.update(int(x) for x in re.findall(r"\b([1-9][0-9]?)\s+(?:inci\s+)?hafta\b",norm))
    # Explicit round proof remains mandatory. Do not reinterpret a nearby
    # publication date as a fixture date; reject multiple round scopes.
    if rounds!={rnd} or not any(_contains_words(heading+" "+lead,n) for n in opp):
        reject("ARTICLE_FIXTURE_SCOPE_MISMATCH");return []
    heading_match=any(_contains_words(heading,n) for n in opp)
    # A headline spanning another named opponent is not a single-match scope.
    from hybrid_engine.official_all_82_club_batch import load_all_82
    registry=load_all_82()
    own=_official_team_key(ctx["league"],ctx[side]["official_name"])
    other=_official_team_key(ctx["league"],ctx["away" if side=="home" else "home"]["official_name"])
    other_heading=any(c["league"]==ctx["league"] and c["club_key"] not in (own,other)
        and _contains_words(heading,c["official_team_name"]) for c in registry)
    if other_heading:
        reject("ARTICLE_FIXTURE_SCOPE_MISMATCH");return []
    found=[]
    clauses=[]
    for block in main.find_all(["p","li","blockquote","h2","h3"]):
        if block.find_parent("table"):continue
        clauses.extend(re.split(r"(?<=[.!?;])\s+|\n"," ".join(block.get_text(" ",strip=True).split())))
    if not clauses:clauses=re.split(r"(?<=[.!?;])\s+|\n",text)
    for sentence in clauses:
        if not sentence or len(sentence)>700:continue
        explicit=any(_contains_words(sentence,n) for n in opp)
        if not (heading_match or explicit):continue
        key=_word_text(sentence)
        explicit_rounds={int(x) for x in re.findall(r"\b(?:round|jornada|hafta)\s+([1-9][0-9]?)\b",key)}
        if explicit_rounds and explicit_rounds!={rnd}:
            reject("ARTICLE_FIXTURE_SCOPE_MISMATCH");continue
        # Other fixture mentions cannot inherit this headline's scope.
        if re.search(r"\b(?:previous game|last game|next game|last week|gecen mac|onceki mac|sonraki mac|proximo partido|partido anterior)\b",key):continue
        if any(c["league"]==ctx["league"] and c["club_key"] not in (own,other) and
               _contains_words(sentence,c["official_team_name"]) for c in registry):
            reject("ARTICLE_FIXTURE_SCOPE_MISMATCH");continue
        present=[]
        for (s,pid),name in names.items():
            if s!=side or not isinstance(name,str):continue
            # Native season registration uses "SURNAME, GIVEN NAME".
            # Reorder only the explicit comma-separated display convention,
            # never tokenize or fuzzily match a partial name in article prose.
            parts=[p.strip() for p in name.split(",")]
            display=" ".join(reversed(parts)) if len(parts)==2 and all(parts) else name
            spellings=(display,name,*((aliases or {}).get((s,pid),())))
            matches=[n for n in spellings if _contains_words(sentence,n)]
            if matches:present.append((pid,name,max(matches,key=len)))
        if len(present)!=1:
            if len(present)>1:reject("ARTICLE_PLAYER_ID_AMBIGUOUS")
            continue
        pid,name,matched_name=present[0];n=re.escape(_word_text(matched_name))
        # Restrict explicit status to the named player. Do not promote a
        # separate player's injury or "returned to training" to CLEARED.
        if re.search(r"\b(?:not ruled out|not confirmed|no confirmation|no esta descartado|kesin degil|not yet cleared)\b",key):
            reject("ARTICLE_STATUS_AMBIGUOUS");continue
        uncertain=bool(re.search(r"\b(?:if|could|may|might|unless|doubtful|questionable|uncertain|podria|duda|belirsiz|supheli|ihtimal|ihtimali)\b",key))
        out=bool(re.search(rf"\b{n}\s+(?:however\s+)?(?:will remain sidelined|will not play|will miss (?:the |this )?(?:game|match|clash|fixture)|is ruled out|is out for (?:the |this )?(?:game|match|clash|fixture)|no jugara|no podra jugar|sera baja|forma giyemeyecek|oynamayacak)\b",key))
        question=bool(re.search(rf"\b{n}\s+(?:is doubtful|is questionable|is uncertain|is a game time decision|may return|could return|could play|may play|podria volver|podria regresar|es duda|es seria duda|oynamasi supheli|oynayabilir|kadroya donebilir|forma giyebilir)\b",key)
            or re.search(rf"\b(?:could welcome back|may welcome back|could recover|podria recuperar|podria contar con|kadroya donebilecek)\s+{n}\b",key))
        cleared=bool(re.search(rf"\b{n}\s+(?:is cleared to play|is available for this game|will be available for (?:this|the) (?:game|match|fixture)|esta disponible para este partido|forma giyebilecek|bu macta oynayabilecek)\b",key))
        if out and not uncertain and not (question or cleared):state="OUT_TEXT_CANDIDATE"
        elif question and not (out or cleared):state="QUESTIONABLE_SITE_REPORTED"
        elif cleared and not uncertain and not out:state="CLEARED_SITE_REPORTED"
        else:
            reject("ARTICLE_STATUS_AMBIGUOUS");continue
        # A generic status without this fixture's explicit opponent is only
        # admitted if the headline pins the fixture and the statement is a
        # forward/current match-availability statement.
        reason="INJURY_REPORTED" if re.search(r"\b(?:injury|injured|sakatlik|sakatligi|lesion|lesionado)\b",key) else None
        found.append(dict(player_text=name,team_text=ctx[side]["official_name"],source_reported_status=state,
            source_round=rnd,evidence_text=sentence,absence_reason=reason))
    if not found:reject("ARTICLE_NO_PLAYER_STATEMENT")
    return found

def _editorial_article_candidates(body,ctx,names):
    """Eurohoops fixture/team headings and explicit roster status clauses.
    Editorial reports, including claims quoted from clubs, remain advisory.
    Historical DNP and general injury descriptions are not match decisions.
    """
    rows=_page_candidates(body,"https://www.eurohoops.net/en/euroleague/",participation=True)[0]
    rnd=ctx.get("native_round")
    if type(rnd) is not int:return []
    soup=BeautifulSoup(body,"html.parser")
    for tag in soup(["script","style","nav","footer","header","form","noscript","aside"]):tag.decompose()
    main=soup.find("article") or soup.find("main")
    if main is None:return rows
    title=" ".join([soup.title.get_text(" ",strip=True) if soup.title else ""]+
        [t.get_text(" ",strip=True) for t in main.find_all("h1",limit=1)])
    if not re.search(rf"\bround\s+{rnd}\b",_word_text(title)):return rows
    keys={side:_official_team_key(ctx["league"],ctx[side]["official_name"]) for side in ("home","away")}
    if not all(keys.values()) or keys["home"]==keys["away"]:return rows
    fixture=False;side=None
    def add_group(phrase,state,original):
        roster={_word_text(name):name for (s,pid),name in names.items() if s==side and isinstance(name,str)}
        # Every member of a grouped assertion must map uniquely; never assign
        # a status to a nearby player merely because their name occurs.
        pieces=[x.strip() for x in re.split(r"\s+and\s+|,",phrase.strip()) if x.strip()]
        if not pieces or any(_word_text(x) not in roster for x in pieces):return
        for x in pieces:
            name=roster[_word_text(x)]
            rows.append(dict(player_text=name,team_text=ctx[side]["official_name"],source_round=rnd,
                source_reported_status=state,evidence_text=original[:700],
                absence_reason=None))
    for tag in main.find_all(["h2","h3","h4","p","li"]):
        text=" ".join(tag.get_text(" ",strip=True).split())
        if tag.name in ("h2","h3"):
            fixture=False;side=None
            # Match order must be the native home/away order. Start time in
            # heading may be printed in local timezone; it is not a clock pin.
            parts=re.split(r"\s+vs\.?\s+",re.sub(r"\s*\([^()]*\)\s*$","",text),maxsplit=1,flags=re.I)
            if len(parts)==2:
                fixture=(_official_team_key(ctx["league"],parts[0])==keys["home"] and
                         _official_team_key(ctx["league"],parts[1])==keys["away"])
            continue
        if tag.name=="h4":
            club=_official_team_key(ctx["league"],text)
            side=next((s for s in keys if keys[s]==club),None) if fixture else None
            continue
        if not fixture or side is None or not 0<len(text)<=700:continue
        # Split only explicit contrast clauses; preserve commas in named lists.
        for clause in re.split(r"\s+while\s+|;\s*",text,flags=re.I):
            if re.search(r"\b(?:not yet|not ruled out|not confirmed|unless|previous game|last game)\b",clause,re.I):continue
            # Current fixture section supplies team and opponent identity;
            # require a current/present status, never past-tense missed/DNP.
            status_re=r"(?P<names>.+?)\s+(?:is|are)\s+(?P<status>ruled out|questionable|doubtful|a game-time decision|game-time decisions|listed as available|available)\b(?P<tail>.*)"
            m=re.fullmatch(status_re,clause.strip(),re.I)
            if not m:continue
            tail=_word_text(m["tail"]);other="away" if side=="home" else "home"
            stated_rounds={int(n) for n in re.findall(r"\bround\s+([1-9][0-9]?)\b",tail)}
            if stated_rounds and stated_rounds!={rnd}:continue
            current=(stated_rounds=={rnd} or any(_contains_words(tail,n) for n in _opponent_names(ctx,side))
                or bool(re.search(r"\b(?:this|the)\s+(?:game|match|fixture)\b",tail)))
            if not current:continue
            status=m["status"].casefold()
            mapped=("OUT_TEXT_CANDIDATE" if status=="ruled out" else
                "CLEARED_SITE_REPORTED" if status in ("available","listed as available") else "QUESTIONABLE_SITE_REPORTED")
            add_group(m["names"],mapped,clause)
    return rows

def _sphere_match_article_rows(body,ctx,names,aliases):
    """Only explicit player labels in the verified match preview injury list.
    Do not read form, odds, predictions, generic footer or other games.
    """
    soup=BeautifulSoup(body,"html.parser")
    for tag in soup(["script","style","nav","footer","header","form","noscript","aside"]):tag.decompose()
    headings=[t for t in soup.find_all("h1") if _sphere_fixture_heading(t.get_text(" ",strip=True),ctx)]
    if len(headings)!=1:return []
    sections=[t for t in soup.find_all("h2") if _word_text(t.get_text(" ",strip=True))=="injuries and lineups"]
    if len(sections)!=1:return []
    # Restrict traversal to the section before the next h2 and exact team h3.
    result=[];side=None
    allowed={"out":"OUT_SITE_REPORTED","questionable":"QUESTIONABLE_SITE_REPORTED","doubtful":"DOUBTFUL_SITE_REPORTED","game time decision":"QUESTIONABLE_SITE_REPORTED","cleared":"CLEARED_SITE_REPORTED"}
    for tag in sections[0].find_all_next(["h2","h3","li"],limit=120):
        if tag.name=="h2":break
        if tag.name=="h3":
            club=_official_team_key(ctx["league"],tag.get_text(" ",strip=True))
            side=next((s for s in ("home","away") if club and club==_official_team_key(ctx["league"],ctx[s]["official_name"])),None)
            continue
        if side is None or tag.find(["li","ul","ol"]):continue
        raw=" ".join(tag.get_text(" ",strip=True).split())
        key=_word_text(raw)
        matches=[]
        for (s,pid),name in names.items():
            if s!=side or not isinstance(name,str):continue
            parts=[p.strip() for p in name.split(",")]
            display=" ".join(reversed(parts)) if len(parts)==2 and all(parts) else name
            for spelling in (display,name,*aliases.get((s,pid),())):
                for label,state in allowed.items():
                    if key==_word_text(spelling)+" "+label:matches.append((pid,name,state))
        matches=list(set(matches))
        if len(matches)!=1:continue
        pid,name,state=matches[0]
        result.append(dict(player_text=name,team_text=ctx[side]["official_name"],source_round=None,
            fixture_date_matched=True,source_reported_status=state,evidence_text=raw[:700],absence_reason=None))
    return result


def bind_participation(ctx,registration,observations,cutoff):
    """Bind actual captured HTML to exact registered IDs; never infer healthy.
    The target fixture is the consumer context, not proof of publisher scope.
    Only conditional sensitivity may consume these records.
    """
    import base64
    from core.team_identity import digest
    from hybrid_engine.europe_injury_advisory import name_key as player_key
    league=ctx["league"];specs={x["url"]:x for x in participation_sources(ctx)}
    identity={k:ctx[k] for k in ("league","season","fixture_id","fixture_start_utc","home_team_id","away_team_id")}
    result=dict(identity,format="EURO_PLAYER_FIXTURE_PARTICIPATION_V1",asof_utc=cutoff,
                archive_receipt_pins=[],official_report_verified_count=0,held_article_statements=[],
                source_rows=[],players=[],source_status=[],actual_participation_verified=False,
                availability_probability=None,model_input="CONDITIONAL_SENSITIVITY_ONLY",native_round=ctx.get("native_round"))
    if not 0<cutoff<ctx["fixture_start_utc"]:raise ValueError("PARTICIPATION_AFTER_TIPOFF")
    if (not isinstance(registration,dict) or registration.get("fixture_id")!=ctx["fixture_id"] or registration.get("season")!=ctx["season"]
        or str(registration.get("league","")).upper()!=league):
        return dict(result,status="NO_MATCHED_REGISTRATION")
    lookup={};names={};aliases={}
    for side in ("home","away"):
        reg=registration["teams"].get(side) if isinstance(registration.get("teams"),dict) else None
        team=ctx[side+"_team_id"]
        club=_official_team_key(league,ctx[side]["official_name"])
        if (not isinstance(reg,dict) or reg.get("team_id")!=team
            or any(type(reg.get(k)) is not int for k in ("observed_at_utc","ingested_at_utc"))
            or not 0<reg["observed_at_utc"]<=reg["ingested_at_utc"]<=cutoff or cutoff-reg["observed_at_utc"]>3600
            or not isinstance(reg.get("players"),list)
            or any(not isinstance(pid,str) or not pid for pid in reg["players"])
            or len(set(reg["players"]))!=len(reg["players"])
            or not isinstance(reg.get("player_names"),dict)):
            return dict(result,status="REGISTRATION_IDENTITY_OR_CLOCK_REFUSED")
        for pid in reg["players"]:
            name=reg["player_names"].get(pid)
            names[(side,pid)]=name
            key=player_key(name)
            if key and club:lookup.setdefault((club,key),[]).append((side,pid))
            # Reviewed exact alias: official PAM roster player 012738,
            # REUVERS, NATHAN, dorsal 3; archived Valencia match preview
            # roster row explicitly lists 3 Nate Reuvers. Never fuzzy-match
            # other players or use the alias if the current ID/name differs.
            if (league=="EUROLEAGUE" and team=="PAM" and club=="euroleague_valencia_basket"
                and pid=="012738" and key==player_key("Nathan Reuvers")):
                aliases[(side,pid)]=("Nate Reuvers",)
                lookup.setdefault((club,player_key("Nate Reuvers")),[]).append((side,pid))
    newest={};fresh={}
    for obs in observations if isinstance(observations,(tuple,list)) else ():
        if not isinstance(obs,dict) or not isinstance(obs.get("url"),str):continue
        spec=specs.get(obs.get("url"));stamp=obs.get("observed_at_utc");ingested=obs.get("ingested_at_utc")
        if (not spec or obs.get("source")!=spec["name"] or obs.get("kind")!=spec["kind"]
            or type(stamp) is not int or type(ingested) is not int
            or not 0<stamp<=ingested<=cutoff or cutoff-stamp>PARTICIPATION_MAX_AGE):continue
        fresh.setdefault(obs["url"],[]).append(obs)
        if obs["url"] not in newest or (ingested,digest(obs))>(newest[obs["url"]]["ingested_at_utc"],digest(newest[obs["url"]])):newest[obs["url"]]=obs
    result["archive_receipt_pins"]=sorted({digest(o) for items in fresh.values() for o in items})
    grouped={}
    for url,spec in sorted(specs.items()):
        obs=newest.get(url)
        if obs is None:
            result["source_status"].append(dict(source=spec["name"],status="NO_FRESH_RECEIPT",observed_at_utc=None,matched_rows=0))
            continue
        stamp=obs["observed_at_utc"];ingested=obs["ingested_at_utc"]
        source_state=dict(source=spec["name"],status=obs.get("status","SOURCE_RECEIPT_INVALID"),
            observed_at_utc=stamp,http_status=obs.get("http_status"),matched_rows=0,
            official_report_verified_count=0,rejection_counts={},article_links=len(obs["fixture_article_links"]) if isinstance(obs.get("fixture_article_links"),list) else 0,
            article_status=[a.get("status") for a in obs["participation_articles"] if isinstance(a,dict)]
                if isinstance(obs.get("participation_articles"),list) else [])
        result["source_status"].append(source_state)
        if obs.get("status")!="SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY" or obs.get("incomplete_html"):continue
        if obs.get("http_status") not in (None,200):
            source_state["status"]="SOURCE_HTTP_CONFLICT";continue
        try:
            body=base64.b64decode(obs["participation_body_b64"],validate=True)
            if not 0<len(body)<=MAX_INDEX_BYTES or hashlib.sha256(body).hexdigest()!=obs["document_sha256"]:
                source_state["status"]="SOURCE_BODY_HASH_REFUSED";continue
            candidates,_=_page_candidates(body,url,participation=True)
            if spec["name"] in ("EUROHOOPS_REPORTS","BASKETBALL_SPHERE_MATCH_REPORTS"):
                candidates=[] # discovery index, never player/fixture evidence
            if spec["name"]=="BASKETLOGY":candidates.extend(_basketlogy_card_candidates(body,ctx,names))
            source_state["candidate_rows"]=len(candidates)
            meta=parse_participation_metadata(body,observed_at_utc=stamp,source_url=url)
            source_state["collection_time_status"]=meta["collection_time_status"]
            source_state["collection_published_at_utc"]=meta["collection_published_utc"]
            source_state["collection_modified_at_utc"]=meta["collection_modified_utc"]
            source_state["publication_time_status"]=meta["publication_time_status"]
            source_state["rederived_article_links"]=len(_article_links_for_fixture(body,spec,ctx))
            if spec["name"]=="euroleague_anadolu_efes_istanbul":
                embedded=_efes_embedded_news(BeautifulSoup(body,"html.parser"))
                source_state["embedded_news_count"]=len(embedded)
                if not source_state["rederived_article_links"]:
                    source_state["discovery_status"]="EMBEDDED_NEWS_NO_TARGET_REPORT" if embedded else "NO_STATIC_FIXTURE_LINK_DYNAMIC_PAGE_UNVERIFIED"
            elif spec["name"] in ("EUROHOOPS","EUROHOOPS_REPORTS","BASKETBALL_SPHERE_MATCH_REPORTS") and not source_state["rederived_article_links"]:
                source_state["discovery_status"]="NO_TARGET_REPORT_LINK_IN_CATEGORY"
            published=meta["published_utc"] if meta["publication_time_status"]=="PRECISE_PAGE_PUBLICATION_TIME" else None
            if meta["publication_time_status"] in ("ARTICLE_PUBLICATION_CLOCK_REFUSED","ARTICLE_EVIDENCE_EXPIRED","ARTICLE_PUBLICATION_CONFLICT"):
                source_state["status"]="SOURCE_PUBLICATION_CLOCK_REFUSED";candidates=[]
        except (KeyError,TypeError,ValueError,OverflowError):
            source_state["status"]="SOURCE_BODY_OR_SCHEMA_REFUSED";continue
        for c in candidates:
            status=PARTICIPATION_STATUSES.get(c.get("source_reported_status"))
            club=_official_team_key(league,c.get("team_text"))
            key=player_key(c.get("player_text"))
            matches=lookup.get((club,key),[])
            reason=("STATUS_UNSUPPORTED" if status is None else
                "OTHER_TEAM_OR_UNKNOWN_CLUB" if club not in {_official_team_key(league,ctx[s]["official_name"]) for s in ("home","away")} else
                "NO_EXACT_ROSTER_NAME" if not matches else "AMBIGUOUS_PLAYER" if len(matches)!=1 else None)
            if reason:
                counts=source_state["rejection_counts"];counts[reason]=counts.get(reason,0)+1
                if reason in ("NO_EXACT_ROSTER_NAME","AMBIGUOUS_PLAYER"):
                    source_state.setdefault("unmatched_target_players",[]).append(dict(
                        player_text=c.get("player_text"),team_text=c.get("team_text"),reason=reason))
                continue
            side,pid=matches[0]
            if spec["kind"]=="OFFICIAL_CLUB_INDEX" and spec["name"]!=club:continue
            source_round=c.get("source_round");native_round=ctx.get("native_round")
            if source_round is not None and native_round is not None and source_round!=native_round:
                counts=source_state["rejection_counts"];counts["ROUND_MISMATCH"]=counts.get("ROUND_MISMATCH",0)+1
                continue
            scope="TEAM_CURRENT_ADVISORY"
            if (type(source_round) is int and source_round==native_round and published is not None
                and 0<=stamp-published<=48*3600):
                scope="ROUND_REPORT_MATCHED_NOT_LINEUP"
            row=dict(identity,side=side,team_id=ctx[side+"_team_id"],player_id=pid,player_name=names[(side,pid)],
                     source=spec["name"],priority=participation_priority(spec),source_url=url,
                     source_document_sha256=obs["document_sha256"],source_round=source_round,source_published_at_utc=published,
                     source_http_status=obs.get("http_status"),source_kind=spec["kind"],
                     source_receipt_sha256=digest(obs),source_modified_at_utc=meta["modified_utc"],
                     collection_published_at_utc=meta["collection_published_utc"],
                     collection_modified_at_utc=meta["collection_modified_utc"],
                     source_report_urls=c.get("source_report_urls",[]),source_injury_text=c.get("source_injury_text"),
                     source_player_text=c.get("player_text"),
                     identity_match_method="REVIEWED_EXACT_ID_ALIAS" if player_key(c.get("player_text"))!=player_key(names[(side,pid)]) else "EXACT_REGISTERED_NAME",
                     player_identity_verified=True,fixture_scope_verified=scope=="ROUND_REPORT_MATCHED_NOT_LINEUP",
                     publication_time_verified=published is not None,
                     official_report_verified=(spec["kind"]=="OFFICIAL_LEAGUE" and scope=="ROUND_REPORT_MATCHED_NOT_LINEUP" and obs.get("http_status")==200 and _verified_robots(obs)),
                     observed_at_utc=stamp,ingested_at_utc=ingested,source_scope=scope,reported_status=status,
                     actual_participation_verified=False,availability_probability=None)
            result["source_rows"].append(row);grouped.setdefault((side,pid),[]).append(row)
            source_state["matched_rows"]+=1
            if row["official_report_verified"]:source_state["official_report_verified_count"]+=1
        # Re-derive each still-fresh article from its own parent index and
        # exact bytes. Never redate an old article from the newest index.
        if spec["kind"]=="OFFICIAL_CLUB_INDEX" or spec["name"] in ("EUROHOOPS","EUROHOOPS_REPORTS","BASKETNEWS","OFFICIAL_LEAGUE","BASKETBALL_SPHERE","BASKETBALL_SPHERE_MATCH_REPORTS"):
            counts=source_state["rejection_counts"]
            def rejected(code):counts[code]=counts.get(code,0)+1
            seen=set()
            for parent in sorted(fresh[url],key=lambda o:(-o["ingested_at_utc"],digest(o))):
                if parent.get("article_fixture_id")!=ctx["fixture_id"] or not isinstance(parent.get("participation_articles"),list):continue
                try:
                    if parent.get("status")!="SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY" or parent.get("incomplete_html"):continue
                    parent_raw=base64.b64decode(parent["participation_body_b64"],validate=True)
                    if not 0<len(parent_raw)<=MAX_INDEX_BYTES or hashlib.sha256(parent_raw).hexdigest()!=parent["document_sha256"]:
                        rejected("ARTICLE_PARENT_HASH_REFUSED");continue
                    approved={x["url"] for x in _article_links_for_fixture(parent_raw,spec,ctx)}
                except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
                    rejected("ARTICLE_PARENT_SCHEMA_REFUSED");continue
                for article in parent["participation_articles"][:1]:
                    try:
                        if not isinstance(article,dict) or article.get("url") not in approved or article.get("source")!=spec["name"] or article.get("kind")!=spec["kind"]:
                            rejected("ARTICLE_SOURCE_REFUSED");continue
                        # A newer failed read for the same article supersedes
                        # older success; different article URLs stay separate.
                        if article["url"] in seen:continue
                        seen.add(article["url"])
                        if article.get("status")!="SOURCE_INDEX_OBSERVED_CANDIDATES_ONLY" or article.get("http_status")!=200 or article.get("incomplete_html"):
                            rejected("ARTICLE_HTTP_OR_CONTENT_REFUSED");continue
                        stamp_a=article.get("observed_at_utc")
                        ingest_a=parent["ingested_at_utc"]
                        if type(stamp_a) is not int or not 0<stamp_a<=ingest_a<=cutoff or cutoff-stamp_a>PARTICIPATION_MAX_AGE:
                            rejected("ARTICLE_EVIDENCE_EXPIRED");continue
                        raw=base64.b64decode(article["participation_body_b64"],validate=True)
                        if not 0<len(raw)<=MAX_BYTES or hashlib.sha256(raw).hexdigest()!=article["document_sha256"]:
                            rejected("ARTICLE_BODY_HASH_REFUSED");continue
                        ameta=parse_participation_metadata(raw,observed_at_utc=stamp_a,source_url=article["url"])
                        ap=ameta["published_utc"]
                        official_article=spec["kind"]=="OFFICIAL_CLUB_INDEX"
                        if spec["name"] in ("EUROHOOPS_REPORTS","BASKETBALL_SPHERE_MATCH_REPORTS") and not (
                            _verified_robots(parent) and _verified_robots(article)):
                            rejected("ARTICLE_ROBOTS_EVIDENCE_REFUSED");continue
                        if ameta["publication_time_status"]!="PRECISE_PAGE_PUBLICATION_TIME":
                            rejected(ameta["publication_time_status"])
                            # A date-only official statement is useful for
                            # conflict prevention and diagnosis, not primary
                            # admission or source publication verification.
                            if (official_article and ameta["publication_time_status"]=="ARTICLE_PUBLICATION_TIME_MISSING"
                                and ameta.get("publication_date")
                                # Date only is not a time pin. Allow a
                                # conservative recent-day diagnostic, not
                                # admission to a rotation or forecast.
                                and 0<=(datetime.fromtimestamp(stamp_a,ZoneInfo("Europe/Madrid")).date()
                                    -datetime.fromisoformat(ameta["publication_date"]).date()).days<=1
                                and _verified_robots(parent) and _verified_robots(article)):
                                for c in _club_article_rows(raw,ctx,spec,names,None,stamp_a,diagnostics=counts,
                                    diagnostic_only=True,aliases=aliases):
                                    club=_official_team_key(league,c["team_text"])
                                    matches=lookup.get((club,player_key(c["player_text"])),[])
                                    status=PARTICIPATION_STATUSES.get(c.get("source_reported_status"))
                                    if len(matches)!=1 or club!=spec["name"] or status is None:continue
                                    side,pid=matches[0]
                                    result["held_article_statements"].append(dict(identity,side=side,team_id=ctx[side+"_team_id"],
                                        player_id=pid,player_name=names[(side,pid)],reported_status=status,
                                        source=spec["name"],source_url=article["url"],source_round=c["source_round"],
                                        source_publication_date=ameta["publication_date"],source_published_at_utc=None,
                                        observed_at_utc=stamp_a,ingested_at_utc=ingest_a,evidence_text=c["evidence_text"],
                                        source_document_sha256=article["document_sha256"],source_receipt_sha256=digest(parent),
                                        player_identity_verified=True,fixture_scope_verified=True,publication_time_verified=False,
                                        official_report_verified=False,actual_participation_verified=False,availability_probability=None,
                                        model_input=False,reason="ARTICLE_PUBLICATION_TIME_MISSING"))
                                    source_state["held_article_statement_count"]=source_state.get("held_article_statement_count",0)+1
                            continue
                        if official_article:
                            rows=_club_article_rows(raw,ctx,spec,names,ap,stamp_a,diagnostics=counts,aliases=aliases)
                        else:
                            rows=_page_candidates(raw,article["url"],participation=True)[0]
                            if spec["name"] in ("EUROHOOPS","EUROHOOPS_REPORTS"):rows.extend(_editorial_article_candidates(raw,ctx,names))
                            if spec["name"]=="BASKETBALL_SPHERE_MATCH_REPORTS":
                                rows=_sphere_match_article_rows(raw,ctx,names,aliases)
                        for c in rows:
                            club=_official_team_key(league,c["team_text"])
                            matches=lookup.get((club,player_key(c["player_text"])),[])
                            if len(matches)!=1 or (official_article and club!=spec["name"]):
                                rejected("ARTICLE_PLAYER_ID_UNMATCHED");continue
                            side,pid=matches[0]
                            status=PARTICIPATION_STATUSES.get(c.get("source_reported_status"))
                            if status is None:
                                rejected("ARTICLE_STATUS_AMBIGUOUS");continue
                            if c.get("source_round") is not None and c["source_round"]!=ctx.get("native_round"):
                                rejected("ARTICLE_FIXTURE_SCOPE_MISMATCH");continue
                            fixture_verified=(type(c.get("source_round")) is int and c["source_round"]==ctx.get("native_round")) or (
                                spec["name"]=="BASKETBALL_SPHERE_MATCH_REPORTS" and c.get("fixture_date_matched") is True)
                            scope=("OFFICIAL_CLUB_MATCH_OUT_REPORTED" if status=="OUT" else "OFFICIAL_CLUB_MATCH_STATUS_REPORTED") if official_article else (
                                "ROUND_REPORT_MATCHED_NOT_LINEUP" if spec["kind"]=="OFFICIAL_LEAGUE" and fixture_verified else
                                "EDITORIAL_FIXTURE_DATE_ADVISORY" if spec["name"]=="BASKETBALL_SPHERE_MATCH_REPORTS" else "EDITORIAL_ROUND_ADVISORY")
                            official_verified=bool((official_article or spec["kind"]=="OFFICIAL_LEAGUE") and fixture_verified and
                                _verified_robots(article) and _verified_robots(parent))
                            row=dict(identity,side=side,team_id=ctx[side+"_team_id"],player_id=pid,player_name=names[(side,pid)],
                                source=spec["name"],priority=participation_priority(spec),source_url=article["url"],
                                source_document_sha256=article["document_sha256"],source_round=c["source_round"],
                                source_published_at_utc=ap,source_modified_at_utc=ameta["modified_utc"],
                                observed_at_utc=stamp_a,ingested_at_utc=ingest_a,source_receipt_sha256=digest(parent),
                                source_http_status=article["http_status"],source_kind=spec["kind"],
                                source_scope=scope,reported_status=status,
                                player_identity_verified=True,fixture_scope_verified=fixture_verified,
                                publication_time_verified=True,official_report_verified=official_verified,
                                evidence_text=c.get("evidence_text"),absence_reason=c.get("absence_reason"),
                                actual_participation_verified=False,availability_probability=None)
                            result["source_rows"].append(row);grouped.setdefault((side,pid),[]).append(row)
                            source_state["matched_rows"]+=1
                            if official_verified:source_state["official_report_verified_count"]=source_state.get("official_report_verified_count",0)+1
                    except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
                        rejected("ARTICLE_BODY_OR_SCHEMA_REFUSED")
    for (side,pid),name in sorted(names.items()):
        reports=sorted(grouped.get((side,pid),[]),key=lambda x:(x["priority"],-x["ingested_at_utc"],x["source"]))
        statuses={x["reported_status"] for x in reports}
        held=[x for x in result["held_article_statements"] if (x["side"],x["player_id"])==(side,pid)]
        # An unclocked official contrary statement cannot verify CONFLICT,
        # but it must prevent any otherwise eligible primary OUT admission.
        held_conflict=bool(statuses and any(x["reported_status"] not in statuses or x["reported_status"]!="OUT" for x in held))
        resolved="UNKNOWN" if not reports else "CONFLICT" if len(statuses)>1 else reports[0]["reported_status"]
        result["players"].append(dict(side=side,team_id=ctx[side+"_team_id"],player_id=pid,player_name=name,
            resolved_status=resolved,preferred_source=reports[0]["source"] if reports else None,
            evidence_sha256=digest(reports),official_report_verified=any(r.get("official_report_verified") is True for r in reports),
            held_article_statuses=sorted({r["reported_status"] for r in held}),
            primary_blocked_by_unverified_report=held_conflict,
            reported_absence_candidate=bool(statuses & {"OUT","QUESTIONABLE"}),
            primary_rotation_policy="HISTORICAL_MINUTE_REFERENCE",
            official_match_out_candidate=(not held_conflict and statuses=={"OUT"} and any(
                r.get("source_http_status")==200 and (r["source_scope"]=="OFFICIAL_CLUB_MATCH_OUT_REPORTED" or
                (r["source"]=="OFFICIAL_LEAGUE" and r["source_scope"]=="ROUND_REPORT_MATCHED_NOT_LINEUP"))
                for r in reports)),
            secondary_rotation_policy="ABSENT_HYPOTHESIS_ONLY" if statuses & {"OUT","QUESTIONABLE"} else "NONE",
            actual_participation_verified=False,availability_probability=None))
    result["official_report_verified_count"]=len({(r["side"],r["player_id"],r["reported_status"]) for r in result["source_rows"] if r.get("official_report_verified") is True})
    return dict(result,status="REPORTS_BOUND_CONDITIONAL_ONLY" if result["source_rows"] else "NO_ADMITTED_REPORTS")
