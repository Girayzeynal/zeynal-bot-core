"""Indexed, read-only view of an existing current-assessment protocol.

Do not change the hash-pinned producer just to repair the Telegram reader.
Reuse exactly its registry, policy validation and joint-path verification.
"""
from core.team_identity import digest
from hybrid_engine.assessment_selection import UNBOUND
from hybrid_engine.current_assessment import CurrentAssessments


class IndexedMarketReader(CurrentAssessments):
    def __init__(self, existing, reference=UNBOUND):
        self.root=existing.root
        self.registry=existing.registry
        self.worker=existing.worker
        self.study=existing.study
        self.last_report=None
        self.reference=reference

    def latest(self, context):
        if self.reference is UNBOUND:
            return self.latest_display(context)
        if self.reference is None:
            return None
        plan=self.plan()
        version=self.reference.version
        protocol, _, slot=version.partition(':')
        if protocol!=plan['sha256'] or not slot.isascii() or not slot.isdigit():
            raise ValueError('CURRENT_MARKET_ASSESSMENT_PROTOCOL_MISMATCH')
        row=self.registry.for_version(context['fixture_id'],version)
        if not row or digest(row['payload'])!=self.reference.sha256:
            raise ValueError('CURRENT_MARKET_ASSESSMENT_REFERENCE_MISMATCH')
        record=row['payload']
        self._verify_context_pin(context,record)
        self.registry.validate_assets(record)
        return record

    def bound_market_context(self, context, reference):
        return IndexedMarketReader(self, reference).available_market_context(context)


def review_saved_nba_source(bridge, pin, snapshot, reference, cancel):
    """Evaluate existing native receipts against the selected fallback model."""
    from hybrid_engine.provider_bridge import nba_provider_panel
    report=bridge.read_receipt(pin)
    if (digest(report)!=pin or report.get('format')!='ISOLATED_PROVIDER_REVIEW_V1'
            or report.get('fixture_id')!=snapshot['fixture_id']
            or report.get('prediction_utc')!=snapshot['prediction_generated_at_utc']):
        raise ValueError('CURRENT_MARKET_SAVED_SOURCE_BINDING')
    return nba_provider_panel(snapshot,None,bridge,structured=True,source_report=report,
                              cancel=cancel,assessment_reference=reference)


def iddaa_handicap_reference(offer, margin):
    """Conditional reading of two exact Iddaa native handicap schemas.

    General public rule is home adjustment; native program exceptions and
    settlement remain unverified. No calibrated or contract decision.
    """
    import math
    import numpy as np
    from hybrid_engine.market_direction_ui import number
    scope=(offer.get('native_type'),offer.get('native_subtype'),offer.get('period'),offer.get('include_overtime'))
    if scope not in ((2,113,'FULL',True),(2,115,'1H',False)) or offer.get('market')!='HANDICAP':return ''
    if type(offer.get('include_overtime')) is not bool or set(offer.get('prices',{}))!={'home','away'}:return ''
    line=offer.get('line')
    if type(line) not in (int,float) or not math.isfinite(line) or abs(line)>=1000 or abs(line)%1!=.5:return ''
    v=np.asarray(margin,dtype=float)
    if v.ndim!=1 or not v.size or not np.isfinite(v).all():return ''
    mean=float(v.mean());adjusted=v+line;gap=mean+line
    side='EV' if gap>0 else 'DEP' if gap<0 else 'EŞİT'
    title='Uzatma dahil' if scope[-1] else 'İlk yarı · Normal süre'
    return (title+' · Ev handikabı varsayımı (İddaa genel kuralı; barem tarafı teyitsiz)'
            +'\nModel ev farkı '+number(mean,2)+' | Ev baremi '+number(line,2)+' | Düzeltilmiş fark '+number(gap,2)+' | Koşullu yön: '+side
            +'\nHam senaryo: EV %'+number(100*float((adjusted>0).mean()),2)+' · DEP %'+number(100*float((adjusted<0).mean()),2)
            +' · Eşit %'+number(100*float((adjusted==0).mean()),2))


