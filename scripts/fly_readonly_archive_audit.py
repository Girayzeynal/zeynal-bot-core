import hashlib,json,os,re,sqlite3,sys,tempfile,traceback
from pathlib import Path

root=Path('/data')
if len(sys.argv)!=2 or not re.fullmatch(r'[0-9]{1,20}-[0-9]{1,10}',sys.argv[1]):
    raise SystemExit('INVALID_AUDIT_RUN_KEY_REFUSING_TO_RUN')
run_key=sys.argv[1]
report=Path(f'/tmp/zeynal-readonly-audit-report-{run_key}.json')
if report.exists():
    raise RuntimeError('AUDIT_REPORT_ALREADY_EXISTS_FOR_THIS_RUN_REFUSING_TO_OVERWRITE')
def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):
            h.update(block)
    return h.hexdigest()
def state(path):
    return {'bytes':path.stat().st_size,'sha256':digest(path)} if path.is_file() else None
manifest_rel=Path('v3-compact/incoming/zeynal-fly-shadow.KdK85L/package/manifest.json')
manifest_max_bytes=1048576
manifest_max_refs=30000
manifest_max_total_bytes=10737418240
def verify_manifest():
    candidate=root/manifest_rel
    cursor=root
    for part in manifest_rel.parts:
        cursor=cursor/part
        if cursor.is_symlink():
            raise RuntimeError('V3_MANIFEST_PATH_CONTAINS_SYMLINK')
    resolved=candidate.resolve(strict=True)
    if root.resolve() not in resolved.parents or not resolved.is_file():
        raise RuntimeError('V3_MANIFEST_PATH_OUTSIDE_DATA_ROOT_OR_NOT_FILE')
    manifest_bytes=resolved.stat().st_size
    if manifest_bytes<=0 or manifest_bytes>manifest_max_bytes:
        raise RuntimeError('V3_MANIFEST_SIZE_LIMIT_OR_EMPTY')
    raw=resolved.read_bytes()
    try:
        document=json.loads(raw.decode('utf-8'))
    except Exception as exc:
        raise RuntimeError('V3_MANIFEST_INVALID_UTF8_OR_JSON') from exc
    if not isinstance(document,(dict,list)):
        raise RuntimeError('V3_MANIFEST_TOP_LEVEL_TYPE_UNSUPPORTED')
    path_keys=('path','relative_path','file','filename','archive_path')
    digest_keys=('sha256',)
    size_keys=('bytes','size_bytes','size')
    refs=[]
    def walk(node):
        if isinstance(node,dict):
            present=[key for key in path_keys if key in node and isinstance(node[key],str)]
            digest_present=[key for key in digest_keys if key in node]
            size_present=[key for key in size_keys if key in node]
            if present and (digest_present or size_present):
                if len(present)!=1 or len(digest_present)!=1 or len(size_present)!=1:
                    raise RuntimeError('V3_MANIFEST_REFERENCE_SCHEMA_AMBIGUOUS_OR_INCOMPLETE')
                refs.append((node[present[0]],node[digest_present[0]],node[size_present[0]]))
            for value in node.values():
                walk(value)
        elif isinstance(node,list):
            for value in node:
                walk(value)
    walk(document)
    if not refs:
        # The production V3 manifest is an integrity envelope, not the legacy
        # {"files": [{"path", "bytes", "sha256"}]} index expected by this walker.
        # Do not infer file paths from aggregate file_bytes/file_sha256 or science_pins.
        return {'status':'NOT_VERIFIED_SCHEMA_MISMATCH','path':str(manifest_rel),
                'bytes':manifest_bytes,'sha256':hashlib.sha256(raw).hexdigest(),
                'reference_count':0,'referenced_bytes':0,
                'reason':'MANIFEST_HAS_NO_EXPLICIT_PATH_SIZE_SHA256_REFERENCES'}
    if len(refs)>manifest_max_refs:
        raise RuntimeError('V3_MANIFEST_REFERENCE_COUNT_LIMIT_EXCEEDED')
    verified=[]; total_bytes=0
    for rel_value,sha_value,size_value in refs:
        if not isinstance(rel_value,str) or not rel_value or chr(92) in rel_value:
            raise RuntimeError('V3_MANIFEST_REFERENCE_PATH_INVALID')
        raw_parts=rel_value.split('/')
        rel=Path(rel_value)
        if (rel.is_absolute() or re.match(r'^[A-Za-z]:',rel_value)
                or any(part in ('','.', '..') for part in raw_parts)):
            raise RuntimeError('V3_MANIFEST_REFERENCE_PATH_TRAVERSAL')
        target=root/rel
        cursor=root
        for part in rel.parts:
            cursor=cursor/part
            if cursor.is_symlink():
                raise RuntimeError('V3_MANIFEST_REFERENCE_SYMLINK_REJECTED')
        resolved_target=target.resolve(strict=True)
        if root.resolve() not in resolved_target.parents or not resolved_target.is_file():
            raise RuntimeError('V3_MANIFEST_REFERENCE_OUTSIDE_ROOT_OR_NOT_FILE')
        if not isinstance(size_value,int) or isinstance(size_value,bool) or size_value<0:
            raise RuntimeError('V3_MANIFEST_REFERENCE_SIZE_INVALID')
        if not isinstance(sha_value,str) or not re.fullmatch(r'[0-9a-f]{64}',sha_value):
            raise RuntimeError('V3_MANIFEST_REFERENCE_SHA256_INVALID')
        actual_size=resolved_target.stat().st_size
        if actual_size!=size_value:
            raise RuntimeError('V3_MANIFEST_REFERENCE_SIZE_MISMATCH')
        total_bytes+=actual_size
        if total_bytes>manifest_max_total_bytes:
            raise RuntimeError('V3_MANIFEST_REFERENCE_BYTE_BUDGET_EXCEEDED')
        actual_sha=digest(resolved_target)
        if actual_sha!=sha_value:
            raise RuntimeError('V3_MANIFEST_REFERENCE_SHA256_MISMATCH')
        verified.append({'path':str(rel),'bytes':actual_size,'sha256':actual_sha})
    return {'path':str(manifest_rel),'bytes':manifest_bytes,'sha256':hashlib.sha256(raw).hexdigest(),
            'reference_count':len(verified),'referenced_bytes':total_bytes,
            'verified_references':verified}
