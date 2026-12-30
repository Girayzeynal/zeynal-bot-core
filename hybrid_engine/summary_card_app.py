"""Özet kart (Telegram Mini App): the /analyze summary as one HTML page, opened from a button.

Approval: FAZ ONAY — Özet kart (Mini App), 30.12.2026. Design: the owner's card image.

* Read-only. The page shows the same report the five text cards show, from the same in-memory
  report cache the detail buttons read (``bot_data['premium_reports']``). Nothing is written: no
  archive, no /data, no forecast. The model, MODEL_DIGEST, pins and the Faz 4 seal are untouched.
* Honest by construction. Numbers come from the recorded prediction fields only. Every market and
  roster statement is the exact line of the text cards (the same rules, the same labels: LEAN — PLAY
  DEĞİL, NOT_CALIBRATED, CLV_NOT_VERIFIED, taraf türetilmedi ...); nothing is re-derived here.
* Access. The page itself holds no data. Its data request must carry Telegram's signed init data,
  checked with the bot token (HMAC, Telegram Mini App rules); the user must be on the access list,
  in an allowed chat, and the report must belong to that private chat. Otherwise 403. A missing
  report (expired or after a restart) is 404, as the detail buttons say "oturum sona erdi".
* Switch. ``ENABLED`` below; False removes the button and both routes answer 404. The button is
  added only in private chats (Telegram allows Mini App inline buttons only there).
"""
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

ENABLED = True                      # kill switch (one line; the deploy carries no environment changes)
PAGE_PATH = '/kart'
DATA_PATH = '/kart/veri'
INIT_DATA_HEADER = 'X-Telegram-Init-Data'
INIT_DATA_MAX_AGE = 3600            # seconds; the page asks for its data right after it opens
TOKEN = re.compile(r'[0-9a-f]{12}')
IST = timezone(timedelta(hours=3))
_TAG = re.compile(r'<[^>]+>')
_PRE = re.compile(r'<pre>.*?</pre>', re.S)


def base_url(environ=None):
    """The app's public HTTPS address from Fly's own FLY_APP_NAME; None when it is not set."""
    env = os.environ if environ is None else environ
    name = env.get('FLY_APP_NAME')
    return f'https://{name}.fly.dev' if isinstance(name, str) and re.fullmatch(r'[a-z0-9-]{1,63}', name) else None


def with_button(markup, token, chat_id, environ=None):
    """The same keyboard with a last 'Kartı aç' row; unchanged when off, not private or no address."""
    url = base_url(environ)
    if not ENABLED or url is None or type(chat_id) is not int or chat_id <= 0 or not TOKEN.fullmatch(str(token)):
        return markup
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    rows = [list(row) for row in markup.inline_keyboard]
    rows.append([InlineKeyboardButton('🃏 Kartı aç', web_app=WebAppInfo(url=f'{url}{PAGE_PATH}?t={token}'))])
    return InlineKeyboardMarkup(rows)


# --- view --------------------------------------------------------------------------------------
def _number(value):
    return float(value) if type(value) in (int, float) and value == value and abs(value) != float('inf') else None


def _lines(card):
    """Plain lines of one text card: tables (<pre>) out, tags out, entities decoded; the heading dropped."""
    text = html.unescape(_TAG.sub('', _PRE.sub('', card)))
    return [line.strip() for line in text.split('\n') if line.strip()][1:]


