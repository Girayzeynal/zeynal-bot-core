"""Single bounded data agent, archive acceptance stage only.

No provider traffic, no forecast generation, no mutations of existing ledgers.
Every observation is classified as observed, missing, invalid or not assessed.
A source receipt hash is not proof of medical truth or independent confirmation.
"""
import asyncio
from collections import Counter
from pathlib import Path
import sqlite3
import time

from core.team_identity import digest
from hybrid_engine.prediction_audit import Assets
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from hybrid_engine.player_inputs import load_snapshot
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS as LEAD

VERSION='ZEYNAL_DATA_AGENT_ARCHIVE_V1'
LEAGUES=('NBA','EUROLEAGUE','EUROCUP')
BATCH=8
REVIEW_SECONDS=1800
ERRORS=(ValueError,KeyError,TypeError,OSError,sqlite3.Error,RuntimeError,OverflowError,AttributeError)
FIELDS=('fixture','team_history','raw_source','source_clock','box_stats','injuries','lineups',
        'rotation','player_impact','pace','coach','market','market_scope','overtime','results')
UNKNOWN='NOT_ASSESSED'
GAP='MISSING_OR_UNVERIFIED'
OBS='ARCHIVED_OBSERVATION'
BAD='INVALID'
# Observation is deliberately weaker than completeness or independent verification.



def clock_ok(observed,ingested,cutoff):
    return all(type(x) is int for x in (observed,ingested,cutoff)) and 0<observed<=ingested<=cutoff


def source_audit(snapshot,assets):
    refs=snapshot.get('source_assets') or []
    generated=snapshot.get('prediction_generated_at_utc')
    pins=snapshot.get('input_clocks') or []
    result=dict(expected=len(refs),matched=0,invalid=0,missing=0,
                pin_count=len(pins),pin_matches=0,late=0,unique_sources=0)
    keys=set()
    publication=snapshot.get('publication_input_clocks') or []
    feature=snapshot.get('feature_input_clocks') or []
    def key(p):return (p.get('source_url',p.get('url')),p.get('document_sha256'),p.get('observed_at_utc'),p.get('ingested_at_utc'))
    pubkeys={key(p) for p in publication}-{key(p) for p in feature}
    for ref in refs:
        try:
            r=assets.read(ref)
            if (r.get('status')!='DOCUMENT_RECEIVED' or r.get('http_status')!=200
                or r.get('provider') not in ('ESPN','EUROLEAGUE_LIVE')
                or not isinstance(r.get('source_url'),str)
                or digest(r['document'])!=r.get('document_sha256')):
                result['invalid']+=1;continue
            cutoff=snapshot.get('created_at_utc') if key(r) in pubkeys else generated
            if not clock_ok(r.get('observed_at_utc'),r.get('ingested_at_utc'),cutoff):
                result['late']+=1;continue
            result['matched']+=1
            keys.add((r['source_url'],r['document_sha256'],r['observed_at_utc'],r['ingested_at_utc']))
        except FileNotFoundError:result['missing']+=1
        except ERRORS:result['invalid']+=1
    result['unique_sources']=len(keys)
    for pin in pins:
        if (pin.get('source_url',pin.get('url')),pin.get('document_sha256'),
                pin.get('observed_at_utc'),pin.get('ingested_at_utc')) in keys:
            result['pin_matches']+=1
    return result


