import hashlib
import json
import os
import time
from collections import Counter
from copy import deepcopy

import pytest

from core.team_identity import digest
from hybrid_engine import p0_automatic_sources as auto


def receipt(url, now, body=b'%PDF-1.4 synthetic fixture'):
    return dict(url=url,status='RECEIVED',http_status=200,started_at_utc=now-1,
                observed_at_utc=now,body=body,body_sha256=hashlib.sha256(body).hexdigest())


def save_review(root, payload):
    pin=digest(payload)
    (root/'roster'/('review-'+pin+'.json')).write_text(json.dumps(dict(payload=payload,sha256=pin)))
    return pin


def original(now, lead=3600):
    return dict(league='NBA',fixture_id='test-game',season='2026/2027',fixture_start_utc=now+lead,
        provider_fixture_ids=['123'],home=dict(provider_id='1',official_name='Home'),
        away=dict(provider_id='2',official_name='Away'))


def review(snapshot, now, *, stamp=None):
    return dict({k:snapshot[k] for k in ('fixture_id','season','fixture_start_utc','provider_fixture_ids')},
        observed_at_utc=now-1,valid_until_utc=now+100,
        record_class='SOURCE_ACCESS_PROBE_NOT_FORECAST_LINKED',status='CURRENT_SOURCE_OBSERVATIONS',
        official_report=dict(report_timestamp_utc=stamp if stamp is not None else now-60),
        official_pdf_clock_verified=True,official_pdf_http_status=200,
        official_code='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED',
        directory_witnesses={'1':{'complete':True},'2':{'complete':True}},
        official_target_team_rows={'1':1,'2':1},official_target_identity_unmatched=0,
        official_fixture_rejected_rows=0,espn_directory_unmatched=0)


def test_shared_pdf_reuses_original_clock_then_expires(tmp_path):
    now=[int(time.time())]
    cache=auto.SharedRosterCache(tmp_path,clock=lambda:now[0])
    url='https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-02_06_15PM.pdf'
    r=receipt(url,now[0])
    cache.remember(r)
    assert cache.find(url)==r
    now[0]+=299
    assert cache.find(url)['observed_at_utc']==r['observed_at_utc']
    now[0]+=1
    assert cache.find(url) is None


def test_archive_receipt_reuse_after_restart_and_bad_hash(tmp_path):
    now=int(time.time())
    url='https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-02_06_15PM.pdf'
    r=receipt(url,now)
    meta={k:v for k,v in r.items() if k!='body'}
    p=tmp_path/('source-'+digest(meta)+'.json')
    p.write_text(json.dumps(dict(meta,body_hex=r['body'].hex())))
    assert auto.SharedRosterCache(tmp_path,clock=lambda:now).find(url)==r
    p.write_text(json.dumps(dict(meta,body_hex=b'wrong'.hex())))
    assert auto.SharedRosterCache(tmp_path,clock=lambda:now).find(url) is None


def test_pdf_extraction_reused_by_sha(tmp_path,monkeypatch):
    body=b'%PDF-1.4 synthetic fixture'; pin=hashlib.sha256(body).hexdigest()
    pdf=tmp_path/('pdf-'+pin+'.pdf'); pdf.write_bytes(body)
    rows=[{'synthetic':True}]
    ext=dict(source_pdf_sha256=pin,worker_row_schema_verified=True,
        status='PARSED_TABLE_ROWS_REQUIRE_ID_VERIFICATION',rows=rows,rows_sha256=digest(rows))
    p=tmp_path/('pdf-extraction-'+digest(ext)+'.json');p.write_text(json.dumps(ext))
    def forbidden(*args,**kwargs):pytest.fail('second extraction not necessary')
    monkeypatch.setattr(auto,'pdf_extract',forbidden)
    assert auto.SharedRosterCache(tmp_path).extract(pdf,deadline=time.monotonic()+5)==ext


