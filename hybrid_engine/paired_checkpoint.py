"""Opt-in private derived restart checkpoints for the paired A3 audit.

Not an archive, not a cold content audit. Same-UID cache trust matches the
incremental index. Only a sealed coverage marker authorizes prefix reuse.
Every restored protocol must reopen its source files and recheck stamps.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
from threading import Lock

from hybrid_engine.paired_incremental_index import (
    ProtocolIndex, canonical, digest, file_stamp, private_directory,
)

MAX_FILE = 8 * 1024 * 1024
MAX_PROOFS = 16384
MAX_SHARDS = 128
MAX_DIRECTORY_BYTES = 128 * 1024 * 1024
SCHEMA = 'A3_DURABLE_PREFIX_V1'
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError)


def implementation_pin(index_validator):
    base=Path(__file__).parent
    files=('paired_checkpoint.py','paired_archive_continuation.py',
           'paired_detail_policy.py','paired_error_axes.py','live_metrics.py',
           'unified_results_view.py')
    return digest([index_validator,[(name,hashlib.sha256((base/name).read_bytes()).hexdigest())
                                   for name in files]])


def directory_witness(folder):
    out={}
    for name in ('.','forecasts','player-forecasts','records'):
        path=folder/name
        try:
            info=path.lstat()
        except FileNotFoundError:
            out[name]=None
            continue
        if not stat.S_ISDIR(info.st_mode) or path.resolve()!=path.absolute():
            raise ValueError('A3_CHECKPOINT_DIRECTORY_SCOPE')
        # Check actual enumeration access, including an empty directory.
        with os.scandir(path) as entries:
            next(entries,None)
        out[name]=file_stamp(info)
        if file_stamp(path.lstat())!=out[name]:
            raise ValueError('A3_CHECKPOINT_DIRECTORY_CHANGED')
    return out


class WitnessIndex(ProtocolIndex):
    """Record all successful index-mediated reads, even nonretained proofs."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.witness={}
        try:self.directories=directory_witness(self.folder)
        except ERRORS:self.directories=None

    def read(self,path,**kwargs):
        path=Path(path).absolute()
        try:before=file_stamp(path.lstat())
        except ERRORS:
            self.directories=None
            before=None
        result=super().read(path,**kwargs)
        if self.directories is not None:
            try:
                rel=str(path.relative_to(self.folder))
                after=file_stamp(path.lstat())
                if before!=after or (rel in self.witness and self.witness[rel]!=after) or len(self.witness)>=MAX_PROOFS:
                    self.directories=None
                else:self.witness[rel]=after
            except ERRORS:self.directories=None
        return result

    def proof(self):
        if self.directories is None or not self.witness:
            return None
        try:
            if directory_witness(self.folder)!=self.directories:return None
        except ERRORS:return None
        return dict(directories=self.directories,files=self.witness)