def inspect_snapshot(row,snapshot,assets):
    flags=dict.fromkeys(FIELDS,UNKNOWN)
    generated=snapshot.get('prediction_generated_at_utc')
    tip=row['fixture_start_utc']
    if (snapshot['fixture_id']!=row['fixture_id'] or snapshot['league']!=row['league']
        or snapshot['model_digest']!=row['model_digest'] or digest(snapshot)!=row['snapshot_sha256']):
        raise ValueError('AGENT_SNAPSHOT_IDENTITY')
    flags['fixture']=OBS
    pins=snapshot.get('input_clocks') or []
    if not pins:flags['source_clock']=GAP
    else:
        feature=snapshot.get('feature_input_clocks')
        publication=snapshot.get('publication_input_clocks')
        if feature is None and publication is None:
            ordered=all(clock_ok(p.get('observed_at_utc'),p.get('ingested_at_utc'),generated) for p in pins)
        elif isinstance(feature,list) and isinstance(publication,list):
            ordered=(bool(feature) and {digest(p) for p in pins}=={digest(p) for p in feature+publication}
                and digest(feature)==snapshot.get('feature_source_digest')
                and digest(publication)==snapshot.get('publication_source_digest')
                and all(clock_ok(p.get('observed_at_utc'),p.get('ingested_at_utc'),generated) for p in feature)
                and all(clock_ok(p.get('observed_at_utc'),p.get('ingested_at_utc'),row['first_archived_at_utc']) for p in publication))
        else:ordered=False
        flags['source_clock']=OBS if (clock_ok(generated,row['first_archived_at_utc'],tip-LEAD-1)
            and ordered and digest(pins)==snapshot.get('source_digest')) else BAD
    audit=source_audit(snapshot,assets)
    # V5 legacy snapshots combine feature pins and the subsequent identity
    # recheck. A late pin is not by itself proof of model data leakage.
    # Preserve the strict clock flag; explain the distinct causes.
    archived=row['first_archived_at_utc']
    audit['clock_records_with_pins']=int(bool(pins))
    audit['clock_late_publication_records']=int(bool(pins) and not clock_ok(generated,archived,tip-LEAD-1))
    audit['clock_digest_mismatch_records']=int(bool(pins) and digest(pins)!=snapshot.get('source_digest'))
    audit['clock_invalid_order_or_post_archive_pins']=sum(not clock_ok(p.get('observed_at_utc'),p.get('ingested_at_utc'),archived) for p in pins)
    audit['clock_post_generation_prearchive_pins']=sum(clock_ok(p.get('observed_at_utc'),p.get('ingested_at_utc'),archived)
        and type(generated) is int and p['ingested_at_utc']>generated for p in (snapshot.get('feature_input_clocks') if isinstance(snapshot.get('feature_input_clocks'),list) else pins))
    if audit['invalid'] or audit['late']:flags['raw_source']=BAD
    elif not audit['expected'] or audit['missing'] or not pins or audit['pin_matches']!=len(pins):
        flags['raw_source']=GAP
    else:flags['raw_source']=OBS
    history=snapshot.get('history') or {}
    if all(type(history.get(s,{}).get('n_games')) is int and history[s]['n_games']>=6 for s in ('home','away')):
        flags['team_history']=OBS
    else:flags['team_history']=GAP
    p=snapshot.get('prediction') or {};c=p.get('components') or {}
    missing=set(snapshot.get('missing_data') or p.get('missing_data') or ())
    # These are coverage checks only; no claim that archived model output is true.
    for key,exists in (
        ('box_stats',type(c.get('box_rows_accepted')) is int and c['box_rows_accepted']>0),
        ('player_impact',bool((c.get('player') or {}).get('active_for_primary_score'))),
        ('rotation',bool((c.get('player') or {}).get('rotation_input_kind'))),
        ('pace',bool((c.get('possession') or {}).get('active_for_primary_score'))),
        ('market',bool(p.get('market_quote_evidence'))),
        ('overtime',(p.get('overtime') or {}).get('status') in ('EMPIRICAL_OT_NOT_CALIBRATED','RATE_OT_NOT_CALIBRATED'))):
        flags[key]=GAP if key in missing else OBS if exists else UNKNOWN
    for key in ('injuries','lineups','coach'):
        if key in missing:flags[key]=GAP
    if 'verified_pace' in missing:flags['pace']=GAP
    if 'unconditional_player_minutes' in missing:flags['rotation']=GAP
    if flags['market']==OBS:flags['market_scope']=GAP # quote existence is not settlement proof
    flags['results']=OBS if row.get('actual') is not None else GAP
    return dict(fields=flags,source_audit=audit)


