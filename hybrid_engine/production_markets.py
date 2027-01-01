"""Prematch market comparison only: no score input, settlement or calibration promotion."""
import html
import math
import time
from pathlib import Path
from tempfile import mkdtemp

from core.team_identity import digest
from core.league_identity import resolve_league
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

PERIODS=('FULL','1H','2H','1Q','2Q','3Q','4Q')
KINDS=('TOTAL','HOME','AWAY','HOME_HANDICAP','WINNER')
LABELS=dict(TOTAL='Toplam',HOME='Ev toplamı',AWAY='Dep toplamı',HOME_HANDICAP='Ev handikabı',WINNER='Kazanan',MARGIN='Ev farkı',WINNER_TOTAL='Sonuç + toplam')
PARTS=dict(zip(PERIODS,('Maç','İlk yarı','İkinci yarı','1. çeyrek','2. çeyrek','3. çeyrek','4. çeyrek')))


# A quote carries fixture identity only, never the analysis context. Copying the
# whole target stored the model's input receipts (input_clocks), both team dicts
# and, on the European context path, the forecast bands once per quote and twice
# per record (market_snapshot and v341_evidence.market), pushing NBA records past
# 512 KB. Explicit allowlist: a new context field can never leak into quotes.
# Provider-specific values (prices, orientation, native ids, publisher clocks)
# arrive through wrap()'s own arguments, not through the target.
QUOTE_IDENTITY_FIELDS = ('league', 'season', 'fixture_id', 'provider_fixture_ids', 'provider_fixture_id',
                         'home_team_id', 'away_team_id', 'fixture_start_utc', 'model_version', 'model_digest')


def wrap(target, source, book, kind, period, line, prices, observed, ingested, evidence, **extra):
    context={k:target[k] for k in QUOTE_IDENTITY_FIELDS if k in target}
    p=dict(context,market=kind,period=period,line=line,bookmaker=book,source_provider=source,
           observed_at_utc=observed,ingested_at_utc=ingested,prices=prices,settlement_scope='UNKNOWN',
           source_evidence_sha256=evidence,**extra)
    return dict(payload=p,sha256=digest(p))


def iddaa_quotes(record,ctx,target,now):
    from hybrid_engine.iddaa_bulletin import matching
    if (record.get('platform')!='İddaa' or record.get('league')!=resolve_league(target['league']).code or
        record.get('fixture_id')!=target['fixture_id'] or len(record.get('events',[]))!=1):
        raise ValueError('IDDAA_FIXTURE_BINDING')
    e=record['events'][0];stamp=record['observed_at_utc']
    if isinstance(ctx,dict) and ctx.get('league') in ('EUROLEAGUE','EUROCUP') and ctx.get('european_team_catalog') is None:
        # Re-check with the same verified official club catalog Bulletin.review matched with
        # (shared 240 s cache, no extra fetch). Without it, an event review accepted by
        # official alias was dropped here by exact-name comparison. Payloads use target only.
        from hybrid_engine.europe_market_identity import with_official_catalog
        ctx=with_official_catalog(ctx)
    if not matching(dict(d=e['start'],hn=e['home'],an=e['away']),ctx) or type(stamp) is not int or not 0<=now-stamp<60:
        raise ValueError('IDDAA_FIXTURE_OR_CLOCK')
    out=[]
    for o in e.get('normalized_markets',[]):
        kind='HOME_HANDICAP' if o['market']=='HANDICAP' else o['market']
        if o['period'] not in PERIODS or kind not in (*KINDS,'WINNER_TOTAL'):continue
        out.append(wrap(target,'IDDAA','İddaa',kind,o['period'],0. if kind=='WINNER' else o['line'],o['prices'],stamp,now,digest(record),
                        declared_scope='INCLUDING_OVERTIME' if o['include_overtime'] else 'REGULATION_ONLY',
                        handicap_orientation_verified=kind!='HOME_HANDICAP',native_market_id=o['native_market_id'],publisher_price_time_verified=False))
    # A European full-game handicap counts only when the bulletin's own winner price proves whose line it is.
    from hybrid_engine.handicap_orientation import verified_handicaps
    return verified_handicaps(out)


