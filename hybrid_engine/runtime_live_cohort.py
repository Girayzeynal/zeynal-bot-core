"""Current-source V3 cohort adapter. Local staging only, never /data.

No frozen snapshot/memo admission. Cache *normalized observations*, not a
selected cohort. Every call rechecks dependencies and replays the accepted
selection algorithm at the requested cutoff. New/changed files are read
and revalidated. The existing FeatureStore, V1/V2 and model pins stay intact.
"""
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
import json
import os
import stat
import threading
import time

from core.team_identity import digest
from hybrid_engine import adaptive_data as a
from hybrid_engine import runtime_cohort_cache as c
from hybrid_engine import runtime_cohort_index as index
from hybrid_engine.data import local_path

MAX_DIRECTORY_ENTRIES=20000
MAX_CACHE_BYTES=32*1024**2
MAX_CACHE_ENTRIES=4096

class Generation:
    """Read a bounded, observed local generation; not a global writer lock."""
    def __init__(self,store):
        self.store=store
        self.directories={}
        self.used={}
        self.reads=0
        self.bytes=0

    def scan(self,parent):
        parent=local_path(parent)
        before=c.directory_stamp(parent)
        entries={}
        if before is not None:
            with os.scandir(parent) as it:
                for e in it:
                    if len(entries)>=MAX_DIRECTORY_ENTRIES:raise ValueError("LIVE_GENERATION_DIRECTORY_LIMIT")
                    entries[e.name]=e
        if c.directory_stamp(parent)!=before:raise ValueError("LIVE_GENERATION_CHANGED")
        return entries

    def entries(self,parent):
        if parent not in self.directories:self.directories[parent]=self.scan(parent)
        return self.directories[parent]

    def feed_names(self,entries):
        return [n for n in entries if n.startswith("feed-") and n.endswith(".json")]

    def stamp(self,path):
        e=self.entries(path.parent).get(path.name)
        value=None
        if e is not None:
            info=e.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):raise ValueError("LIVE_GENERATION_FILE_TYPE")
            value=tuple(c.fingerprint(info))
        if path in self.used and self.used[path]!=value:raise ValueError("LIVE_GENERATION_CHANGED")
        self.used[path]=value
        return value

    def read_bytes(self,path,limit):
        expected=self.stamp(path)
        if expected is None or expected[0]>limit:raise ValueError("LIVE_GENERATION_FILE_LIMIT_OR_MISSING")
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as f:
            before=os.fstat(f.fileno())
            if not stat.S_ISREG(before.st_mode) or tuple(c.fingerprint(before))!=expected:
                raise ValueError("LIVE_GENERATION_CHANGED")
            raw=f.read(limit+1)
            if len(raw)!=expected[0] or tuple(c.fingerprint(os.fstat(f.fileno())))!=expected:
                raise ValueError("LIVE_GENERATION_CHANGED")
        self.reads+=1;self.bytes+=len(raw)
        return raw

    def read(self,path,limit):
        return json.loads(self.read_bytes(path,limit))

    def verify(self):
        fresh={parent:self.scan(parent) for parent in self.directories}
        if self.feed_names(fresh[self.store.root])!=self.feed_names(self.directories[self.store.root]):
            raise ValueError("LIVE_GENERATION_FEED_ORDER_CHANGED")
        for path,stamp in self.used.items():
            e=fresh[path.parent].get(path.name)
            if e is None:now=None
            else:
                s=e.stat(follow_symlinks=False)
                if not stat.S_ISREG(s.st_mode):raise ValueError("LIVE_GENERATION_FILE_TYPE")
                now=tuple(c.fingerprint(s))
            if now!=stamp:raise ValueError("LIVE_GENERATION_CHANGED")
        return digest([[str(p),stamp] for p,stamp in sorted(self.used.items())])

class Memo:
    """Process-local derived bytes only; no offline cache import."""
    def __init__(self):
        self.entries=OrderedDict();self.size=0
    def get(self,key):
        raw=self.entries.get(key)
        if raw is None:return None
        self.entries.move_to_end(key);return json.loads(raw)
    def put(self,key,value):
        raw=json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
        if len(raw)>MAX_CACHE_BYTES:return
        old=self.entries.pop(key,None)
        if old is not None:self.size-=len(old)
        while self.entries and (self.size+len(raw)>MAX_CACHE_BYTES or len(self.entries)>=MAX_CACHE_ENTRIES):
            _,removed=self.entries.popitem(last=False);self.size-=len(removed)
        self.entries[key]=raw;self.size+=len(raw)