def iddaa_distribution_reference(distribution, offer, *, regulation_label='Normal süre'):
    """Read the selected model's existing joint paths; no fitting or settlement claim."""
    import math
    import numpy as np
    from hybrid_engine.data import Abstain
    from hybrid_engine.market_direction_ui import number
    kind,part,ot=offer['market'],offer['period'],offer['include_overtime']
    if kind=='HANDICAP':
        if type(ot) is not bool or (part,ot) not in (('FULL',True),('1H',False)):return ''
        try:margin=distribution.values(part,'HOME_HANDICAP',include_overtime=ot)
        except Abstain:return ''
        return iddaa_handicap_reference(offer,margin)
    if type(ot) is not bool or kind not in ('TOTAL','HOME','AWAY','WINNER','WINNER_TOTAL'):
        return ''
    scope='Uzatma dahil' if ot else regulation_label
    line=offer['line']
    if kind!='WINNER' and (type(line) not in (int,float) or not math.isfinite(line)):
        return ''
    try:
        if kind=='WINNER_TOTAL':
            margin=distribution.values(part,'WINNER',include_overtime=ot)
            total=distribution.values(part,'TOTAL',include_overtime=ot)
            masks=[('EV+ALT',(margin>0)&(total<line)),('EV+ÜST',(margin>0)&(total>line)),
                   ('DEP+ALT',(margin<0)&(total<line)),('DEP+ÜST',(margin<0)&(total>line))]
            counts=[(label,int(np.count_nonzero(mask))) for label,mask in masks]
            n=len(total)
            return (scope+' · Ham ortak senaryo: '+' / '.join(label+' %'+number(100*k/n,2) for label,k in counts)
                    +' · Diğer/eşit %'+number(100*(n-sum(k for _,k in counts))/n,2))
        v=distribution.values(part,kind,include_overtime=ot)
    except Abstain:
        return ''
    mean=float(v.mean())
    threshold=0 if kind=='WINNER' else line
    gap=mean-threshold
    a,b,c=(100*float(np.mean(x)) for x in (v<threshold,v==threshold,v>threshold))
    if kind=='WINNER':
        left,right='DEP','EV'
        text=scope+' · Model ev farkı '+number(mean,2)
    else:
        left,right='ALT','ÜST'
        side=right if gap>0 else left if gap<0 else 'EŞİT'
        text=scope+' · Model '+number(mean,2)+' | Barem '+number(line,2)+' | Fark '+number(gap,2)+' | '+side
    return text+'\nHam simülasyon: '+left+' %'+number(a,2)+' · Eşit %'+number(b,2)+' · '+right+' %'+number(c,2)


def bound_iddaa_assessment_pages(reader, context, reference, observation, *, model_expiry):
    """Same immutable candidate across NBA, EuroLeague and EuroCup price callbacks."""
    import time
    from hybrid_engine.iddaa_bulletin import matching,fixture_pages
    from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
    if reference is None or not isinstance(observation,dict):return None
    now=int(time.time())
    stamp=observation.get('observed_at_utc')
    tip=context['fixture_start_utc']
    if (observation.get('platform')!='İddaa' or observation.get('league')!=context['league'].upper()
            or observation.get('fixture_id')!=context['fixture_id'] or type(stamp) is not int
            or not 0<=now-stamp<60 or type(model_expiry) is not int):return None
    expiry=min(model_expiry,stamp+60,tip-PREMATCH_MINIMUM_LEAD_SECONDS)
    if now>=expiry:return None
    events=observation.get('events')
    if not isinstance(events,list) or len(events)!=1:return None
    event=events[0]
    if not matching(dict(d=event['start'],hn=event['home'],an=event['away']),context):return None
    bound=reader.bound_market_context(context,reference)
    if bound is None:return None
    snap,distribution=bound
    if snap.get('current_assessment_sha256')!=reference.sha256:return None
    pages=fixture_pages(observation,comparison=lambda offer:iddaa_distribution_reference(distribution,offer))
    if not pages or int(time.time())>=expiry:return None
    header='Seçili model: '+reference.sha256[:16]+' · Ham simülasyon; güven endeksi kalibre edilmedi.\n'
    return [header+page for page in pages],expiry
