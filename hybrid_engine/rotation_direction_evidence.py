"""Immutable rotation-specific point-direction observations.

Reuse native provider documents, not legacy V1/V3 model directions.
No network, odds recommendation, probability or coefficient mutation.
Only independently configured settlement rules and matching samples admit a result.
"""
import time
from collections import Counter,defaultdict
from pathlib import Path
import math
from core.team_identity import digest
from hybrid_engine.data import local_path
from hybrid_engine.rotation_periods import read
from hybrid_engine.rotation_report import actual_periods
from hybrid_engine.provider_bridge import ProviderBridge,odds_observations
from hybrid_engine.current_market_review import admit_odds,fixture_journal_directory
from hybrid_engine.provider_identity import archived_price_clock
from hybrid_engine.decision_layer import RuleEvidence,settled_value,POLICY
from hybrid_engine.rotation_direction_policy import action
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS
from hybrid_engine.boxes import publish_json
from hybrid_engine.sqlite_read_guard import error_reason

VERSION='ROTATION_POINT_DIRECTION_V1'
PREFIX='rotation-direction-'
MAX_FILES=512
AXIS={'TOTAL':'total','HOME':'home','AWAY':'away','HOME_HANDICAP':'margin','WINNER':'margin'}
VERIFIED_DIRECTIONS={'VERIFIED_REGULATION_POINT_DIRECTION','VERIFIED_OVERTIME_POINT_DIRECTION'}

def direction(mean,line,market):
    if market not in AXIS or not math.isfinite(mean) or not math.isfinite(line):
        raise ValueError('ROTATION_DIRECTION_VALUE')
    boundary=-line if market=='HOME_HANDICAP' else line
    return 'over' if mean>boundary else 'under' if mean<boundary else 'none'