class Selection(index.Index):
    """Use accepted Index.replay, but never its frozen-snapshot persistence."""
    def __init__(self,store,year,gen,memo):
        self.store=store;self.year=year;self.gen=gen;self.memo=memo
        self.clock_max=0;self.clock_complete=True
        self.counts=dict(normalized_feeds=0,reused_feeds=0,deferred_feeds=0,
                         normalized_boxes=0,reused_boxes=0,deferred_boxes=0)
        names=gen.feed_names(gen.entries(store.root))
        if len(names)>2048:raise ValueError("ADAPTIVE_FEED_BUDGET")
        self.body=dict(feeds=[])
        for name in names:
            p=store.root/name;fp=gen.stamp(p)
            if fp is None or fp[0]>4096:raise ValueError("ADAPTIVE_FEED_SIZE")
            key=("feed",str(p),fp)
            ref=memo.get(key)
            if ref is None:
                w=gen.read(p,4096);ref=w["payload"]
                expected=digest(dict(league=ref["league"],year=ref["year"],fixtures=ref["fixtures_sha256"]))
                if digest(ref)!=w["sha256"] or name!="feed-"+expected+".json":
                    raise ValueError("ADAPTIVE_FEED_PIN")
                memo.put(key,ref)
            self.body["feeds"].append(dict(ref=ref))

    def versions(self,e,cutoff):
        ref=e["ref"];p=Path(ref["path"])
        # Native NBA receipts are flat under one of the configured roots.
        # Refuse nested/escaped/symlink paths rather than broadening access.
        if not p.is_absolute() or ".." in p.parts or p.parent not in self.store.roots:
            raise ValueError("ADAPTIVE_SOURCE_PATH_OR_BUDGET")
        fp=self.gen.stamp(p)
        if fp is None or fp[0]>c.MAX_FILE:raise ValueError("ADAPTIVE_SOURCE_PATH_OR_BUDGET")
        key=("source",str(p),fp,digest(ref),self.year)
        item=self.memo.get(key)
        if item is not None and item["ingested"]>cutoff:
            self.clock_complete=False;self.counts["deferred_feeds"]+=1;return []
        if item is not None and "versions" in item:
            self.counts["reused_feeds"]+=1;return self.note_versions(item["ingested"],item["versions"])
        receipt=self.gen.read(p,c.MAX_FILE)
        if digest(receipt)!=ref["sha256"]:raise ValueError("ADAPTIVE_SOURCE_REFERENCE_PIN")
        ingested=receipt["ingested_at_utc"]
        if ingested>cutoff:
            self.clock_complete=False;self.memo.put(key,dict(ingested=ingested));self.counts["deferred_feeds"]+=1;return []
        native=a.native_catalog(receipt,"NBA",self.year)
        if digest(native["payload"]["fixtures"])!=ref["fixtures_sha256"]:
            raise ValueError("ADAPTIVE_FEED_NATIVE_CONTENT_PIN")
        versions=index.plain_versions(a.historical_rows([(native,native["sha256"])]))
        self.memo.put(key,dict(ingested=ingested,versions=versions));self.counts["normalized_feeds"]+=1
        return self.note_versions(ingested,versions)

    def note_versions(self,ingested,versions):
        self.clock_max=max(self.clock_max,ingested)
        for group in versions:
            for row in group:self.clock_max=max(self.clock_max,a.available_at(row,a.STRICT))
        return versions

    def box(self,row,cutoff):
        path=self.store.boxes/"box-receipts"/(digest(dict(provider=row["provider"],url=a.url_for(row)))+".json")
        fp=self.gen.stamp(path)
        if fp is None:return None
        if fp[0]>c.MAX_FILE:raise ValueError("ADAPTIVE_NATIVE_BOX_SIZE")
        key=("box",str(path),fp,digest(row))
        item=self.memo.get(key)
        if item is not None and item["ingested"]>cutoff:
            self.clock_complete=False;self.counts["deferred_boxes"]+=1;return None
        if item is not None and "box" in item:
            self.counts["reused_boxes"]+=1;box=item["box"]
        else:
            receipt=self.gen.read(path,c.MAX_FILE);ingested=receipt["ingested_at_utc"]
            if ingested>cutoff:
                self.clock_complete=False;self.memo.put(key,dict(ingested=ingested));self.counts["deferred_boxes"]+=1;return None
            box=a.normalize_box(row,receipt)
            if type(box) is not dict or "archive_evidence" in box or getattr(box,"_witness",None) is not None:
                raise ValueError("INDEX_RUNTIME_WITNESS_NOT_SERIALIZABLE")
            self.memo.put(key,dict(ingested=ingested,box=box));self.counts["normalized_boxes"]+=1
        effective=a.effective_box_time(box)
        self.clock_max=max(self.clock_max,effective)
        return deepcopy(box) if effective<=cutoff else None

