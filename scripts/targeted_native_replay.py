"""Read-only export and native replay for exactly two observed NBA fixtures.

No provider calls, Telegram calls, SQLite writes, model fit, or backfill.
The ZIP is a new user-controlled export; original files remain untouched.
"""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import time
from zipfile import ZipFile, ZIP_DEFLATED

from core.team_identity import digest
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from hybrid_engine.player_inputs import load_snapshot, validate_witness
from hybrid_engine.player_minutes import MinutesArchive
from hybrid_engine.current_roster import pdf_extract
from hybrid_engine.current_market_review import fixture_journal_directory
from hybrid_engine.provider_bridge import ProviderBridge, odds_observations, native_market_coverage, requested_market_keys
from hybrid_engine.provider_identity import archived_price_clock
from hybrid_engine.rotation_report import records
from hybrid_engine.rotation_premium import replay_paths

TARGETS = ('401910061', '401910068')
MAX_BYTES = 48 * 1024 * 1024


def run(root, output, *, roster_only=False, compact=False):
    root = root.resolve(strict=True)
    ledger = root/'live-nba/nba-hybrid.sqlite'
    shadow = root/'player-shadow'
    report = dict(format='TARGETED_NATIVE_ARCHIVE_REPLAY_V1', targets={}, errors=[],
                  scope='LOCAL_ARCHIVE_REPLAY_NOT_INDEPENDENT_PROVIDER_ATTESTATION')
    stored = set()
    total = 0
    bridge = None if roster_only else ProviderBridge(None, root/'provider-evidence')
    pdf_cache = {}
    report['roster_only'] = roster_only

    def read(p, maximum=16*1024*1024):
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(root) or p.stat().st_size > maximum:
            raise ValueError('ARCHIVE_PATH_OR_SIZE_REFUSED')
        return json.loads(p.read_text())

    def add(name, raw):
        nonlocal total
        if name in stored:
            return
        if total + len(raw) > MAX_BYTES:
            raise ValueError('EXPORT_SIZE_BUDGET')
        z.writestr(name, raw)
        stored.add(name)
        total += len(raw)

    def obj(name, value):
        add(name, json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode())

    def wrapped(p):
        w = read(p)
        if digest(w['payload']) != w['sha256']:
            raise ValueError('WRAPPER_HASH_MISMATCH')
        return w

    def issue(dst, stage, exc):
        dst.setdefault('errors', []).append(dict(stage=stage, error=type(exc).__name__,
            reason=str(exc) if str(exc).isupper() and len(str(exc))<110 else 'DETAIL_NOT_EXPORTED'))

    with ZipFile(output, 'x', compression=ZIP_DEFLATED) as z:
        native = RuntimeLedgerReports(ledger).read('NBA', summarize=False)
        if native.get('status') != 'VERIFIED_LIVE_REPORT':
            raise ValueError('LEDGER_UNVERIFIED')
        for espn in TARGETS:
            dst = report['targets'][espn] = dict(roster=[], minutes=[], collections=[], rotations=[], markets=[])
            rows = [r for r in native['forecasts'] if espn in r.get('provider_fixture_ids', [])]
            if len(rows) != 1:
                dst['status'] = 'EXACTLY_ONE_ORIGINAL_REQUIRED'
                continue
            row = rows[0]
            fid = row['fixture_id']
            dst['canonical_fixture_id'] = fid
            snapshot = load_snapshot(ledger, fid, verified_row=row)
            obj(espn+'/original-snapshot.json', snapshot)
            obj(espn+'/original-ledger-row.json', row)

            # Export immutable raw source bytes using the exact review's pins.
            for folder in (root/'current-roster', shadow/'current-roster'):
                # Do not discard the whole folder when unrelated reviews
                # exceed a global count. Stream the bounded search, then
                # authenticate only the exact fixture's candidate records.
                scan=dict(folder=str(folder.relative_to(root)), scanned=0, matched=0,
                          complete=True)
                dst.setdefault('roster_scans', []).append(scan)
                began=time.monotonic()
                for path in folder.glob('review-*.json'):
                    if scan['scanned']>=20000 or time.monotonic()-began>90:
                        scan['complete']=False
                        issue(dst,'roster',ValueError('ROSTER_SCAN_PARTIAL_BUDGET'))
                        break
                    scan['scanned']+=1
                    try:
                        w=read(path,maximum=1024*1024);p=w['payload']
                        if espn not in p.get('provider_fixture_ids', []):
                            continue
                        if p.get('fixture_id')!=fid or digest(p)!=w['sha256'] or path.stem!='review-'+w['sha256']:
                            raise ValueError('ROSTER_FIXTURE_OR_HASH_MISMATCH')
                        scan['matched']+=1
                        obj(espn+'/roster/'+path.name, w)
                        entry=dict(review_sha256=w['sha256'], observed_at_utc=p['observed_at_utc'],
                            official_code=p.get('official_code'), valid_until_utc=p.get('valid_until_utc'),
                            raw_sources=[])
                        dst['roster'].append(entry)
                        for s in p.get('sources', []):
                            sp=folder/('source-'+digest(s)+'.json')
                            try:
                                raw=read(sp); body=bytes.fromhex(raw['body_hex'])
                                if hashlib.sha256(body).hexdigest()!=s['body_sha256'] or \
                                    {k:v for k,v in raw.items() if k!='body_hex'}!=s:
                                    raise ValueError('SOURCE_BODY_HASH_MISMATCH')
                                tag=s['body_sha256']
                                kind='pdf' if body.startswith(b'%PDF-') else 'json' if body.lstrip().startswith((b'{',b'[')) else 'bin'
                                add(espn+'/raw-roster/'+tag+'.'+kind,body)
                                entry['raw_sources'].append(dict(url=s['url'],sha256=tag,status='EXACT_BODY_HASH_MATCHED'))
                                if kind=='pdf':
                                    if tag not in pdf_cache:
                                        with tempfile.TemporaryDirectory() as tmp:
                                            pdf=Path(tmp)/'source.pdf'; pdf.write_bytes(body)
                                            pdf_cache[tag]=pdf_extract(pdf,deadline=time.monotonic()+12)
                                    parsed=pdf_cache[tag]
                                    obj(espn+'/pdf-replay/'+tag+'.json',parsed)
                                    entry['pdf_replay_status']=parsed.get('status')
                                    entry['pdf_rows']=len(parsed.get('rows',[]))
                            except Exception as exc:
                                issue(entry,'raw_source',exc)
                    except Exception as exc:
                        issue(dst,'roster_review',exc)

            if roster_only:
                dst['status']='ROSTER_AUDIT_COLLECTED_WITH_EXPLICIT_GAPS'
                continue
            for path in sorted(shadow.glob('collection-*.json')):
                try:
                    w=wrapped(path); p=w['payload']
                    if p.get('fixture_id')!=fid:
                        continue
                    obj(espn+'/player/'+path.name,w)
                    dst['collections'].append({k:p.get(k) for k in ('status','reason','evaluated_at_utc','projection','conditional_rotation','rotation_diagnostics')})
                    cond=(p.get('conditional_rotation') or {}).get('sha256')
                    if cond:
                        cp=shadow/('conditional-rotation-'+cond+'.json')
                        cw=wrapped(cp)
                        if cw['sha256']!=cond:
                            raise ValueError('CONDITIONAL_PIN_MISMATCH')
                        obj(espn+'/player/'+cp.name,cw)
                except Exception as exc:
                    issue(dst,'collection',exc)
            md=shadow/'minutes'
            if md.is_dir():
                for path in sorted(md.glob('minutes-*.json')):
                    try:
                        w=wrapped(path); p=w['payload']
                        if p['projection']['payload']['fixture_id']!=fid:
                            continue
                        pub=MinutesArchive(md).read(path)
                        replay=validate_witness(pub,shadow)
                        obj(espn+'/player/'+path.name,w)
                        wp=shadow/('inputs-'+pub['projection']['sha256']+'.json')
                        obj(espn+'/player/'+wp.name,wrapped(wp))
                        dst['minutes'].append(dict(pin=pub['projection']['sha256'],status='EXACT_WITNESS_REPLAY_MATCHED',
                            home_minutes=sum(r['expected_minutes'] for r in replay['home']),
                            away_minutes=sum(r['expected_minutes'] for r in replay['away'])))
                    except Exception as exc:
                        issue(dst,'minutes',exc)
            try:
                diag=[]
                entries,excluded,duplicates=records(shadow,ledger,selector=espn,
                    diagnostics=diag,include_minute_updates=True,all_minute_revisions=True)
                dst['rotation_exclusions']=excluded
                for e in entries:
                    paths=replay_paths(shadow,e); p=e[3]
                    obj(espn+'/rotation/joint-score-'+e[2]+'.json',p)
                    for prefix,pin in [('period-score-',p['period_sha256']),('joint-pool-',p['residual_pool_sha256'])]:
                        f=shadow/(prefix+pin+'.json')
                        obj(espn+'/rotation/'+f.name,wrapped(f))
                    dst['rotations'].append(dict(pin=e[2],status='EXACT_SIMULATION_REPLAY_MATCHED',
                        source=p.get('rotation_source'),scenarios=len(paths),
                        mean_quarters=paths.mean(axis=0).tolist(),scenario_sha256=p['simulation']['scenario_sha256']))
            except Exception as exc:
                issue(dst,'rotation',exc)
            # Exact stored V3 samples: reconstruct intervals from the frozen
            # paths, not from fresh training or current results.
            from hybrid_engine.paired_archive_audit import protocols, ReadOnlyAssessments
            from hybrid_engine.assessment_storage import decode_paths
            from hybrid_engine.distributions import Forecast
            from hybrid_engine.intervals import prediction_intervals
            import numpy as np
            dst['v3']=[]
            for family, folder in protocols(root):
                if family!='current-assessment':
                    continue
                registry=ReadOnlyAssessments(folder/'records')
                try:
                    for item in registry.records():
                        p=item['payload']
                        if p['fixture']['canonical_id']!=fid:
                            continue
                        pin=digest(p)
                        ref=next(a for a in p['assets'] if a['file'].startswith('joint-paths-'))
                        asset=registry.read_asset(ref)
                        samples=decode_paths(asset); q=p['candidate']
                        forecast=Forecast(q['model'],np.asarray(q['quarters']),samples=samples,metadata=q['metadata'])
                        if prediction_intervals(forecast)!=p['intervals'] or asset['summary']!=q:
                            raise ValueError('V3_ARCHIVED_SAMPLE_REPLAY_MISMATCH')
                        obj(espn+'/v3/forecast-'+pin+'.json',p)
                        obj(espn+'/v3/'+ref['file'],asset)
                        dst['v3'].append(dict(pin=pin,model=q['model'],generated_at_utc=p['prediction_generated_at_utc'],
                            status='ARCHIVED_PATH_INTERVAL_REPLAY_MATCHED',scenarios=len(samples),
                            mean_quarters=samples.mean(axis=0).tolist(),sample_sha256=p['intervals']['sample_sha256'],
                            overtime_present='overtime_research' in asset))
                except Exception as exc:
                    issue(dst,'v3',exc)
            # Only export archived provider reports explicitly bound to this
            # fixture, plus their exact receipt references. No credentials.
            provider_root=root/'provider-evidence'
            candidates=sorted(provider_root.glob('provider-*.json'))+sorted(provider_root.glob('segments/??/provider-*.json'))
            dst['secondary_provider']=[]
            if len(candidates)>4096:
                issue(dst,'secondary_provider',ValueError('PROVIDER_SCAN_BUDGET'))
            else:
                for path in candidates:
                    try:
                        w=wrapped(path); p=w['payload']
                        if p.get('format')!='ISOLATED_PROVIDER_REVIEW_V1' or p.get('fixture_id')!=fid:
                            continue
                        secondary=p.get('providers',{}).get('API_BASKETBALL')
                        if not secondary:
                            continue
                        entry=dict(status=secondary.get('status'),operation=secondary.get('operation'),
                            report_sha256=w['sha256'],evaluated_at_utc=p.get('evaluated_at_utc'),source_pins=[])
                        for pin in (secondary.get('source_pin'),(secondary.get('season_selection') or {}).get('catalog_source_pin')):
                            if not pin:
                                continue
                            receipt=bridge.read_receipt(pin)
                            obj(espn+'/raw-secondary/provider-'+pin+'.json',dict(payload=receipt,sha256=pin))
                            entry['source_pins'].append(pin)
                        dst['secondary_provider'].append(entry)
                        obj(espn+'/secondary/report-'+w['sha256']+'.json',secondary)
                    except Exception as exc:
                        issue(dst,'secondary_provider',exc)
            market=root/'current-market-reviews'
            files=sorted(set(market.glob('review-*.json')) |
                         set(fixture_journal_directory(market,'NBA',fid).glob('review-*.json')))
            if len(files)>1024:
                issue(dst,'market',ValueError('MARKET_SCAN_BUDGET'))
                continue
            for path in files:
                try:
                    w=wrapped(path); p=w['payload']
                    if not p.get('reviews') or p['reviews'][0]['fixture']['fixture_id']!=fid:
                        continue
                    obj(espn+'/market/'+path.name,w)
                    ctx=p['native_price_context']
                    checks={}
                    for v in p['reviews']:
                        s=v['source']
                        pins=(s['event_clock_binding']['payload']['discovery_receipt_sha256'],s['receipt_sha256'])
                        if pins not in checks:
                            discovery,detail=(bridge.read_receipt(pin) for pin in pins)
                            with archived_price_clock(p['decision_utc']):
                                obs,rejected=odds_observations(detail,ctx,discovery=discovery)
                            checks[pins]={o['sha256'] for o in obs}
                            for pin,receipt in zip(pins,(discovery,detail)):
                                obj(espn+'/raw-market/provider-'+pin+'.json',dict(payload=receipt,sha256=pin))
                            dst['markets'].append(dict(decision_utc=p['decision_utc'],batch=w['manifest_sha256'],
                                coverage=native_market_coverage(detail['document'],sorted(requested_market_keys(detail)),obs),
                                rejected=rejected,quota=detail.get('quota')))
                        if v['observation_sha256'] not in checks[pins]:
                            raise ValueError('MARKET_OBSERVATION_REPLAY_MISMATCH')
                    for item in dst['markets']:
                        if item['batch']==w['manifest_sha256']:
                            item['status']='NATIVE_OBSERVATION_REPLAY_MATCHED'
                except Exception as exc:
                    issue(dst,'market',exc)
            dst['status']='AUDIT_COLLECTED_WITH_EXPLICIT_GAPS'
        obj('audit-summary.json',report)
    if compact:
        for fid,data in report['targets'].items():
            print('MAC:',fid,'DURUM:',data.get('status'))
            for scan in data.get('roster_scans',[]):
                print('TARAMA:',json.dumps(scan,ensure_ascii=False))
            reviews=data.get('roster',[])
            print('KADRO_KAYDI:',len(reviews),
                  'HAM_BELGE_ESLESME:',sum(len(r['raw_sources']) for r in reviews),
                  'PDF_REPLAY:',sum(bool(r.get('pdf_replay_status')) for r in reviews))
            for review in sorted(reviews,key=lambda r:r['observed_at_utc'])[-3:]:
                print('SON_KADRO:',review['observed_at_utc'],review['official_code'],
                      'PDF:',review.get('pdf_replay_status'), 'SATIR:',review.get('pdf_rows'))
            errors=data.get('errors',[])+[e for r in reviews for e in r.get('errors',[])]
            from collections import Counter
            print('HATALAR:',dict(Counter(e['stage']+':'+e['reason'] for e in errors)))
    else:
        print(json.dumps(report,ensure_ascii=False,indent=2))
    print('EXPORT:',output)


if __name__=='__main__':
    a=argparse.ArgumentParser()
    a.add_argument('--data-directory',type=Path,required=True)
    a.add_argument('--output',type=Path,required=True)
    a.add_argument('--roster-only',action='store_true')
    a.add_argument('--compact',action='store_true')
    args=a.parse_args()
    run(args.data_directory,args.output,roster_only=args.roster_only,compact=args.compact)