def build(raw,snapshot,bridge,discovery_pin,detail_pin,decision,*,presentation=False,folder=None,
          distribution=None,prices_by_quote=None):
    g,mtime,pin,p,row=raw
    if (type(decision) is not int or not g<=mtime<=decision<row['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS
        or p['original_snapshot_sha256']!=digest(snapshot) or row['snapshot_sha256']!=digest(snapshot)
        or row['fixture_id']!=snapshot['fixture_id'] or p['fixture_start_utc']!=snapshot['fixture_start_utc']
        or decision>=p.get('rotation_valid_until_utc',row['fixture_start_utc'])
        or p['calibrated'] or p['forecast_changed'] or p['production_enabled']):
        raise ValueError('ROTATION_DIRECTION_RAW_BINDING')
    discovery=bridge.read_receipt(discovery_pin);detail=bridge.read_receipt(detail_pin)
    if digest(discovery)!=discovery_pin or digest(detail)!=detail_pin:raise ValueError('ROTATION_DIRECTION_SOURCE_PIN')
    with archived_price_clock(decision):
        observations,_=odds_observations(detail,snapshot,discovery=discovery)
        rules=bridge.rule_book.rules(decision)
        rows=[];seen=set();deadline=row['fixture_start_utc']
        overtime_replayed=distribution is not None
        for obs in observations:
            source=obs['payload']['source'];binding=source['event_clock_binding']
            cutoff=binding['payload']['prematch_deadline_utc'];deadline=min(deadline,cutoff)
            stamps=(source['published_at_utc'],source['captured_at_utc'],obs['payload']['available_at_utc'],decision)
            if (digest(binding['payload'])!=binding['sha256'] or not all(type(v) is int for v in stamps)
                or not 0<stamps[0]<=stamps[1]<=stamps[2]<=stamps[3]<cutoff-PREMATCH_MINIMUM_LEAD_SECONDS
                or decision-stamps[0]>POLICY['quote_max_age_seconds'] or decision-stamps[1]>POLICY['quote_max_age_seconds']):continue
            for q in admit_odds(obs,snapshot,discovery,detail):
                v=q.payload;k=(v['bookmaker_id'],v['period'],v['market'],v['line'])
                if k in seen:continue
                seen.add(k)
                if v['market'] not in AXIS or v['period'] not in p['simulation']['markets'] or not float(2*v['line']).is_integer():continue
                if set(v['prices'])!={'under','over'}:continue
                mean=p['simulation']['markets'][v['period']][AXIS[v['market']]]['mean']
                side=direction(mean,v['line'],v['market'])
                rule=rules.get((v['bookmaker_id'],row['league'],v['period'],v['market']))
                reason='SETTLEMENT_RULE_UNVERIFIED';rule_pin=None;contract={}
                if isinstance(rule,RuleEvidence):
                    rp=rule.payload;RuleEvidence.validate(rp)
                    if (digest(rp)!=rule.sha256 or
                        (rp['bookmaker_id'],rp['league'],rp['period'],rp['market'])!=(v['bookmaker_id'],row['league'],v['period'],v['market'])
                        or not 0<rp['observed_at_utc']<=rp['ingested_at_utc']<=decision
                        or rp['effective_from_utc']>decision or rp['effective_until_utc'] is not None and decision>=rp['effective_until_utc']):
                        raise ValueError('ROTATION_DIRECTION_RULE_PIN')
                    rule_pin=rule.sha256
                    if not rp['include_overtime']:
                        reason='NO_DISTINCT_POINT_DIRECTION' if side=='none' else 'VERIFIED_REGULATION_POINT_DIRECTION'
                    else:
                        reason='OVERTIME_MODEL_UNAVAILABLE'
                        evidence=p.get('overtime_research')
                        if folder is not None and evidence and v['period']=='FULL':
                            if not overtime_replayed:
                                overtime_replayed=True
                                try:
                                    from hybrid_engine.rotation_joint import RotationMarketPaths
                                    from hybrid_engine.rotation_premium import replay_paths,replay_full_with_overtime
                                    paths=replay_paths(folder,raw)
                                    distribution=RotationMarketPaths(paths,replay_full_with_overtime(raw,snapshot,paths))
                                except (ValueError,KeyError,TypeError,OSError):
                                    distribution=None
                            if distribution is not None and distribution.full_scores is not None:
                                values=distribution.values('FULL',v['market'],include_overtime=True)
                                mean=float(values.mean());side=direction(mean,v['line'],v['market'])
                                boundary=-v['line'] if v['market']=='HOME_HANDICAP' else v['line']
                                contract=dict(overtime_sample_sha256=evidence['overtime_sample_sha256'],
                                    raw_contract_probabilities=dict(under=float((values<boundary).mean()),
                                        push=float((values==boundary).mean()),over=float((values>boundary).mean())))
                                reason='NO_DISTINCT_POINT_DIRECTION' if side=='none' else 'VERIFIED_OVERTIME_POINT_DIRECTION'
                rows.append(dict(bookmaker_id=v['bookmaker_id'],period=v['period'],market=v['market'],line=v['line'],
                    quote_sha256=q.sha256,observation_sha256=obs['sha256'],rule_sha256=rule_pin,
                    point_mean=mean,point_direction=side,status=reason,**contract))
                if prices_by_quote is not None:prices_by_quote[q.sha256]=dict(v['prices'])
                if presentation:
                    rows[-1].update(bookmaker_name=obs['payload']['bookmaker']['name'],
                        published_at_utc=stamps[0],captured_at_utc=stamps[1],prices=dict(v['prices']),
                        valid_until_utc=min(p.get('rotation_valid_until_utc',deadline),cutoff-PREMATCH_MINIMUM_LEAD_SECONDS,
                            stamps[0]+POLICY['quote_max_age_seconds'],stamps[1]+POLICY['quote_max_age_seconds']))
    if not rows:raise ValueError('ROTATION_DIRECTION_NO_FRESH_NATIVE_QUOTES')
    return dict(format=VERSION,fixture_id=row['fixture_id'],season=row['season'],raw_receipt_sha256=pin,
        original_snapshot_sha256=digest(snapshot),raw_generated_at_utc=g,decision_utc=decision,
        deadline_utc=deadline,discovery_pin=discovery_pin,detail_pin=detail_pin,rows=rows,
        calibrated=False,forecast_changed=False,production_enabled=False)

def source_pairs(root,snapshot,now):
    # Existing market journals are locators only. Native documents are replayed.
    from hybrid_engine.market_direction_results import read_wrapper
    journal=root/'current-market-reviews'
    segment=fixture_journal_directory(journal,snapshot['league'],snapshot['fixture_id'])
    paths=list(journal.glob('review-*.json'))+list(segment.glob('review-*.json'))
    if len(paths)>1024:raise ValueError('ROTATION_DIRECTION_LOCATOR_BUDGET')
    found=set()
    for path in paths:
        try:
            if path.stat().st_mtime<now-600:continue
            w=read_wrapper(path);p=w['payload']
            native=p['native_price_context']
            if digest(native)!=digest(snapshot):continue
            for r in p['reviews']:
                s=r['source'];cp=s['event_clock_binding']['payload']
                if s['provider_id']=='THE_ODDS_API' and 0<=now-s['captured_at_utc']<=POLICY['quote_max_age_seconds']:
                    found.add((s['captured_at_utc'],cp['discovery_receipt_sha256'],s['receipt_sha256']))
        except (ValueError,KeyError,TypeError,OSError,AttributeError):continue
    return sorted(found,reverse=True)

def display_rows(folder,raw,snapshot,bridge,*,native_pins=None,distribution=None):
    """Re-admit native price receipts for this rotation, never legacy model directions.
    Presentation-only metadata is not part of archived decision digests.
    """
    folder=local_path(folder);now=int(time.time());out={}
    if now>=snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:return []
    # Direct receipt handoff is preferred over a journal produced by another model.
    pairs=[]
    if isinstance(native_pins,(list,tuple)) and len(native_pins)==2 and all(isinstance(v,str) for v in native_pins):
        pairs.append(tuple(native_pins))
    try:
        pairs.extend((d,s) for _,d,s in source_pairs(folder.parent,snapshot,now)[:4])
    except (ValueError,KeyError,TypeError,OSError):
        pass
    for d,s in dict.fromkeys(pairs):
        try:p=build(raw,snapshot,bridge,d,s,now,presentation=True,folder=folder,distribution=distribution)
        except (ValueError,KeyError,TypeError,OSError):continue
        for v in p['rows']:
            if now>=v['valid_until_utc']:continue
            key=(v['period'],v['market'],v['bookmaker_id'],v['line'])
            old=out.get(key)
            if old is None or (v['published_at_utc'],v['captured_at_utc'])>(old['published_at_utc'],old['captured_at_utc']):
                out[key]=v
    return list(out.values())


def capture(folder,raw,snapshot,bridge,*,native_pins=None,require_verified=False,distribution=None,accepted_scopes=None):
    folder=local_path(folder);now=int(time.time())
    if raw[4]['actual'] is not None or now>=raw[4]['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS:return 'HOLD_CLOSED'
    # One immutable observation per raw forecast + source pair + rule state.
    # Existing decisions remain available for first-decision audit.
    pairs=[]
    if isinstance(native_pins,(list,tuple)) and len(native_pins)==2 and all(isinstance(v,str) for v in native_pins):
        pairs.append(tuple(native_pins))
    try:pairs.extend((d,s) for _,d,s in source_pairs(folder.parent,snapshot,now))
    except (ValueError,KeyError,TypeError,OSError):pass
    for d,s in dict.fromkeys(pairs):
        try:p=build(raw,snapshot,bridge,d,s,now,folder=folder,distribution=distribution)
        except (ValueError,KeyError,TypeError,OSError):continue
        scopes={(r['bookmaker_id'],r['market']) for r in p['rows'] if r['period']=='FULL'
                and r['market'] in ('WINNER','TOTAL') and r['status'] in VERIFIED_DIRECTIONS}
        if require_verified and not scopes:continue
        key=digest(dict(raw=raw[2],discovery=d,detail=s,rules=[(v['quote_sha256'],v['rule_sha256'],v['status']) for v in p['rows']]))
        path=folder/(PREFIX+key+'.json')
        if path.exists():
            if accepted_scopes is not None:
                from hybrid_engine.market_direction_results import read_wrapper
                try:
                    old=read_wrapper(path)
                    proof=read_wrapper(folder/('direction-commit-'+key+'.json'),65536)['payload']
                    if (proof['eligible'] is True and proof['payload_sha256']==old['sha256']
                        and [(v['quote_sha256'],v['rule_sha256'],v['status']) for v in old['payload']['rows']]==
                            [(v['quote_sha256'],v['rule_sha256'],v['status']) for v in p['rows']]):
                        accepted_scopes.update(scopes)
                except (ValueError,KeyError,TypeError,OSError):
                    pass
            return 'ALREADY_RECORDED'
        if len(list(folder.glob(PREFIX+'*.json')))>=MAX_FILES:return 'HOLD_STORAGE_BUDGET'
        expiry=min(p['deadline_utc']-PREMATCH_MINIMUM_LEAD_SECONDS,
                   raw[3].get('rotation_valid_until_utc',p['deadline_utc']))
        if int(time.time())>=expiry:return 'HOLD_CLOSED'
        publish_json(path,dict(payload=p,sha256=digest(p)))
        completed=int(time.time())
        proof=dict(payload_sha256=digest(p),completed_at_utc=completed,eligible=completed<expiry)
        publish_json(folder/('direction-commit-'+key+'.json'),dict(payload=proof,sha256=digest(proof)))
        if proof['eligible'] and accepted_scopes is not None:
            accepted_scopes.update(scopes)
        return 'CAPTURED_DIRECTION_OBSERVATION' if proof['eligible'] else 'HOLD_CLOSED'
    return 'HOLD_NO_FRESH_NATIVE_QUOTES'

def audit(folder,entries,now,bridge=None,ledger=None):
    from hybrid_engine.player_inputs import load_snapshot
    from hybrid_engine.market_direction_results import read_wrapper
    folder=local_path(folder)
    bridge=bridge or ProviderBridge(None,folder.parent/'provider-evidence')
    ledger=ledger or folder.parent/'live-nba/nba-hybrid.sqlite'
    by={e[2]:e for e in entries};chosen={};excluded=Counter()
    paths=sorted(folder.glob(PREFIX+'*.json'))
    if len(paths)>MAX_FILES:raise ValueError('ROTATION_DIRECTION_SCAN_BUDGET')
    for path in paths:
        try:
            w=read_wrapper(path);p=w['payload'];t=by[p['raw_receipt_sha256']]
            g=p['decision_utc'];key=path.stem.removeprefix(PREFIX)
            proof_path=folder/('direction-commit-'+key+'.json')
            proof=read_wrapper(proof_path,65536)['payload'];completed=proof['completed_at_utc']
            expiry=min(p['deadline_utc']-PREMATCH_MINIMUM_LEAD_SECONDS,
                       t[3].get('rotation_valid_until_utc',p['deadline_utc']))
            if (type(g) is not int or type(completed) is not int or not g<=path.stat().st_mtime<completed+1
                or not g<=completed<=now or not completed<=proof_path.stat().st_mtime<expiry
                or proof['eligible'] is not True or proof['payload_sha256']!=w['sha256']):
                raise ValueError('ROTATION_DIRECTION_DURABLE_CLOCK')
            snapshot=load_snapshot(ledger,t[4]['fixture_id'],verified_row=t[4])
            prices={}
            if build(t,snapshot,bridge,p['discovery_pin'],p['detail_pin'],g,folder=folder,prices_by_quote=prices)!=p:
                raise ValueError('ROTATION_DIRECTION_REPLAY')
            for v in p['rows']:
                scope=(p['fixture_id'],t[3].get('rotation_source'),v['bookmaker_id'],v['period'],v['market'],v['line'],v['rule_sha256'])
                order=(g,completed,w['sha256'])
                if scope not in chosen or order<chosen[scope][0]:chosen[scope]=(order,v,t,prices[v['quote_sha256']])
        except (ValueError,KeyError,TypeError,OSError,AttributeError,IndexError) as exc:excluded[error_reason(exc)]+=1
    counts=Counter();fixtures=set();failures=[];first_directions=defaultdict(dict)
    for order,v,t,prices in chosen.values():
        row=t[4];fixtures.add(row['fixture_id'])
        if v['status'] not in VERIFIED_DIRECTIONS:counts[v['status']]+=1;continue
        overtime=v['status']=='VERIFIED_OVERTIME_POINT_DIRECTION'
        try:
            if actual_periods(row,now) is None:counts['PENDING_FINAL']+=1;continue
            if overtime:
                totals=[sum(row['actual_periods'][s]) for s in ('home','away')]
                if totals!=row.get('final_with_ot') or totals[0]==totals[1]:
                    raise ValueError('ROTATION_NATIVE_FINAL_SCORE_CONFLICT')
            actual=settled_value(row['actual_periods'],v['period'],v['market'],include_overtime=overtime)
        except (ValueError,KeyError,TypeError) as exc:
            excluded[error_reason(exc)]+=1
            continue
        side=direction(actual,v['line'],v['market'])
        outcome='PUSH' if side=='none' else 'WIN' if side==v['point_direction'] else 'LOSS'
        counts[outcome]+=1
        if v['period']=='FULL' and v['market'] in ('TOTAL','WINNER'):
            cohort=(row['season'],t[3].get('rotation_source'),v['bookmaker_id'],v['market'],overtime,v['rule_sha256'])
            starts=first_directions[cohort].setdefault(row['fixture_id'],{})
            starts.setdefault(order[0],{})[v['line']]=(outcome, side, prices)
        if action(outcome,verified=True)=='INVESTIGATE_FAILURE':
            failures.append(dict(fixture_id=row['fixture_id'],home=row['home'],away=row['away'],
                period=v['period'],market=v['market'],line=v['line'],bookmaker_id=v['bookmaker_id'],
                direction=v['point_direction'],actual=actual,point_mean=v['point_mean'],
                cause='UNDETERMINED_REQUIRES_EVIDENCE'))
    market_rates=[]
    for (season,basis,book,market,overtime,rule),games in sorted(first_directions.items(),key=lambda kv:str(kv[0])):
        outcomes=Counter();paired=rotation_hits=market_hits=0
        for starts in games.values():
            earliest=starts[min(starts)]
            if len(earliest)!=1:
                outcomes['AMBIGUOUS_INITIAL_LINE']+=1
                continue
            outcome,side,prices=next(iter(earliest.values()))
            outcomes[outcome]+=1
            if outcome in ('WIN','LOSS') and prices['under']!=prices['over']:
                paired+=1
                rotation_hits+=outcome=='WIN'
                market_hits+=side==min(prices,key=prices.get)
        market_rates.append(dict(season=season,minutes_basis=basis,book=book,market=market,
            overtime=overtime,rule=rule,outcomes=dict(outcomes),paired=paired,
            rotation_hits=rotation_hits,market_hits=market_hits))
    return dict(fixtures=len(fixtures),observations=len(chosen),counts=dict(counts),excluded=dict(excluded),
        failures=failures,market_rates=market_rates)


def render_market_rates(folder,ledger,bridge):
    from hybrid_engine.fixture_rotation_input import SOURCE
    from hybrid_engine.markets import wilson
    lines=['NBA ROTASYON | MAÇ SONUCU VE ALT/ÜST']
    no_matches='Ödeme kapsamı doğrulanmış ve sonucu eşleşmiş rotasyon yönü yok.'
    if not any(local_path(folder).glob(PREFIX+'*.json')):
        return '\n'.join([*lines,no_matches])
    from hybrid_engine.rotation_report import records
    now=int(time.time())
    entries,_,_=records(folder,ledger,now=now,include_minute_updates=True,all_minute_revisions=True)
    r=audit(folder,entries,now,bridge=bridge,ledger=ledger)
    if not r['market_rates']:
        lines.append(no_matches)
    for row in r['market_rates']:
        c=row['outcomes'];wins=c.get('WIN',0);losses=c.get('LOSS',0);n=wins+losses
        market='ML' if row['market']=='WINNER' else 'Alt/Üst'
        source='Maç önü kadro' if row['minutes_basis']==SOURCE else 'Geçmiş rotasyon'
        scope='Uzatma dahil' if row['overtime'] else 'Normal süre'
        rate=f'%{100*wins/n:.1f}' if n else '—'
        lines.append(f"{row['season']} · {market} · {row['book']} · {scope} · {source} · Kural {row['rule'][:8]}")
        lines.append(f"{wins}/{n} doğru · {rate} · İade {c.get('PUSH',0)} · Belirsiz ilk barem {c.get('AMBIGUOUS_INITIAL_LINE',0)}")
        if n:
            low,high=wilson(wins,n)
            lines.append(f"İsabet için %95 Wilson aralığı %{100*low:.1f}–%{100*high:.1f}")
        if row['paired']:
            k=row['paired']
            lines.append(f"Aynı maç ve barem · Rotasyon {row['rotation_hits']}/{k} · Piyasa favorisi {row['market_hits']}/{k}")
    return '\n'.join(lines)