def odds_quotes(observation,target,now):
    from hybrid_engine.market_observations import validate
    p=observation['payload']
    if digest(p)!=observation['sha256']:raise ValueError('ODDS_OBSERVATION_PIN')
    validate(p)
    from hybrid_engine.market_observations import fixture_identity
    f=p['fixture'];s=p['source']
    expected=fixture_identity(dict(**{k:target[k] for k in ('league','season','fixture_id','home_team_id','away_team_id')},
                                   tipoff_utc=target['fixture_start_utc']))
    if (s['provider_id']!='THE_ODDS_API' or s['method']!='NATIVE_RETRIEVAL' or f!=expected):
        raise ValueError('ODDS_FIXTURE_BINDING')
    observed=s['captured_at_utc'];published=s['published_at_utc'];available=p['available_at_utc']
    if type(published) is not int or not 0<published<=observed<=available<=now or now-published>300:
        raise ValueError('ODDS_PUBLISHER_CLOCK')
    return [wrap(target,'THE_ODDS_API',p['bookmaker']['name'],q['market'],q['period'],q['line'],q['prices'],observed,available,observation['sha256'],
                 publisher_price_time_verified=True,
                 handicap_orientation_verified=(q['market'] == 'HOME_HANDICAP'),
                 published_at_utc=published,bookmaker_id=p['bookmaker']['id'],
                 source_receipt_sha256=s['receipt_sha256'],source_document_sha256=s['document_sha256']) for q in p['quotes']]


