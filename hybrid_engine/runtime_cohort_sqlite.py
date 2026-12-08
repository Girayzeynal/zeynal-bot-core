"""Bounded SQLite derived index. No access to original ledger or live data."""
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path

MAX_BYTES=128*1024**2
MAX_RECORD=64*1024**2
MAX_ROWS=17000
RESERVE=128*1024**2
MAX_MEMOS=8

def encode(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def sha(raw):return hashlib.sha256(raw).hexdigest()

def pack(kind,key,value):
    raw=encode(value)
    if len(raw)>MAX_RECORD:raise ValueError("INDEX_RECORD_LIMIT")
    return kind,str(key),raw,sha(raw)

def unpack(row):
    raw,pin=row
    if not isinstance(raw,bytes) or len(raw)>MAX_RECORD or sha(raw)!=pin:raise ValueError("INDEX_CHECKPOINT_PIN")
    return json.loads(raw)

def path_guard(path):
    if path.resolve()!=path:raise ValueError("INDEX_PATH")
    for p in (path,Path(str(path)+"-journal"),Path(str(path)+"-wal"),Path(str(path)+"-shm")):
        if p.is_symlink():raise ValueError("INDEX_PATH")
        if p.exists():
            s=p.lstat()
            if not stat.S_ISREG(s.st_mode) or s.st_size>MAX_BYTES:raise ValueError("INDEX_STORAGE_LIMIT")
            if p!=path:raise ValueError("INDEX_ACTIVE_SIDECAR")

def connect(path,write=False):
    path_guard(path)
    uri=path.as_uri()+"?mode="+("rwc" if write else "ro")
    con=sqlite3.connect(uri,uri=True,timeout=3)
    con.execute("PRAGMA trusted_schema=OFF")
    if write:
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA synchronous=FULL")
        con.execute("PRAGMA max_page_count="+str(MAX_BYTES//con.execute("PRAGMA page_size").fetchone()[0]))
    else:con.execute("PRAGMA query_only=ON")
    return con

def get(con,kind,key):
    row=con.execute("SELECT raw,sha FROM records WHERE kind=? AND key=?",(kind,str(key))).fetchone()
    if row is None:raise ValueError("INDEX_RECORD_MISSING")
    return unpack(row)

def read(path,scope,cutoff=None):
    """Return a narrow memo or the full normalized index in a read transaction."""
    with closing(connect(path)) as con:
        con.execute("BEGIN")
        header=get(con,"header","current")
        if header["scope"]!=scope:raise ValueError("INDEX_CHECKPOINT_PIN")
        deps=get(con,"deps","current")
        if sha(encode(deps))!=header["deps_sha"]:raise ValueError("INDEX_CHECKPOINT_PIN")
        if cutoff is not None:
            row=con.execute("SELECT raw,sha FROM records WHERE kind='memo' AND key=?",(str(cutoff),)).fetchone()
            if row is not None:
                memo=unpack(row)
                if memo["scope"]!=scope or memo["cutoff"]!=cutoff:raise ValueError("INDEX_CHECKPOINT_PIN")
                # Memo is independent from the normalized index. It was
                # published after parity and keeps its own dependency closure.
                return None,deps,memo
        records=con.execute("SELECT kind,key,raw,sha FROM records WHERE kind IN ('feed','box') ORDER BY kind,key").fetchall()
        if len(records)>MAX_ROWS:raise ValueError("INDEX_STORAGE_LIMIT")
        manifest=[[kind,key,pin] for kind,key,raw,pin in records]
        if sha(encode(manifest))!=header["records_sha"]:raise ValueError("INDEX_CHECKPOINT_PIN")
        feeds=[];boxes={}
        for kind,key,raw,pin in records:
            v=unpack((raw,pin))
            if kind=="feed":feeds.append(v)
            else:boxes[key]=v
        return dict(scope=scope,dependencies=deps,feeds=feeds,boxes=boxes),deps,None

def save(path,body,cutoff,rows,cohort_sha,counts):
    """One bulk transaction. Unchanged blobs are not rewritten by SQLite."""
    start=time.perf_counter()
    entries=[pack("feed",f"{n:08d}",v) for n,v in enumerate(body["feeds"])]
    entries.extend(pack("box",k,v) for k,v in body["boxes"].items())
    entries.sort(key=lambda r:(r[0],r[1]))
    if len(entries)>MAX_ROWS:raise ValueError("INDEX_STORAGE_LIMIT")
    manifest=[[k,n,pin] for k,n,raw,pin in entries]
    deps=body["dependencies"]
    entries.extend([pack("header","current",dict(scope=body["scope"],deps_sha=sha(encode(deps)),records_sha=sha(encode(manifest)))),
                    pack("deps","current",deps),
                    pack("memo",cutoff,dict(scope=body["scope"],cutoff=cutoff,rows=rows,cohort_sha256=cohort_sha,
                         dependencies=deps,counts=counts))])
    size=sum(len(x[2]) for x in entries)
    if size>MAX_BYTES//2:raise ValueError("INDEX_STORAGE_LIMIT")
    free=os.statvfs(path.parent)
    if free.f_bavail*free.f_frsize<RESERVE+2*size:raise ValueError("INDEX_DISK_RESERVE")
    new=not path.exists()
    # A new database is built under a unique private name, then published.
    # A failed first transaction cannot leave an apparently admitted index.
    import tempfile
    if new:
        fd,name=tempfile.mkstemp(prefix=".index-",suffix=".sqlite",dir=path.parent);os.close(fd);target=Path(name)
    else:target=path
    try:
        with closing(connect(target,write=True)) as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS records(kind TEXT NOT NULL,key TEXT NOT NULL,raw BLOB NOT NULL,sha TEXT NOT NULL,PRIMARY KEY(kind,key)) WITHOUT ROWID")
            con.executemany("INSERT INTO records VALUES(?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET raw=excluded.raw,sha=excluded.sha WHERE records.sha<>excluded.sha",entries)
            # Feed membership is immutable and box entries only accumulate.
            old=con.execute("SELECT key FROM records WHERE kind='memo' ORDER BY CAST(key AS INTEGER) DESC").fetchall()
            con.executemany("DELETE FROM records WHERE kind='memo' AND key=?",old[MAX_MEMOS:])
            con.commit()
        if new:
            if path.exists():raise ValueError("INDEX_CONCURRENT_PUBLICATION")
            os.replace(target,path)
            fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
        return dict(index_transactions=1,index_write_seconds=round(time.perf_counter()-start,3),index_encoded_bytes=size)
    finally:
        if new and target.exists():target.unlink()