class LiveCohort:
    """Per-worker adapter; no monkey patch, no cache shared with V1/V2."""
    def __init__(self,store):
        self.store=store;self.memo=Memo();self.lock=threading.Lock();self.last=None

    def cohort(self,league,year,cutoff,*,compare=False,witness=None):
        if league!="NBA":raise ValueError("LIVE_GENERATION_NBA_ONLY")
        if type(cutoff) is not int or not 0<cutoff<=int(time.time()):raise ValueError("INDEX_PAST_CUTOFF_REQUIRED")
        if not self.lock.acquire(blocking=False):raise ValueError("LIVE_GENERATION_BUSY")
        self.last=None
        try:
            start=time.monotonic()
            gen=Generation(self.store);selected=Selection(self.store,year,gen,self.memo)
            rows=selected.replay(cutoff)
            pin=gen.verify();seconds=round(time.monotonic()-start,3)
            reference_seconds=None;parity=False;reference_mode="NOT_COMPARED"
            if compare:
                t=time.monotonic();reference=self.store.cohort(league,year,cutoff)
                reference_seconds=round(time.monotonic()-t,3)
                if gen.verify()!=pin or digest(reference)!=digest(rows):
                    raise ValueError("LIVE_GENERATION_PARITY_OR_CHANGE")
                parity=True;reference_mode="CURRENT_RECOMPUTE"
            elif witness is not None:
                # Prior equality is transferable only if the dependency generation,
                # selected cohort AND all relevant clock boundaries agree.
                prior=witness["cutoff_utc"]
                parity=(pin==witness["generation_sha256"] and digest(rows)==witness["cohort_sha256"]
                    and (prior==cutoff or (selected.clock_complete and selected.clock_max<=min(prior,cutoff))))
                reference_mode="PRIOR_EQUALITY_SAME_GENERATION_AND_CLOCK_INTERVAL" if parity else "PRIOR_EQUALITY_NOT_TRANSFERABLE"
            self.last=dict(status="CURRENT_GENERATION_COHORT_OBSERVED",cutoff_utc=cutoff,
                generation_sha256=pin,cohort_sha256=digest(rows),rows=len(rows),
                seconds=seconds,reference_seconds=reference_seconds,reference_parity=parity,reference_mode=reference_mode,
                availability_clock_max=selected.clock_max,availability_clock_complete=selected.clock_complete,
                physical_reads=gen.reads,physical_bytes=gen.bytes,cache_bytes=self.memo.size,
                dependency_count=len(gen.used),**selected.counts)
            return rows
        except Exception:
            # Do not retain derived bytes admitted during a refused generation.
            self.memo=Memo();raise
        finally:self.lock.release()

class V3StoreView:
    """Explicit dependency injection for V3 only; other worker reads untouched."""
    def __init__(self,original,*,compare=True,witness=None):
        self.original=original;self.adapter=LiveCohort(original);self.compare=compare;self.witness=witness
    def cohort(self,league,year,cutoff):
        rows=self.adapter.cohort(league,year,cutoff,compare=self.compare,witness=self.witness)
        if not self.adapter.last["reference_parity"]:raise ValueError("LIVE_COHORT_REFERENCE_NOT_VERIFIED")
        return rows
    def __getattr__(self,name):
        return getattr(self.original,name)
