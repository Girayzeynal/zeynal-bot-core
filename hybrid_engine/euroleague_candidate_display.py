"""Read-only EuroLeague research display. No source requests or promotion."""
import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

KINDS=('S1','S2','CAL')
SIDES=('home','away')


def _clock(value):
    return datetime.fromtimestamp(value,ZoneInfo('Europe/Istanbul')).strftime('%d.%m %H:%M:%S TSİ')


def _score(q):
    def numeric(x):
        return type(x) in (float,int) and math.isfinite(x) and x>=0
    if not all(numeric(q[k]) for k in (*SIDES,'total')):
        raise ValueError('EURO_DISPLAY_SCORE')
    quarters=q['quarters'];halves=q['halves']
    if (len(quarters)!=4 or len(halves)!=2 or
            any(len(row)!=2 or not all(numeric(v) for v in row) for row in [*quarters,*halves])):
        raise ValueError('EURO_DISPLAY_PERIODS')
    close=lambda a,b:math.isclose(a,b,rel_tol=0,abs_tol=1e-6)
    if (not close(q['home']+q['away'],q['total'])
            or any(not close(sum(row[i] for row in quarters),q[s]) for i,s in enumerate(SIDES))
            or any(not close(sum(row[i] for row in quarters[2*j:2*j+2]),halves[j][i])
                   for i in range(2) for j in range(2))):
        raise ValueError('EURO_DISPLAY_SUM')
    return q


def read_candidates(owner,ctx,now):
    """Read only exact fixture records using the producer's existing validator.

    S2 is historical conditional evidence, never a current availability claim.
    No policy namespace, immutable original or research artifact is modified.
    """
    fid=ctx['fixture_id'];pin=ctx['original_forecast_sha256']
    if (ctx['league']!='EUROLEAGUE' or not re.fullmatch(r'[0-9a-f]{64}',fid)
            or not re.fullmatch(r'[0-9a-f]{64}',pin)):
        raise ValueError('EURO_DISPLAY_CONTEXT')
    expected=dict(league='EuroLeague',season=ctx['season'],fixture_id=fid,
        fixture_start_utc=ctx['fixture_start_utc'],
        home_team_id=ctx['home']['provider_id'],away_team_id=ctx['away']['provider_id'])
    accepted={};status={}
    for kind in KINDS:
        path=owner.records/(kind+'-'+fid+'.json')
        try:
            p=owner._read(path)
            if (p['fixture']!=expected or p['kind']!=kind or p['original_sha256']!=pin
                    or p['original_model_sha256']!=ctx['model_digest']
                    or p['policy_sha256']!=owner.policy
                    or p['original_changed'] is not False or p['production_changed'] is not False
                    or p['automatic_promotion'] is not False
                    or not 0<p['cutoff_utc']<=p['generated_at_utc']<=p['published_at_utc']<=now
                    or p['published_at_utc']>=ctx['fixture_start_utc']-300):
                raise ValueError('EURO_DISPLAY_BINDING')
            name='S0_CAL' if kind=='CAL' else kind
            base=_score(p['scenarios']['S0']);q=_score(p['scenarios'][name])
            if kind=='S2':
                player=p['player'];joint=player.get('official_out_joint') or {}
                if (player.get('official_out_status')!='OFFICIAL_OUT_JOINT_SHADOW_READY'
                        or player.get('verified_report_gate_required') is not True
                        or not joint.get('evidence')):
                    raise ValueError('EURO_DISPLAY_S2_GATE')
            accepted[kind]=dict(base=base,score=q,cutoff=p['cutoff_utc'],
                published=p['published_at_utc'],history=p['player'].get('history_games'))
            status[kind]='ARCHIVED'
        except FileNotFoundError:status[kind]='NO_RECORD'
        except (ValueError,KeyError,TypeError,OSError,OverflowError,AttributeError,IndexError):
            status[kind]='UNVERIFIED'
    return accepted,status


def render_candidates(owner,ctx,now):
    accepted,status=read_candidates(owner,ctx,now)
    title='<b>EuroLeague · ayrı araştırma adayları</b>'
    short=[title];detail=[title]
    labels={'S1':'S1 tarihsel rotasyon','S2':'S2 koşullu OUT (arşiv)','CAL':'S0_CAL sapma düzeltmesi'}
    for kind in KINDS:
        label=labels[kind]
        if kind not in accepted:
            line=label+': '+('kayıt yok' if status[kind]=='NO_RECORD' else 'kanıt doğrulanamadı')
            short.append(line);detail.append(line);continue
        row=accepted[kind];q=row['score'];base=row['base']
        line=f"{label}: {q['home']:.2f} – {q['away']:.2f} · Σ {q['total']:.2f}"
        short.append(line)
        detail.extend([line,
            f"S0 eşleşen temel: {base['home']:.2f} – {base['away']:.2f} · Σ {base['total']:.2f}",
            f"Fark (aday − S0): {q['total']-base['total']:+.2f}",
            'Kaynak kesiti: '+_clock(row['cutoff'])+' · Yayın: '+_clock(row['published'])])
        for label,pair in zip(('1Ç','2Ç','3Ç','4Ç','İY','2Y'),q['quarters']+q['halves']):
            detail.append(f'{label}: {pair[0]:.2f} – {pair[1]:.2f} · Σ {sum(pair):.2f}')
    warning='Arşiv araştırması; güncel katılım, kalibrasyon veya aktif skor değişikliği değildir.'
    short.append(warning);detail.append(warning)
    return '\n'.join(short),'\n'.join(detail)
