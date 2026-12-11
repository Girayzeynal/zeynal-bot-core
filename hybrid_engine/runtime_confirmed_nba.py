"""Operational NBA confirmed-original reader, not a replacement for a pinned
research reader. SQL stepping is bounded separately from JSON validation.
No schema, archive, first-publication or model mutation.
"""
from contextlib import closing
import sqlite3

from hybrid_engine.data import local_path
from hybrid_engine.sqlite_read_guard import BUSY_SECONDS,bounded_rows,retry_read
from live_analysis_ledger import LiveAnalysisLedger
from ledger_reports import MAX_ROWS,MAX_PAYLOAD_BYTES
from hybrid_engine.runtime_reports import MAX_READ_BYTES


def read_confirmed_runtime(path):
    path=local_path(path)
    def read():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=BUSY_SECONDS)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            rows=[];size=0
            sql="""SELECT s.league,s.fixture_id,s.model_digest,
                CASE WHEN length(CAST(s.payload AS BLOB))<=? THEN s.payload END,
                s.sha256,r.snapshot_sha256,r.completed_utc,length(CAST(s.payload AS BLOB))
                FROM live_analysis_snapshots s JOIN live_analysis_commit_receipts r
                USING(league,fixture_id,model_digest)
                WHERE s.league='NBA'
                ORDER BY s.league,s.fixture_id,s.model_digest LIMIT ?"""
            for row in bounded_rows(db,sql,(MAX_PAYLOAD_BYTES,MAX_ROWS+1)):
                if len(rows)>=MAX_ROWS:raise ValueError('NBA_FORWARD_SCAN_LIMIT')
                if row[3] is None or row[-1]>MAX_PAYLOAD_BYTES:raise ValueError('NBA_FORWARD_PAYLOAD_LIMIT')
                size+=row[-1]
                if size>MAX_READ_BYTES:raise ValueError('NBA_FORWARD_READ_BYTES_LIMIT')
                rows.append(row)
            return rows
    out=[]
    for league,fid,md,raw,pin,receipt,archived,_ in retry_read(read):
        p=LiveAnalysisLedger._decode(raw,pin,expected=(league,fid,md))
        if pin!=receipt or p['league']!='NBA':raise ValueError('NBA_FORWARD_SNAPSHOT_PIN')
        if not p['prediction_generated_at_utc']<=p['created_at_utc']<=archived<min(
                p['fixture_start_utc'],p.get('record_deadline_utc',p['fixture_start_utc'])):
            raise ValueError('NBA_FORWARD_COMMIT_CLOCK')
        out.append(dict(snapshot=p,snapshot_sha256=pin))
    return out