try:
    manifest_report=verify_manifest()
    if manifest_report.get('status')=='NOT_VERIFIED_SCHEMA_MISMATCH':
        # Report the unverified state explicitly and stop before claiming that
        # archive references or any SQLite files were audited.
        result={'status':'NOT_VERIFIED_SCHEMA_MISMATCH','root':'/data',
                'v3_manifest':manifest_report,'v3_manifest_references_verified':False,
                'sqlite_audit_complete':False,'production_data_modified':False}
        tmp=report.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(result,ensure_ascii=False,sort_keys=True),encoding='utf-8')
        tmp.replace(report)
        print('AUDIT_RESULT_JSON:'+json.dumps(result,ensure_ascii=False,sort_keys=True))
        sys.exit(2)
    files=[]; dbs=[]; archives=[]; count=0
    for path in root.rglob('*'):
        if path.is_symlink() or not path.is_file():
            continue
        count+=1
        if count>30000:
            raise RuntimeError('DATA_INVENTORY_FILE_BUDGET_EXCEEDED')
        rel=path.relative_to(root)
        parts=[part.lower() for part in rel.parts]
        suffix=path.suffix.lower()
        is_archive=any(re.search(r'(^|[^a-z0-9])v[13]([^a-z0-9]|$)',part) or 'archive' in part for part in parts)
        is_archive=is_archive or suffix in ('.tar','.tgz','.gz','.zip','.7z')
        if is_archive:
            archives.append({'path':str(rel),'bytes':path.stat().st_size,'sha256':digest(path)})
        if suffix in ('.sqlite','.sqlite3','.db'):
            dbs.append(path)
    db_reports=[]; before={}
    for path in sorted(dbs):
        rel=str(path.relative_to(root))
        if path.stat().st_size>1073741824:
            db_reports.append({'path':rel,'status':'SKIPPED_SIZE_LIMIT','bytes':path.stat().st_size})
            continue
        before[rel]={'main':state(path),'wal':state(path.with_name(path.name+'-wal')),
                     'shm':state(path.with_name(path.name+'-shm'))}
        uri=path.resolve().as_uri()+'?mode=ro'
        conn=sqlite3.connect(uri,uri=True,timeout=2.0)
        try:
            conn.execute('PRAGMA query_only=ON')
            integrity=conn.execute('PRAGMA integrity_check(1)').fetchone()[0]
            tables={row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        role='NBA_LIVE_LEDGER' if {'live_analysis_snapshots','live_analysis_commit_receipts','verified_analysis_results'}<=tables else ('TELEGRAM_DELIVERY_JOURNAL' if 'delivery_events' in tables else 'OTHER_SQLITE')
        db_reports.append({'path':rel,'bytes':path.stat().st_size,'integrity':integrity,
                           'role':role,'table_count':len(tables),'tables':sorted(tables)})
    after={rel:{'main':state(root/rel),'wal':state((root/rel).with_name((root/rel).name+'-wal')),
                'shm':state((root/rel).with_name((root/rel).name+'-shm'))} for rel in before}
    unchanged=(len(before)==len(dbs) and before==after)
    integrity_failures=[item for item in db_reports
                        if item.get('integrity') is not None and item.get('integrity')!='ok']
    audit_failures=[item for item in db_reports if item.get('integrity')!='ok']
    audit_complete=(len(db_reports)==len(dbs) and not audit_failures)
    ledger=any(item.get('role')=='NBA_LIVE_LEDGER' for item in db_reports)
    journal=any(item.get('role')=='TELEGRAM_DELIVERY_JOURNAL' for item in db_reports)
    result={'status':'READ_ONLY_AUDIT_FINISHED','root':'/data','files_scanned':count,
            'archive_files':archives,'archive_file_count':len(archives),
            'v3_manifest':manifest_report,
            'sqlite_databases':db_reports,'sqlite_database_count':len(db_reports),
            'nba_live_ledger_found':ledger,'telegram_delivery_journal_found':journal,
            'all_production_sqlite_files_unchanged':unchanged,
            'production_sqlite_file_states_before':before,
            'production_sqlite_file_states_after':after,
            'sqlite_integrity_failures':integrity_failures,
            'sqlite_audit_failures':audit_failures,
            'sqlite_audit_complete':audit_complete,
            'device_verification':'NOT_RUN_IN_THIS_PASS'}
    tmp=report.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(result,ensure_ascii=False,sort_keys=True),encoding='utf-8')
    tmp.replace(report)
    print('AUDIT_RESULT_JSON:'+json.dumps({'status':result['status'],'files_scanned':count,
        'archive_file_count':len(archives),'sqlite_database_count':len(db_reports),
        'v3_manifest':{k:manifest_report[k] for k in ('path','bytes','sha256','reference_count','referenced_bytes')},
        'v3_manifest_references_verified':True,
        'nba_live_ledger_found':ledger,'telegram_delivery_journal_found':journal,
        'sqlite_integrity_failures':len(integrity_failures),
        'sqlite_audit_failures':len(audit_failures),
        'sqlite_audit_complete':audit_complete,
        'all_production_sqlite_files_unchanged':unchanged,
        'device_verification':'NOT_RUN_IN_THIS_PASS'},ensure_ascii=False,sort_keys=True))
    if audit_failures or not unchanged or not ledger:
        sys.exit(2)
except Exception as exc:
    result={'status':'READ_ONLY_AUDIT_FAILED','error_type':type(exc).__name__,'error':str(exc)}
    report.write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8')
    traceback.print_exc()
    sys.exit(1)