def card_view(snapshot, cards, timeline_info='', archived_readonly=False):
    """Everything the page shows. Numbers from the recorded prediction; statements from the text cards."""
    prediction = snapshot.get('prediction') or {}
    layer = prediction.get('multilayer') or {}
    profile = layer.get('historical_profile') or {}
    covariance = layer.get('covariance_simulation') or {}
    simulation = prediction.get('simulation') or {}
    quarters = prediction.get('quarters') or {}
    qh, qa = list(quarters.get('home') or []), list(quarters.get('away') or [])
    rows = {str(r.get('period')): r for r in profile.get('matchup') or [] if isinstance(r, dict)}
    rest = layer.get('rest_adjustment') or {}
    quantiles = simulation.get('total_quantiles') or {}
    counts, sims = covariance.get('scenario_counts') or {}, covariance.get('simulations')
    scenarios = None
    if (type(sims) is int and sims > 0 and counts and all(type(v) is int and v >= 0 for v in counts.values())
            and sum(counts.values()) == sims):
        labels = {'TEMEL_KONTROL': 'Temel kontrol', 'KOPARMA': 'Koparma', 'DIRENIS_SON_TOP': 'Son top'}
        scenarios = [[label, round(100 * counts[key] / sims, 1)] for key, label in labels.items() if key in counts]
    start = snapshot.get('fixture_start_utc')
    decision = (layer.get('market_decision') or {}).get('decision') or 'LEAN — PLAY DEĞİL'
    card1, card2, card3, card4, card5 = (_lines(c) for c in cards)
    seal = [line for line in card5 if line.startswith('Snapshot SHA-256:')]
    cut = card5.index('İLK TAHMİN — ARŞİV MÜHRÜ') if 'İLK TAHMİN — ARŞİV MÜHRÜ' in card5 else len(card5)
    return dict(
        league=str(snapshot.get('league') or 'UNKNOWN'),
        home=str((snapshot.get('home') or {}).get('official_name') or 'Ev sahibi'),
        away=str((snapshot.get('away') or {}).get('official_name') or 'Deplasman'),
        tipoff=datetime.fromtimestamp(start, IST).strftime('%d.%m.%Y · %H:%M TSİ') if type(start) is int else None,
        timeline=str(timeline_info or ''),
        decision=str(decision), archived=bool(archived_readonly),
        score=dict(home=_number(prediction.get('home')), away=_number(prediction.get('away')),
                   total=_number(prediction.get('total')), margin=_number(prediction.get('margin'))),
        periods=[dict(name=p, home=_number(qh[i]) if len(qh) > i else None, away=_number(qa[i]) if len(qa) > i else None,
                      sg=_number((rows.get(p) or {}).get('signal_to_noise')),
                      var=_number((rows.get(p) or {}).get('margin_variance'))) for i, p in enumerate(('1Q', '2Q', '3Q', '4Q'))],
        clearest=profile.get('clearest_period') if profile.get('clearest_period') in ('1Q', '2Q', '3Q', '4Q') else None,
        riskiest=profile.get('riskiest_period') if profile.get('riskiest_period') in ('1Q', '2Q', '3Q', '4Q') else None,
        rest=[(rest.get(s) or {}).get('rest_days') if type((rest.get(s) or {}).get('rest_days')) is int else None
              for s in ('home', 'away')],
        quantiles={k: _number(quantiles.get(k)) for k in ('p05', 'p25', 'p50', 'p75', 'p95')},
        simulations=sims if type(sims) is int else None,
        pace=_number(covariance.get('cross_team_pace_correlation')),
        scenarios=scenarios,
        # card 1 without what the page shows as numbers (league, teams, gate, score, periods): the market,
        # scope and roster-warning statements stay word for word
        summary=[l for l in card1[2:] if not l.startswith(('Karar kapısı:', 'Beklenen skor:', 'Toplam:', 'En net',
                                                            'Çok katmanlı periyot:'))],
        market=card4, roster=card5[:cut],
        labels=[l for l in card2 + card3 if 'NOT_CALIBRATED' in l],
        seal=seal[0].split(':', 1)[1].strip() if seal else None)


