"""Operational checkpoint adapter for the unchanged overtime scan algorithm."""
from core.team_identity import digest
from hybrid_engine.runtime_stage_state import pin
import hashlib
from pathlib import Path

NAME="nba_overtime_scan_v1"


def scope(scan):
    module=Path(__file__).with_name("overtime_archive_continuation.py")
    policy=Path(__file__).with_name("overtime_research.py")
    return dict(league=scan.league,year=scan.year,cutoff=scan.cutoff,
                members=scan.members,refs_count=len(scan.refs),
                implementation_sha256=hashlib.sha256(module.read_bytes()+policy.read_bytes()).hexdigest())


def save(journal,scan):
    state=dict(scope=scope(scan),cursor=scan.position,receipts=scan.receipts,
               earliest=scan.earliest,identity=scan.identity,conflicts=sorted(scan.conflicts))
    return journal.checkpoint(NAME,state)


def restore(journal,scan):
    state=journal.load_checkpoint(NAME)
    if state is None or state.get("scope")!=scope(scan):return False
    cursor=state["cursor"];receipts=state["receipts"]
    if type(cursor) is not int or not 0<=cursor<=len(scan.refs) or type(receipts) is not int or not 0<=receipts<=cursor:
        raise ValueError("OVERTIME_CHECKPOINT_CURSOR")
    earliest=state["earliest"];identity=state["identity"];conflicts=set(state["conflicts"])
    if not isinstance(earliest,dict) or not isinstance(identity,dict) or not set(earliest)<=set(identity) or not conflicts<=set(identity):
        raise ValueError("OVERTIME_CHECKPOINT_STATE")
    for key,row in earliest.items():
        sig=(row["fixture_start_utc"],row["home_team_id"],row["away_team_id"],
             digest(row["periods"]),tuple(row["final_scores"]))
        saved=identity[key]
        if tuple(saved[:4])+(tuple(saved[4]),)!=sig or row["fixture_id"]!=key:
            raise ValueError("OVERTIME_CHECKPOINT_ROW_PIN")
    scan.position=cursor;scan.receipts=receipts;scan.earliest=earliest
    scan.identity={k:tuple(v[:4])+(tuple(v[4]),) for k,v in identity.items()}
    scan.conflicts=conflicts
    return True
