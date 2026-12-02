"""Offline paired fixture transport benchmark on four pinned real NBA receipts.

This measures source reuse under an explicit replay clock, NOT live latency,
provider quota units, actual data completeness, or score accuracy. No HTTP.
Neither transport may skip the final authoritative fixture recheck in production.
"""
from copy import deepcopy
import json
from pathlib import PurePosixPath
import tarfile
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine.nba_replay import NBAReplayArchive
from hybrid_engine.source_policy import ControlledTransport
from verified_analysis import VerifiedAnalyzeService


def source_cases():
    archive=NBAReplayArchive()
    cases=archive.cases()
    # Use the validated scheduled-fixture identity receipts, not current data.
    wanted={}
    for case in cases:
        p=case['snapshot']
        native=archive._native[p['fixture_id']]
        wanted[p['fixture_id']]=(p,native)
    documents={}
    with tarfile.open(archive.packet,'r:gz') as tf:
        for m in tf.getmembers():
            if not m.name.startswith('live-nba-optimized/assets/') or not PurePosixPath(m.name).name.startswith('source-'):
                continue
            r=json.load(tf.extractfile(m))
            for fid,(p,n) in wanted.items():
                if fid in documents:continue
                if not all(r.get(k)==v for k,v in n.items()):continue
                if not any(x['file']==PurePosixPath(m.name).name and x['sha256']==digest(r)
                           for x in p['source_assets']):continue
                documents[fid]=r
    if set(documents)!=set(wanted):raise ValueError('BENCHMARK_RECEIPT_NOT_FOUND')
    return sorted(((p,documents[fid]) for fid,(p,_) in wanted.items()),
                  key=lambda x:x[0]['prediction_generated_at_utc'])


def compare():
    cases=source_cases()
    current={'receipt':None}
    counts={'existing':0,'central':0}
    def native(kind):
        def fetch(provider,url):
            counts[kind]+=1
            r=current['receipt']
            if (provider,url)!=(r['provider'],r['source_url']):raise ValueError('UNEXPECTED_REPLAY_REQUEST')
            return deepcopy(r)
        return fetch
    existing=VerifiedAnalyzeService(None,fetcher=native('existing'))
    central=ControlledTransport(native('central'),max_age=240,reuse_seconds=239)
    equal=0;causal=0;gaps={}
    for p,r in cases:
        current['receipt']=r
        now=p['prediction_generated_at_utc']
        with patch('time.time',return_value=now):
            a=existing.fetch(r['provider'],r['source_url'])
            b=central(r['provider'],r['source_url'])
        equal+=int(a.get('document_sha256')==b.get('document_sha256')==r['document_sha256'])
        causal+=int(all(0<x['observed_at_utc']<=x['ingested_at_utc']<=now and
                        now-x['observed_at_utc']<240 for x in (a,b)))
        for k in p.get('missing_data',[]):gaps[k]=gaps.get(k,0)+1
    # Inject a rate-limit response; verify backoff without network or sleeps.
    first_p,first_r=cases[0]
    calls=[0]
    def limited(provider,url):
        calls[0]+=1
        return dict(provider=provider,source_url=url,status='SOURCE_RATE_LIMITED',http_status=429,retry_after_seconds=60)
    guard=ControlledTransport(limited)
    stamp=first_p['prediction_generated_at_utc']
    with patch('time.time',return_value=stamp):
        initial=guard(first_r['provider'],first_r['source_url'])
    with patch('time.time',return_value=stamp+1):
        retry=guard(first_r['provider'],first_r['source_url'])
    return dict(format='AGENT_PAIRED_ARCHIVE_TRANSPORT_V1',fixture_count=len(cases),
        existing_source_reads=counts['existing'],central_source_reads=counts['central'],
        identical_document_digests=equal,causal_clock_pairs=causal,
        recorded_data_gaps=gaps,forced_429_attempts=calls[0],
        forced_429_status=initial['status'],second_attempt_status=retry['status'],
        final_prematch_recheck_included=False,live_http_calls=0,
        forecast_mae_computed=False,production_changed=False)


if __name__=='__main__':
    print(json.dumps(compare(),sort_keys=True,allow_nan=False))