class DataAgent:
    def __init__(self,paths):
        self.paths=tuple(dict.fromkeys(Path(p) for p in paths))
        self.lock=asyncio.Lock()
        self.queue=[];self.index=0;self.started=0;self.finished=None
        self.totals=Counter();self.source_counts=Counter();self.archive_health=[]
        self.by_archive={};self.failures=Counter();self.unique=set();self.settled=set()
        self.archive_stamp=None

    def fingerprint(self):
        entries=[]
        for path in self.paths:
            for f in (path,Path(str(path)+'-wal')):
                try:
                    st=f.stat();entries.append((st.st_ino,st.st_size,st.st_mtime_ns))
                except FileNotFoundError:entries.append(None)
        return tuple(entries)

    def prepare(self,now):
        self.archive_stamp=self.fingerprint()
        self.queue=[];self.index=0;self.started=now;self.finished=None
        self.totals=Counter();self.source_counts=Counter();self.archive_health=[]
        self.by_archive={};self.failures=Counter();self.unique=set();self.settled=set()
        for index,path in enumerate(self.paths,1):
            for league in LEAGUES:
                try:
                    report=RuntimeLedgerReports(path).read(league,summarize=False)
                    state=report.get('status','UNKNOWN')
                    self.archive_health.append((index,league,state))
                    if state!='VERIFIED_LIVE_REPORT':continue
                    for row in report['forecasts']:
                        self.queue.append((index,path,row))
                        key=(league,row['fixture_id'])
                        self.unique.add(key)
                        if row.get('actual') is not None:self.settled.add(key)
                except ERRORS as exc:
                    self.archive_health.append((index,league,'READ_FAILED'))
                    self.failures[type(exc).__name__]+=1
        self.queue.sort(key=lambda x:(x[0],x[2]['league'],x[2]['fixture_start_utc'],x[2]['model_digest']))

    def step(self,now):
        if not self.started or (self.finished is not None and now-self.finished>=REVIEW_SECONDS and (self.failures or self.fingerprint()!=self.archive_stamp)):
            self.prepare(now)
        if self.finished is not None:return
        for index,path,row in self.queue[self.index:self.index+BATCH]:
            bucket=self.by_archive.setdefault((index,row['league']),Counter())
            try:
                snap=load_snapshot(path,row['fixture_id'],verified_row=row)
                result=inspect_snapshot(row,snap,Assets(path.parent/'assets'))
                for key,value in result['fields'].items():
                    self.totals[(row['league'],key,value)]+=1
                    bucket[(key,value)]+=1
                self.source_counts.update(result['source_audit'])
            except ERRORS as exc:
                self.failures[type(exc).__name__]+=1
                for field in FIELDS:
                    self.totals[(row['league'],field,UNKNOWN)]+=1
                    bucket[(field,UNKNOWN)]+=1
            self.index+=1
        if self.index>=len(self.queue):self.finished=int(time.time())

    def render(self):
        from telegram_delivery import tsi
        lines=['ZEYNAL | MERKEZİ VERİ AJANI V1',
               'İZOLE ARŞİV • salt okunur • canlı sorgu 0 • tahmin değişmedi',
               f"Durum: {'ARCHIVE_SCAN_COMPLETE' if self.finished is not None else 'ARCHIVE_SCAN_IN_PROGRESS' if self.started else 'NOT_STARTED'}",
               f"İncelenen kayıt {self.index}/{len(self.queue)} | benzersiz maç {len(self.unique)} | sonuçlu {len(self.settled)}"]
        if self.started:lines.append('Başlangıç '+tsi(self.started))
        if self.finished is not None:lines.append('Tamamlanma '+tsi(self.finished))
        for i,league,state in self.archive_health:
            lines.append(f"Arşiv {i} · {league}: {state}")
        for (i,league),counts in sorted(self.by_archive.items()):
            lines.append(f"Arşiv {i} | {league} | Gözlem / Eksik / Hatalı / İncelenemedi")
            for field in FIELDS:
                lines.append(field+' '+ ' / '.join(str(counts[(field,k)]) for k in (OBS,GAP,BAD,UNKNOWN)))
        s=self.source_counts
        lines.append(f"Ham kaynak referansı {s['expected']} | hash+saat eşleşen {s['matched']} | eksik {s['missing']} | hatalı {s['invalid']} | geç {s['late']}")
        lines.append(f"Girdi pin eşleşmesi {s['pin_matches']}/{s['pin_count']} | kayıt denetim hatası {sum(self.failures.values())}")
        lines.append(f"Saat ayrımı: son 5 dk/geçersiz yayın saati {s['clock_late_publication_records']} kayıt | kaynak pin özeti uyuşmazlığı {s['clock_digest_mismatch_records']} kayıt")
        lines.append(f"Bozuk sıra veya arşiv sonrası {s['clock_invalid_order_or_post_archive_pins']} pin | skor kesimi sonrası, arşiv öncesi {s['clock_post_generation_prearchive_pins']} pin")
        lines.append('Eski V5 pinleri ayrı değil; yeni kayıtlarda model ve yayın pinleri ayrı denetlenir. Eski kesim sonrası pin tek başına veri sızıntısı kanıtı değildir.')
        lines.append('Gözlem ≠ bağımsız kaynak onayı. Tamamlanan tarama ≠ eksiksiz veri.')
        lines.append('Arşiv değişmediyse ve hata yoksa tarama tekrarlanmaz. Canlı kaynak durumu ayrı gösterilir.')
        return lines


async def run(app):
    agent=app.bot_data['data_agent']
    while True:
        async with agent.lock:
            try:await asyncio.to_thread(agent.step,int(time.time()))
            except ERRORS as exc:agent.failures[type(exc).__name__]+=1
        await asyncio.sleep(30 if agent.finished is None else 300)


async def command(update,context):
    from hybrid_engine.elite_render import split_blocks
    agent=context.application.bot_data.get('data_agent')
    if agent is None:
        await update.effective_message.reply_text('Veri ajanı bu çalışma ortamında yapılandırılmadı.');return
    async with agent.lock:
        lines=agent.render()
    live=context.application.bot_data.get('live_data_agent')
    if live is not None:lines.extend(live.render())
    for part in split_blocks(lines,limit=3200):
        await update.effective_message.reply_text(part,disable_web_page_preview=True)