def test_newer_report_invalidates_older_fixture_review(tmp_path,monkeypatch):
    now=int(time.time()); s=original(now);(tmp_path/'roster').mkdir()
    monkeypatch.setattr('hybrid_engine.official_report_link.select_link',lambda *a:None)
    pin=save_review(tmp_path,review(s,now,stamp=now-300))
    assert auto.fresh_review(tmp_path,s,now)==pin
    other=dict(s,fixture_id='other-game',provider_fixture_ids=['456'])
    save_review(tmp_path,review(other,now,stamp=now-60))
    assert auto.fresh_review(tmp_path,s,now) is None


def test_closed_window_never_starts_native_cycle(tmp_path):
    now=int(time.time()); cache=auto.SharedRosterCache(tmp_path/'roster',clock=lambda:now)
    def forbidden(*args,**kwargs):pytest.fail('closed window must not construct agent')
    src=auto.P0AutomaticSources(tmp_path,cache,clock=lambda:now,agent_factory=forbidden)
    assert src.prepare(original(now,900))['status']=='P0_AUTO_WINDOW_CLOSED_OR_TOO_EARLY'


def test_valid_review_reused_without_native_cycle(tmp_path,monkeypatch):
    now=int(time.time()); cache=auto.SharedRosterCache(tmp_path/'roster',clock=lambda:now)
    monkeypatch.setattr(auto,'fresh_review',lambda *a:'a'*64)
    monkeypatch.setattr(auto,'history_due',lambda *a:[])
    def forbidden(*args,**kwargs):pytest.fail('fresh review must not construct agent')
    src=auto.P0AutomaticSources(tmp_path,cache,clock=lambda:now,agent_factory=forbidden)
    out=src.prepare(original(now)); assert out['review_sha256']=='a'*64 and out['actual_cycle_requests']==0


def test_persistent_cooldown_is_shared_with_cli(tmp_path,monkeypatch):
    now=int(time.time()); cache=auto.SharedRosterCache(tmp_path/'roster',clock=lambda:now)
    monkeypatch.setattr(auto,'fresh_review',lambda *a:None)
    monkeypatch.setattr(auto,'history_due',lambda *a:['1','2'])
    (tmp_path/'.nba-p0-cycle.lock').write_text(str(now-10))
    def forbidden(*args,**kwargs):pytest.fail('cooldown must not construct agent')
    src=auto.P0AutomaticSources(tmp_path,cache,clock=lambda:now,agent_factory=forbidden)
    out=src.prepare(original(now));assert out['status']=='P0_AUTO_CYCLE_COOLDOWN'
    assert out['next_attempt_utc']==now-10+auto.INTERVAL


def test_missing_evidence_cycle_and_immutable_snapshot(tmp_path,monkeypatch):
    now=int(time.time()); s=original(now);before=deepcopy(s)
    cache=auto.SharedRosterCache(tmp_path/'roster',clock=lambda:now)
    monkeypatch.setattr(auto,'history_due',lambda *a:['1','2'])
    monkeypatch.setattr('hybrid_engine.official_report_link.select_link',lambda *a:None)
    class Agent:
        calls=0;counts=Counter();storage_limited=False
        def __init__(self,*args,**kwargs):pass
        def _disk(self):pass
        def _index_archive(self):pass
        def _roster_get(self,*args,**kwargs):pytest.fail('synthetic agent must not make HTTP requests')
        def nba_p0_targets(self,day,pairs):
            self.calls+=2
            return 2026,[dict(canonical_id=s['fixture_id'],start_ts_utc=s['fixture_start_utc'],
                provider_fixture_ids=s['provider_fixture_ids'],home_team_id='1',away_team_id='2')]
        def nba_p0_rosters(self,*args):
            self.calls+=5;save_review(tmp_path,review(s,now));return []
        def nba_p0_history(self,*args,**kwargs):
            self.calls+=9;return {'1':{'history_ready':True},'2':{'history_ready':True}}
    src=auto.P0AutomaticSources(tmp_path,cache,clock=lambda:now,agent_factory=Agent)
    out=src.prepare(s)
    assert out['status']=='P0_AUTO_REVIEW_READY' and out['actual_cycle_requests']==16
    assert out['review_sha256'] and s==before and out['forecast_created'] is False