class DurablePrefix:
    def __init__(self,index_dir,root,validator,window_only):
        index_dir=private_directory(index_dir,root)
        self.directory=private_directory(index_dir/'continuation-v1',root)
        self.identity=dict(schema=SCHEMA,root=str(root),validator=implementation_pin(validator),
                           window_only=bool(window_only))
        self.manifest=self.directory/('cursor-'+digest([str(root),bool(window_only)])+'.json')
        self.note='NEW'
        self.write_lock=Lock()
        self.restored=0
        self.saved_position=0

    def read(self,path):
        try:
            st=path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077 or st.st_size>MAX_FILE:
                return None
            with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
                if file_stamp(os.fstat(stream.fileno()))!=file_stamp(st):return None
                raw=stream.read(MAX_FILE+1)
                if len(raw)>MAX_FILE or file_stamp(os.fstat(stream.fileno()))!=file_stamp(st):return None
            if file_stamp(path.lstat())!=file_stamp(st):return None
            w=json.loads(raw)
            p=w['payload']
            if digest(p)!=w['sha256'] or p['identity']!=self.identity:return None
            return p
        except ERRORS:return None

    def write(self,path,payload):
        # Four A3 readers share one bounded derived directory. Serialize only
        # cache writes, not native validation or source reads.
        with self.write_lock:
            return self._write(path,payload)

    def _write(self,path,payload):
        tmp=None
        try:
            raw=canonical(dict(payload=payload,sha256=digest(payload)))
            if len(raw)>MAX_FILE:return False
            total=0;shards=0;exists=False
            with os.scandir(self.directory) as entries:
                for entry in entries:
                    info=entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
                        return False
                    total+=info.st_size
                    if entry.name.startswith('page-') and entry.name.endswith('.json'):shards+=1
                    if entry.name==path.name:exists=True
                    if total>MAX_DIRECTORY_BYTES:return False
            # Include the temporary replacement bytes and any retained
            # interrupted-write files. Never delete a source or old cache.
            if total+len(raw)>MAX_DIRECTORY_BYTES:return False
            if not exists and shards>=MAX_SHARDS and path!=self.manifest:return False
            tmp=self.directory/('.cursor-'+secrets.token_hex(16)+'.tmp')
            with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:
                stream.write(raw);stream.flush();os.fsync(stream.fileno())
            os.replace(tmp,path)
            fd=os.open(self.directory,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
            return True
        except ERRORS:return False
        finally:
            if tmp is not None:
                try:tmp.unlink(missing_ok=True)
                except OSError:pass

    def context(self,scan):
        return dict(cutoff=scan.cutoff,inventory=scan.membership_sha256,
                    labels=scan.labels_sha256,plans=digest(scan.plan_pins))

    def restore_context(self,scan,labels,archives,now,maximum_age):
        saved=self.read(self.manifest)
        if not saved or saved.get('retired'):return labels,archives
        try:
            ctx=saved['context']
            if (type(ctx['cutoff']) is not int or not 0<=now-ctx['cutoff']<=maximum_age
                or ctx['inventory']!=scan.membership_sha256 or ctx['plans']!=digest(scan.plan_pins)
                or type(saved['position']) is not int or not 0<saved['position']<=len(scan.members)
                or any(v.get('status')!='READ' for v in archives.values())
                or any(v.get('status')!='READ' for v in saved['archives'].values())
                or set(archives)!=set(saved['archives'])):
                raise ValueError('A3_CHECKPOINT_CONTEXT_CHANGED')
            keys={tuple(k) for k in saved['label_keys']}
            frozen={k:labels[k] for k in keys}
            if digest(sorted((list(k),r) for k,r in frozen.items()))!=ctx['labels']:
                raise ValueError('A3_CHECKPOINT_LABEL_CHANGED')
            for k in labels.keys()-keys:
                clock=labels[k].get('label_available_utc')
                if type(clock) is not int or clock<=ctx['cutoff']:
                    raise ValueError('A3_CHECKPOINT_NEW_OLD_LABEL')
            scan.cutoff=ctx['cutoff']
            self.saved_position=saved['position']
            self.note='REVALIDATING_SEALED_PREFIX'
            return frozen,saved['archives']
        except ERRORS:
            self.note='CONTEXT_INVALIDATED'
            return labels,archives

    def commit(self,scan,terminal):
        if terminal:
            saved=self.write(self.manifest,dict(identity=self.identity,retired=True))
        else:
            if not scan.position or any(v.get('status')!='READ' for v in scan.archives.values()):
                return
            saved=self.write(self.manifest,dict(identity=self.identity,retired=False,
                context=self.context(scan),position=max(scan.position,self.saved_position),
                label_keys=scan.checkpoint_label_keys,archives=scan.archives))
        if not saved:self.note='CHECKPOINT_WRITE_UNAVAILABLE'

    def page_path(self,folder):
        return self.directory/('page-'+digest([self.identity,str(folder)])+'.json')

    def save_page(self,scan,folder,result,pairs,index):
        if result.get('status') not in ('PAIRED','NO_MATCHED_PUBLICATIONS') or pairs is None:return
        proof=index.proof()
        if proof is None:return
        row=dict(result)
        details=row.pop('_fixture_details',{})
        page=dict(identity=self.identity,context=self.context(scan),folder=str(folder),
                  result=row,details=[[list(k),dict(v)] for k,v in details.items()],
                  pairs=[[list(k),v] for k,v in pairs.items()],proof=proof)
        if not self.write(self.page_path(folder),page):
            self.note='CHECKPOINT_PAGE_WRITE_UNAVAILABLE'

    def restore_steps(self,scan,index,family,folder):
        # Generator cooperatively yields for every source proof. The caller
        # never increments coverage before the entire protocol revalidates.
        if index>=self.saved_position:return None
        p=self.read(self.page_path(folder))
        if not p:return None
        try:
            if p['context']!=self.context(scan) or p['folder']!=str(folder):return None
            proof=p['proof']
            if len(proof['files'])>MAX_PROOFS or not proof['files']:return None
            if directory_witness(folder)!=proof['directories']:return None
            for rel,stamp in proof['files'].items():
                yield
                name=Path(rel)
                if name.is_absolute() or '..' in name.parts:return None
                path=folder/name
                if path.resolve()!=path.absolute():return None
                info=path.lstat()
                if not stat.S_ISREG(info.st_mode) or file_stamp(info)!=stamp:return None
                with path.open('rb') as stream:
                    if file_stamp(os.fstat(stream.fileno()))!=stamp:return None
                if file_stamp(path.lstat())!=stamp:return None
            if directory_witness(folder)!=proof['directories']:return None
            row=p['result']
            if row['family']!=family or row['status'] not in ('PAIRED','NO_MATCHED_PUBLICATIONS'):return None
            pairs={}
            for group,values in p['pairs']:
                key=tuple(group)
                if key in pairs:return None
                pairs[key]=[]
                for candidate,base in values:
                    label=scan.labels[(base['league'],base['season'],base['fixture_id'],base['snapshot_sha256'])]
                    if canonical(label)!=canonical(base):return None
                    pairs[key].append((candidate,label))
            row['_fixture_details']={tuple(k):v for k,v in p['details']}
            # Old counters are not fresh content validations.
            row.pop('incremental_index',None)
            row['restart_checkpoint_revalidated']=True
            return row,pairs
        except ERRORS:return None

    def status(self):
        return dict(mode='SEALED_PREFIX_METADATA_REVALIDATION',state=self.note,
                    saved_position=self.saved_position,revalidated_protocols=self.restored,
                    cold_content_audit=False)
