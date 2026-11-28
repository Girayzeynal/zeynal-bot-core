"""Bounded read-only diagnostics for historical rotation minutes.

No prediction, source download, cache rewrite, or missing-minute imputation.
A normalized local box is not independent native source verification.
"""
import html
import json
import re
from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.player_minutes import historical_minutes
from hybrid_engine.sqlite_read_guard import error_reason

MAX_FILES=128
MAX_FILE_BYTES=4*1024*1024
MAX_TOTAL_BYTES=32*1024*1024
MAX_ROWS=40

def safe_id(value):
    return value if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',value) else '?'

def display_value(value):
    # Do not echo arbitrary long provider strings or unexpected objects.
    if value is None:return 'null'
    if type(value) in (int,float,bool):return repr(value)[:40]
    if isinstance(value,str) and len(value)<=40 and re.fullmatch(r'[0-9A-Za-z :.,+\-–—/]*',value):
        return repr(value)
    return '<'+type(value).__name__+': biçim desteklenmiyor>'

class HistoricalMinuteError(ValueError):
    def __init__(self,reason,box,player,target_id):
        super().__init__(reason)
        self.detail=dict(reason=reason,target=safe_id(target_id),
            history=safe_id(box.get('fixture_id')),team=safe_id(player.get('team_id')),
            player=safe_id(player.get('player_id')),value=display_value(player.get('minutes_display')),
            source=safe_id(box.get('source',{}).get('provider')),
            box_pin=digest(box)[:16],
            provider_event=event_id(box))

def event_id(box):
    ids=box.get('provider_fixture_ids')
    if isinstance(ids,list):
        matches=[x for x in ids if isinstance(x,str) and re.fullmatch(r'[0-9]{1,15}',x)]
        if len(matches)==1:return matches[0]
    return '?'

def detail_line(d):
    return html.escape(f"Hedef: {d['target']} | Geçmiş maç: {d['history']} | ESPN: {d['provider_event']} | Takım: {d['team']} | Oyuncu: {d['player']} | MIN: {d['value']} | {d['reason']} | Kaynak: {d['source']} | Box SHA: {d['box_pin']}",quote=False)+recovery_line(d)

def recovery_line(d):
    parts=[]
    for k,label in (('native_flags','Eski yerel kaynak'),('fresh_native_flags','Yeni kaynak')):
        if d.get(k):parts.append(label+': '+', '.join(f'{a}={b}' for a,b in d[k].items()))
    if d.get('recovery'):parts.append('Onarım: '+d['recovery'])
    if d.get('transfer_recovery'):parts.append('Transfer kanıtı: '+d['transfer_recovery'])
    return html.escape(' | '+' | '.join(parts),quote=False) if parts else ''

def scan(root):
    folder=local_path(local_path(root)/'past-boxes')
    files=sorted(folder.glob('boxes-*.json'),key=lambda p:p.name)
    # Bound work even if many duplicate snapshots exist. Partial scan is explicit.
    limited=len(files)>MAX_FILES
    files=files[:MAX_FILES]
    scanned=0;used=0;invalid=0;boxes=set();errors={}
    for path in files:
        try:
            if path.is_symlink():raise ValueError('BOX_SYMLINK')
            size=path.stat().st_size
            if size>MAX_FILE_BYTES:invalid+=1;continue
            if used+size>MAX_TOTAL_BYTES:limited=True;break
            used+=size
            doc=json.loads(path.read_bytes())
            if doc.get('format')!='HYBRID_BOX_ARCHIVE_V1' or path.name!='boxes-'+digest(doc)+'.json':
                raise ValueError('BOX_ARCHIVE_PIN')
            scanned+=1
            for box in doc['games']:
                if box.get('league')!='NBA' or box.get('regulation_eligible') is not True:continue
                if digest(box['source'])!=box['source_digest']:raise ValueError('BOX_SOURCE_PIN')
                pin=digest(box)
                if pin in boxes:continue
                boxes.add(pin)
                for p in box['players']:
                    try:historical_minutes(p)
                    except (ValueError,TypeError) as exc:
                        d=HistoricalMinuteError(error_reason(exc),box,p,'?').detail
                        k=(d['history'],d['team'],d['player'],d['value'],d['reason'])
                        errors.setdefault(k,d)
        except (ValueError,KeyError,TypeError,OSError,AttributeError):invalid+=1
    return dict(files=scanned,boxes=len(boxes),invalid=invalid,limited=limited,
        total_errors=len(errors),details=list(errors.values())[:MAX_ROWS])

def render(root):
    r=scan(root)
    lines=['GEÇMİŞ OYUNCU DAKİKA DENETİMİ — SALT OKUNUR',
        f"Okunan arşiv: {r['files']} | Benzersiz geçmiş box: {r['boxes']} | Geçersiz arşiv: {r['invalid']}",
        f"Benzersiz geçersiz dakika gözlemi: {r['total_errors']}",
        'Kapsam: yerel normal süre box kayıtları; kaynak verisi veya skor değiştirilmedi.']
    if r['limited']:lines.append('Tarama sınırı nedeniyle sonuç kısmi; tüm arşiv doğrulandı denemez.')
    if not r['files']:lines.append('Okunabilir geçmiş box arşivi bulunamadı.')
    for d in r['details']:lines.append(detail_line(d))
    if r['total_errors']>len(r['details']):lines.append(f"{r['total_errors']-len(r['details'])} ek gözlem gösterim sınırı dışında.")
    # The original invalid row remains visible; reviewed exclusion is a
    # separate immutable record, not a correction to the raw archive.
    folder=local_path(root)
    paths=sorted(folder.glob('transfer-recovery-*.json'))
    lines.append('TRANSFER KANITIYLA AYRI ONARIM KAYITLARI')
    lines.append('Kapsam: resmî açık kaynak incelemesi; bağımsız canlı HTTP doğrulaması değildir.')
    valid=0
    for path in paths[:40]:
        try:
            if path.is_symlink() or path.stat().st_size>MAX_FILE_BYTES:continue
            w=json.loads(path.read_bytes());p=w['payload'];pin=digest(p)
            if w['sha256']!=pin or path.name!='transfer-recovery-'+pin+'.json':continue
            e=p['reviewed_transfer_exclusion'];ev=e['evidence']
            if e['evidence_sha256']!=digest(ev) or e['kind']!='EXCLUDED_WRONG_TEAM_ROW_NOT_IMPUTED':continue
            if any(v['team_id']==e['excluded_team_id'] and v['player_id']==e['excluded_player_id'] for v in p['players']):continue
            valid+=1
            lines.append(html.escape(f"ESPN {ev['provider_event']} | {ev['player_name']} | eski takım {ev['old_team_id']} | yeni takım {ev['new_team_id']} | yanlış takım satırı dışlandı | SHA {pin[:16]}",quote=False))
        except (OSError,ValueError,KeyError,TypeError,AttributeError):continue
    lines.append(f"Yerel onarım kaydı: {valid} | Bu sayı tamamlanmış hedef tahmin sayısı değildir.")
    if len(paths)>40:lines.append('Onarım gösterimi kısmi.')
    return lines