# --- access ------------------------------------------------------------------------------------
def verify_init_data(init_data, bot_token, now=None):
    """The Telegram user id when the signed init data is genuine and fresh, else None (never raises)."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > 4096 or not bot_token:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    if len(data) != len(pairs) or 'hash' not in data:
        return None
    given = data.pop('hash')
    check = '\n'.join(f'{k}={data[k]}' for k in sorted(data))
    secret = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), given):
        return None
    now = int(time.time()) if now is None else now
    try:
        auth = int(data.get('auth_date', ''))
        user = json.loads(data.get('user', ''))
    except ValueError:
        return None
    if not (now - INIT_DATA_MAX_AGE <= auth <= now + 60) or not isinstance(user, dict) or type(user.get('id')) is not int:
        return None
    return user['id']


def lookup(cache, token, init_data, bot_token, policy, now=None):
    """(status, body): 200 with the card, 403 for any access failure, 404 for an unknown report."""
    if not ENABLED:
        return 404, dict(error='KAPALI')
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        return 404, dict(error='OTURUM_YOK')
    user = verify_init_data(init_data, bot_token, now)
    if user is None or policy.users is None or policy.chats is None or user not in policy.users or user not in policy.chats:
        return 403, dict(error='ERISIM_REDDEDILDI')
    entry = (cache or {}).get(token)
    if not entry or not entry.get('card_view'):
        return 404, dict(error='OTURUM_YOK')
    if entry.get('chat_id') != user:                        # the report belongs to this private chat only
        return 403, dict(error='ERISIM_REDDEDILDI')
    return 200, entry['card_view']


# --- HTTP --------------------------------------------------------------------------------------
def register(web_app, application, bot_token, policy_factory=None):
    """Add the page and its data route to the existing aiohttp server (same process as the bot)."""
    from aiohttp import web
    from hybrid_engine.access_guard import AccessPolicy
    policy_factory = policy_factory or AccessPolicy.from_env
    headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}

    async def page(_request):
        if not ENABLED:
            return web.json_response(dict(error='KAPALI'), status=404, headers=headers)
        nonce = secrets.token_urlsafe(16)
        csp = (f"default-src 'none'; script-src 'nonce-{nonce}' https://telegram.org; style-src 'nonce-{nonce}'; "
               "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'")
        return web.Response(text=PAGE.replace('__NONCE__', nonce), content_type='text/html', charset='utf-8',
                            headers=dict(headers, **{'Content-Security-Policy': csp}))

    async def data(request):
        status, body = lookup(application.bot_data.get('premium_reports', {}), request.query.get('t'),
                              request.headers.get(INIT_DATA_HEADER), bot_token, policy_factory())
        return web.json_response(body, status=status, headers=headers, dumps=lambda v: json.dumps(v, ensure_ascii=False))

    web_app.router.add_get(PAGE_PATH, page)
    web_app.router.add_get(DATA_PATH, data)


PAGE = r"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Zeynal · Özet kart</title>
<script nonce="__NONCE__" src="https://telegram.org/js/telegram-web-app.js"></script>
<style nonce="__NONCE__">
:root{--bg:#070b14;--card:#0f1726;--inner:#0b1220;--line:#1f2a3d;--text:#e8edf5;--muted:#93a1b5;
--green:#5eead4;--blue:#7cb4ff;--purple:#c4a7ff;--gold:#f5c451;--pink:#ff8fa3;--red:#ff7b8a}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
main{max-width:560px;margin:0 auto;padding:12px 12px 28px}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:14px;margin:0 0 12px}
.head{display:flex;align-items:center;gap:10px}.logo{width:38px;height:38px;border-radius:10px;background:#0d3b2e;
color:var(--green);display:grid;place-items:center;font-weight:800;font-size:20px;border:1px solid #1f6b55}
.head h1{font-size:17px;margin:0}.head p{margin:0;color:var(--muted);font-size:13px}
.pill{margin-left:auto;border:1px solid var(--gold);color:var(--gold);border-radius:999px;padding:4px 10px;
font-size:12px;font-weight:700;white-space:nowrap}
h2{font-size:14px;margin:0 0 10px;letter-spacing:.04em;text-transform:uppercase}
h2.c1{color:var(--green)}h2.c2{color:var(--blue)}h2.c3{color:var(--purple)}h2.c4{color:var(--gold)}h2.c5{color:var(--pink)}
.inner{background:var(--inner);border:1px solid var(--line);border-radius:14px;padding:12px}
.match{display:grid;grid-template-columns:1fr auto 1fr;gap:8px;align-items:center}
.team small{display:block;color:var(--muted);font-size:11px;letter-spacing:.06em}.team b{font-size:16px}
.team.r{text-align:right}.score{text-align:center}.score b{display:block;font-size:26px;color:var(--green)}
.score span{color:var(--muted);font-size:12px}
.grid{display:grid;gap:8px;margin-top:10px}.g2{grid-template-columns:1fr 1fr}.g4{grid-template-columns:repeat(4,1fr)}
.g5{grid-template-columns:repeat(5,1fr)}.tile{background:var(--inner);border:1px solid var(--line);border-radius:12px;
padding:9px 6px;text-align:center}.tile small{display:block;color:var(--muted);font-size:11px}
.tile b{display:block;font-size:16px;margin-top:2px}.tile em{display:block;font-style:normal;color:var(--muted);font-size:11px}
.g4 .tile b{font-size:13.5px;white-space:nowrap;letter-spacing:-.01em}
.list li,.muted,.seal{overflow-wrap:anywhere}
.tile.ok{border-color:#2f8f6f;background:#0c2a22}.tile.risk{border-color:#9c3b4a;background:#2a1018}
.tile.mid{border-color:#7c5cff;background:#1b1436}
.list{margin:10px 0 0;padding:0;list-style:none}.list li{padding:7px 0;border-top:1px solid var(--line);font-size:13.5px}
.list li:first-child{border-top:0}.muted{color:var(--muted);font-size:12.5px}.gold{color:var(--gold);font-weight:700}
.seal{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px;color:var(--muted);word-break:break-all}
.msg{padding:28px 14px;text-align:center;color:var(--muted)}
</style></head>
<body><main id="root"><div class="msg">Kart yükleniyor…</div></main>
<script nonce="__NONCE__">
(function(){
const root=document.getElementById('root');
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined&&text!==null)e.textContent=String(text);return e}
function num(v,d){return (typeof v==='number'&&isFinite(v))?v.toFixed(d===undefined?1:d):'VERİ YOK'}
function signed(v,d){return (typeof v==='number'&&isFinite(v))?(v>0?'+':'')+v.toFixed(d===undefined?1:d):'VERİ YOK'}
function msg(t){root.replaceChildren(el('div','msg',t))}
function tile(label,value,note,cls){const t=el('div','tile'+(cls?' '+cls:''));t.append(el('small','',label),el('b','',value));if(note)t.append(el('em','',note));return t}
function list(lines){const u=el('ul','list');(lines||[]).forEach(l=>u.append(el('li','',l)));return u}
function section(cls,title){const c=el('section','card');c.append(el('h2',cls,title));return c}
function render(v){
  const out=[];
  const head=el('section','card head');const h=el('div');h.append(el('h1','','Zeynal Bot Core · V1/V3'),
    el('p','',[v.league,v.tipoff].filter(Boolean).join(' · ')));
  head.append(el('div','logo','Z'),h,el('span','pill',v.decision));out.push(head);
  const c1=section('c1','1 · Ana maç & karar özeti');const m=el('div','inner match');
  const ht=el('div','team');ht.append(el('small','','EV SAHİBİ'),el('b','',v.home));
  const sc=el('div','score');sc.append(el('b','',num(v.score.home)+' – '+num(v.score.away)),
    el('span','','Toplam '+num(v.score.total)+' · Marj '+signed(v.score.margin)));
  const at=el('div','team r');at.append(el('small','','DEPLASMAN'),el('b','',v.away));m.append(ht,sc,at);c1.append(m);
  const g=el('div','grid g2');g.append(tile('En net periyot',v.clearest||'VERİ YOK','En riskli: '+(v.riskiest||'VERİ YOK')),
    tile('Karar kapısı',String(v.decision).split(' — ')[0],'NOT_CALIBRATED'));c1.append(g);
  if(v.archived)c1.append(el('p','gold','YENİ TAHMİN ÜRETİLMEDİ · ARŞİV OKUMASI'));
  c1.append(list(v.summary));out.push(c1);
  const c2=section('c2','2 · Periyot & devre kırılımı');const q=v.periods;
  const half=(a,b)=>(q[a].home!=null&&q[b].home!=null&&q[a].away!=null&&q[b].away!=null)?num(q[a].home+q[b].home)+' – '+num(q[a].away+q[b].away):'VERİ YOK';
  const g2=el('div','grid g2');g2.append(tile('İlk yarı',half(0,1)),tile('İkinci yarı',half(2,3)));c2.append(g2);
  const g4=el('div','grid g4');q.forEach(p=>{const cls=p.name===v.clearest?'ok':(p.name===v.riskiest?'risk':'');
    g4.append(tile(p.name+(cls==='ok'?' · EN NET':cls==='risk'?' · RİSKLİ':''),num(p.home)+' – '+num(p.away),'S/G '+num(p.sg,3)+' · var '+num(p.var,1),cls))});
  c2.append(g4);c2.append(el('p','muted','S/G: sinyal/gürültü · var: gözlenen fark varyansı (risk tanısı, olasılık değil) · dinlenme ev/dep: '
    +(v.rest[0]==null?'VERİ YOK':v.rest[0]+' gün')+' / '+(v.rest[1]==null?'VERİ YOK':v.rest[1]+' gün')));out.push(c2);
  const c3=section('c3',(v.simulations===10000?'3 · 10.000 simülasyon':'3 · Simülasyon')+' & dağılım bandı');
  if(v.pace!=null)c3.append(el('p','muted','pace korelasyonu '+signed(v.pace,3)));
  const g5=el('div','grid g5');[['p05','P05'],['p25','P25'],['p50','P50'],['p75','P75'],['p95','P95']].forEach(([k,l])=>
    g5.append(tile(l,num(v.quantiles[k],0),null,k==='p50'?'mid':'')));c3.append(g5);
  c3.append(el('p','muted',v.scenarios?v.scenarios.map(s=>s[0]+' %'+s[1].toFixed(1)).join(' · ')+' (model simülasyonu · normal süre · kalibre değil)'
    :'Senaryo payları: VERİ YOK'));
  c3.append(list(v.labels));out.push(c3);
  const c4=section('c4','4 · Piyasa referansı');c4.append(list(v.market));out.push(c4);
  const c5=section('c5','5 · Kadro, sakatlık & kalibrasyon');c5.append(list(v.roster));out.push(c5);
  const c6=el('section','card');c6.append(el('h2','c1','İlk tahmin — değişmez mühür'),el('div','seal',v.seal||'VERİ YOK'));
  if(v.timeline)c6.append(list(String(v.timeline).split('\n').map(s=>s.trim()).filter(Boolean)));out.push(c6);
  root.replaceChildren(...out);
}
const tg=window.Telegram&&window.Telegram.WebApp;
const token=new URLSearchParams(location.search).get('t')||'';
if(!tg||!tg.initData){msg('Bu kart yalnızca Telegram içinden açılır.');return}
tg.ready();tg.expand();
fetch('/kart/veri?t='+encodeURIComponent(token),{headers:{'X-Telegram-Init-Data':tg.initData},cache:'no-store'})
 .then(r=>r.json().then(b=>[r.status,b])).then(([s,b])=>{
   if(s===200)render(b);
   else if(s===404)msg('Bu raporun oturumu sona erdi. /analyze ile tekrar açın.');
   else msg('Erişim reddedildi.');
 }).catch(()=>msg('Kart yüklenemedi.'));
})();
</script></body></html>
"""