class ProductionMarkets:
    def __init__(self,root=None,*,provider_access=None):
        from hybrid_engine.iddaa_bulletin import Bulletin
        from hybrid_engine.provider_access import shared_provider_access
        from hybrid_engine.provider_bridge import ProviderBridge
        import os
        root=Path(root or mkdtemp(prefix='zeynal-production-market-'))
        self.bulletin=Bulletin(root/'iddaa')
        self.bridge=None
        try:
            self.bridge=ProviderBridge(provider_access or shared_provider_access(),root/'providers',extended=True)
        except (ValueError,OSError,TypeError):pass

    def collect(self,ctx,target):
        quotes=[];status={};evidence={}
        # Model/catalog identity uses EuroLeague/EuroCup; native price
        # adapters require the canonical ledger code. Only normalize at
        # this boundary; quote payloads retain exact model target identity.
        code=resolve_league(target['league']).code
        if resolve_league(ctx['league']).code!=code:
            return [],{'ALL':'MARKET_CONTEXT_LEAGUE_CONFLICT'},{}
        ctx=dict(ctx,league=code)
        deadline=target['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS
        if int(time.time())>=deadline-25:return [],{'ALL':'PREMATCH_MARKET_WINDOW_TOO_SHORT'},{}
        try:
            record=self.bulletin.review(code,ctx,return_observation=True)
            if isinstance(record,dict):
                found=iddaa_quotes(record,ctx,target,int(time.time()));quotes.extend(found)
                raw=len(record['events'][0].get('raw_markets',[]))
                evidence['IDDAA']=digest(record);status['IDDAA']=f'OBSERVED | {len(found)} eşlenen / {raw} ham barem'
            else:status['IDDAA']=str(record)[:200]
        except Exception:status['IDDAA']='SOURCE_OR_SCHEMA_UNAVAILABLE'
        if self.bridge is None:
            status['PROVIDER_BRIDGE']='CONFIGURATION_UNAVAILABLE';return quotes,status,evidence
        try:
            report=self.bridge.collect(ctx,primary_priority=False,prematch_deadline=deadline)
            if not report.get('source_pin'):
                status['PROVIDER_BRIDGE']=report.get('status','UNAVAILABLE');return quotes,status,evidence
            saved=self.bridge.read_receipt(report['source_pin'])
            if digest(saved)!=report['source_pin'] or digest({k:v for k,v in report.items() if k!='source_pin'})!=report['source_pin']:
                raise ValueError('PROVIDER_REPORT_PIN')
            if saved.get('fixture_id')!=target['fixture_id'] or saved.get('prediction_utc')!=ctx['prediction_generated_at_utc']:
                raise ValueError('PROVIDER_REPORT_FIXTURE_CLOCK')
            evidence['PROVIDER_BRIDGE']=report['source_pin']
            for provider,r in saved['providers'].items():
                status[provider]=r.get('status','UNAVAILABLE')
                accepted=0;rejected=0
                for o in r.get('observations',[]):
                    try:
                        new=odds_quotes(o,target,int(time.time()));quotes.extend(new);accepted+=len(new)
                    except (ValueError,TypeError,KeyError):rejected+=1
                if r.get('observations'):
                    status[provider+'_ADMISSION']=f'{accepted} kabul edilen barem / {rejected} reddedilen gözlem'
                if r.get('error_codes'):
                    status[provider+'_REASON']=' / '.join(str(x)[:80] for x in r['error_codes'][:5])
            # API-Basketball has no publisher clock: admit only documented, complete
            # reference offers, never call them current prices or settlement evidence.
            backup=saved['providers'].get('API_BASKETBALL',{}).get('backup_prices',{})
            if backup:status['API_BASKETBALL_BACKUP']=f"{backup.get('status')} | {len(backup.get('rows',[]))} ham fiyat"
            if backup.get('status')=='BACKUP_NATIVE_LABELS_OBSERVED_TIME_UNVERIFIED':
                from hybrid_engine.api_basketball_odds import inspect_receipt,reference_offers
                from urllib.parse import parse_qs,urlsplit
                f=self.bridge.read_receipt(backup['fixture_source_pin']);p=self.bridge.read_receipt(backup['source_pin'])
                query=parse_qs(urlsplit(f['source_url']).query);now=int(time.time())
                native=inspect_receipt(f,p,ctx,league_id=int(query['league'][0]),season=query['season'][0],game_id=backup['provider_fixture_id'],now=now)
                if native['rows']!=backup['rows']:raise ValueError('API_BACKUP_ROWS_PIN')
                for offer in reference_offers(native):
                    quotes.append(wrap(target,'API_BASKETBALL',offer['bookmaker'],offer['market'],offer['period'],offer['line'],offer['prices'],
                        native['captured_at_utc'],native['available_at_utc'],backup['source_pin'],publisher_price_time_verified=False))
        except Exception:status['PROVIDER_BRIDGE']='SOURCE_OR_SCHEMA_UNAVAILABLE'
        return quotes,status,evidence


def raw_direction(r):
    left,right=('DEP','EV') if r['market'] in ('WINNER','HOME_HANDICAP') else ('ALT','ÜST')
    return {'HOME_COVER':'EV','AWAY_COVER':'DEP','OVER':right,'UNDER':left,'EQUAL':'DENGELİ'}.get(r.get('direction'),'YOK')


def summary_lines(rows):
    # One latest observed line per designated scope, never chosen by probability.
    wanted=[('FULL',k) for k in KINDS]+[(p,'TOTAL') for p in PERIODS[1:]]
    lines=[]
    for part,kind in wanted:
        available=[r for r in rows if (r['period'],r['market'])==(part,kind) and r.get('probabilities') is not None]
        if not available:continue
        r=sorted(available,key=lambda r:(-r['observed_at_utc'],r.get('source_provider','ESPN'),r['bookmaker'],r['line']))[0]
        prob=r['probabilities'];book=html.escape(r['bookmaker'][:48])
        lines.append(f"{PARTS[part]} {LABELS[kind]} · {book} | {r['model']:+.2f} / {r['line']:+.2f} | {raw_direction(r)} %{100*max(prob['under'],prob['over']):.1f}"+(' · koşullu' if r['conditional_only'] else ''))
    return lines


def render_pages(prediction,*,generated_at=None):
    from hybrid_engine.elite_render import split_blocks
    from telegram_delivery import tsi
    rows=prediction.get('market') or [];status=prediction.get('market_sources') or {}
    header='<b>📊 MODEL / PİYASA — İLK TAHMİN KAYDI</b>\n'+('Üretim: '+tsi(generated_at)+'\n' if generated_at else '')+'Ham senaryo yüzdeleri; güven endeksi kalibre edilmedi. Eşitlik, iade kanıtı değildir. Güncel fiyat yenilemesi değildir.'
    covered={(r['period'],r['market']) for r in rows if r.get('probabilities') is not None}
    coverage=['<b>Barem kapsamı</b>']
    for part in PERIODS:
        coverage.append(PARTS[part]+': '+ ' · '.join(LABELS[k]+(' ✓' if (part,k) in covered else ' —') for k in KINDS))
    blocks=[header]
    summary=summary_lines(rows)
    if summary:blocks.append('<b>ÖZET — MODEL / BAREM / HAM YÖN</b>\nHer başlıkta son okunan bir örnek; piyasa konsensüsü veya öneri değil.\n'+'\n'.join(summary))
    blocks.append('\n'.join(coverage))
    if status:blocks.append('Kaynak durumu:\n'+'\n'.join(html.escape(str(k)+': '+str(v)[:250]) for k,v in sorted(status.items())))
    if not rows:blocks.append('Karşılaştırılabilir gözlemlenmiş barem yok; yapay barem üretilmedi.')
    for r in sorted(rows,key=lambda r:(PERIODS.index(r['period']),r['market'],r['bookmaker'],r['line'])):
        k=r['market'];probs=r.get('probabilities');source=r.get('source_provider','ESPN')
        title=html.escape(f"{source} / {r['bookmaker'][:120]} · {PARTS[r['period']]} · {LABELS[k]}")
        text=title+('\nSonuç' if k=='WINNER' else f"\nBarem {r['line']:+.2f}")
        prices=r.get('prices') or {}
        if prices:
            names=dict(over='ÜST',under='ALT',home='EV',away='DEP',draw='Eşit',home_under='EV+ALT',home_over='EV+ÜST',away_under='DEP+ALT',away_over='DEP+ÜST')
            if k in ('HOME_HANDICAP','WINNER'):names.update(over='EV',under='DEP')
            text+=' | Oran '+html.escape(' / '.join(f'{names.get(key,key)} {val:.2f}' for key,val in prices.items()))
        if probs is None:blocks.append(text+' · Uygun kapsamda model yok.');continue
        if k=='WINNER_TOTAL':
            text+=' | '+ ' · '.join(f'{name} %{100*v:.1f}' for name,v in probs.items())
        else:
            left,right=('DEP','EV') if k in ('WINNER','HOME_HANDICAP') else ('ALT','ÜST')
            direction=raw_direction(r)
            text+=f" | Model {r['model']:+.2f} | Fark {r['delta']:+.2f}\n{left} %{100*probs['under']:.1f} · Eşit %{100*probs['push']:.1f} · {right} %{100*probs['over']:.1f} | Ham yön {direction}"
        text+='\n'+('Uzatma dahil' if r['probability_scope']=='INCLUDING_OVERTIME' else 'Normal süre')
        if r['conditional_only']:text+=' · Koşullu, ödeme kapsamı doğrulanmadı'
        if source in ('IDDAA','API_BASKETBALL','ESPN'):text+=' · Fiyat yayın zamanı bilinmiyor'
        if r.get('handicap_orientation_verified') is False:text+=' · Ev baremi varsayımı'
        if r.get('observed_at_utc'):text+=' · '+tsi(r['observed_at_utc'])
        blocks.append(text)
    return split_blocks(blocks,limit=3200)


def compare_quotes(quotes,target,forecast,cutoff,full_scores=None):
    from hybrid_engine.distributions import three_way
    import numpy as np
    result=[];seen=set()
    periods={'FULL':range(4),'1H':range(2),'2H':range(2,4),**{str(i+1)+'Q':[i] for i in range(4)}}
    for wrapped in quotes:
        try:
            p=wrapped['payload'];pin=wrapped['sha256']
            if digest(p)!=pin or pin in seen:continue
            if any(p.get(k)!=target[k] for k in ('fixture_id','league','season','fixture_start_utc','home_team_id','away_team_id')):continue
            o,i=p['observed_at_utc'],p['ingested_at_utc']
            if type(o) is not int or type(i) is not int or not 0<o<=i<=cutoff<target['fixture_start_utc'] or cutoff-o>300:continue
            if p.get('source_provider')=='IDDAA' and cutoff-o>=60:continue
            if p.get('source_provider')=='API_BASKETBALL' and cutoff-o>120:continue
            if p.get('publisher_price_time_verified') is True:
                published=p['published_at_utc']
                if type(published) is not int or not 0<published<=o or cutoff-published>300:continue
            kind=p['market'];period=p.get('period','FULL');line=float(p['line'])
            if kind in periods and kind!='FULL':period,kind=kind,'TOTAL'
            if kind not in (*KINDS,'MARGIN','WINNER_TOTAL') or period not in periods or not math.isfinite(line):continue
            if kind in ('TOTAL','HOME','AWAY','WINNER_TOTAL') and line<=0:continue
            if kind=='WINNER' and line!=0:continue
            scope=p.get('settlement_scope','UNKNOWN');declared=p.get('declared_scope',scope)
            if declared not in ('UNKNOWN','REGULATION_ONLY','INCLUDING_OVERTIME'):continue
            if not isinstance(p['bookmaker'],str) or not p['bookmaker'].strip():continue
            prices=p.get('prices') or {}
            if not prices and 'decimal_over_or_home_cover' in p and 'decimal_under_or_away_cover' in p:
                prices=dict(over=p['decimal_over_or_home_cover'],under=p['decimal_under_or_away_cover'])
            if not isinstance(prices,dict) or len(prices)>4 or any(not isinstance(k,str) or len(k)>32 or type(v) not in (int,float) or not 1<v<=1001 for k,v in prices.items()):continue
            row=dict(market=kind,period=period,line=line,model=None,delta=None,probabilities=None,direction=None,
                bookmaker=p['bookmaker'],quote_sha256=pin,source_provider=p.get('source_provider','ESPN'),
                observed_at_utc=o,settlement_scope=scope,declared_scope=declared,probability_scope=None,
                conditional_only=True,handicap_orientation_verified=p.get('handicap_orientation_verified'),
                prices=prices,verified_confidence_index=None)
            if declared=='INCLUDING_OVERTIME' and (period!='FULL' or full_scores is None):
                result.append(row);seen.add(pin);continue
            scores=forecast.samples[:,list(periods[period]),:].sum(axis=1)
            means=forecast.quarter_means[list(periods[period]),:].sum(axis=0)
            probability_scope='REGULATION_ONLY'
            if declared=='INCLUDING_OVERTIME':scores=full_scores;means=scores.mean(axis=0);probability_scope='INCLUDING_OVERTIME'
            h,a=map(float,means);margin=scores[:,0]-scores[:,1];total=scores.sum(axis=1)
            if kind=='WINNER_TOTAL':
                raw={name:float(np.mean(mask)) for name,mask in [('EV+ALT',(margin>0)&(total<line)),('EV+ÜST',(margin>0)&(total>line)),('DEP+ALT',(margin<0)&(total<line)),('DEP+ÜST',(margin<0)&(total>line))]}
                raw['Diğer/eşit']=max(0.,1-sum(raw.values()));value=h+a;delta=value-line;direction=None
            else:
                vals={'HOME':scores[:,0],'AWAY':scores[:,1],'TOTAL':total,'MARGIN':margin,'WINNER':margin,'HOME_HANDICAP':margin}
                value={'HOME':h,'AWAY':a,'TOTAL':h+a,'MARGIN':h-a,'WINNER':h-a,'HOME_HANDICAP':a-h}[kind]
                raw=three_way(vals[kind],-line if kind=='HOME_HANDICAP' else line)
                delta=h-a+line if kind=='HOME_HANDICAP' else value-line
                direction=('HOME_COVER' if raw['over']>raw['under'] else 'AWAY_COVER') if kind=='HOME_HANDICAP' and raw['over']!=raw['under'] else ('OVER' if raw['over']>raw['under'] else 'UNDER') if raw['over']!=raw['under'] else 'EQUAL'
            row.update(model=value,delta=delta,probabilities=raw,direction=direction,probability_scope=probability_scope,
                       conditional_only=scope!=probability_scope or p.get('handicap_orientation_verified') is False)
            result.append(row);seen.add(pin)
        except (KeyError,ValueError,TypeError,OverflowError):continue
    return sorted(result,key=lambda x:(x['bookmaker'],x['market'],x['observed_at_utc'],x['quote_sha256']))
