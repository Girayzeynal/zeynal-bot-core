"""Small stdlib-only lane and memory admission for a dedicated shadow worker.

The lock serializes this new lane, not unrelated legacy production tasks.
No swap, VM resize, process suspension, or legacy scheduler mutation.
"""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat

MIB=1024**2
RESERVE=24*MIB
MIN_WORKER_AS=96*MIB
MAX_WORKER_AS=192*MIB
CONFIGURED_LIMIT=256*MIB

@contextmanager
def serial_lane(path):
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):raise ValueError("SHADOW_LOCK_TYPE")
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as e:raise ValueError("SHADOW_LANE_BUSY") from e
        yield
    finally:os.close(fd)

def meminfo():
    values={}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k,_,v=line.partition(":")
        if k in ("MemTotal","MemAvailable","SwapTotal","SwapFree"):
            values[k]=int(v.split()[0])*1024
    if not 0<values["MemTotal"]<=CONFIGURED_LIMIT or not 0<=values["MemAvailable"]<=values["MemTotal"]:
        raise ValueError("SHADOW_GUEST_MEMORY_SCOPE")
    return values

def oom_count():
    for line in Path("/proc/vmstat").read_text().splitlines():
        k,v=line.split()
        if k=="oom_kill":return int(v)
    raise ValueError("SHADOW_OOM_COUNTER_UNAVAILABLE")

def cgroup_memory():
    # A v2 memory controller may additionally constrain the guest process.
    # If not exposed, use guest /proc memory and kernel OOM counter.
    entry=next((l.split(":",2)[2] for l in Path("/proc/self/cgroup").read_text().splitlines()
                if l.startswith("0::")),None)
    if entry is None:return None
    root=Path("/sys/fs/cgroup")
    candidate=root/entry.lstrip("/")
    if not (candidate/"memory.current").is_file():candidate=root
    current=candidate/"memory.current";limit=candidate/"memory.max"
    if not current.is_file() or not limit.is_file():return None
    maximum=limit.read_text().strip()
    events=candidate/"memory.events"
    oom=None
    if events.is_file():oom=dict(x.split() for x in events.read_text().splitlines())
    return dict(current=int(current.read_text()),maximum=None if maximum=="max" else int(maximum),
                oom_kill=None if oom is None else int(oom.get("oom_kill",0)))

def budget(memory,cgroup=None):
    headroom=memory["MemAvailable"]
    if cgroup is not None and cgroup["maximum"] is not None:
        headroom=min(headroom,max(0,cgroup["maximum"]-cgroup["current"]))
    cap=min(MAX_WORKER_AS,CONFIGURED_LIMIT-RESERVE,memory["MemTotal"]-RESERVE,headroom-RESERVE)
    return dict(headroom_bytes=headroom,worker_as_limit_bytes=max(0,cap),
                reserve_bytes=RESERVE,admitted=cap>=MIN_WORKER_AS)
