"""/resmi_rapor — where the official NBA injury report is reachable from production (diagnosis only).

Approval: FAZ ONAY — Resmî rapor 403 (teşhis + doğrudan PDF), 30.12.2026.

The production machine requests, with the same honest identification as the roster review, the two
official index pages and the latest quarter-hour official CDN file names, and reports only what came
back: HTTP status, size and whether the body is a PDF. Nothing is parsed, stored or written; no
forecast, archive or /data changes. The first PDF found ends the CDN probe.
"""
import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

COMMAND = 'resmi_rapor'
TIMEOUT_SECONDS = 25
_RUNNING = threading.Lock()
IST = timezone(timedelta(hours=3))


def current_season(now_utc):
    """NBA season string ('2026/2027') for a UTC time; the season turns in July (US Eastern)."""
    day = datetime.fromtimestamp(now_utc, timezone(timedelta(hours=-5)))
    start = day.year if day.month >= 7 else day.year - 1
    return f'{start}/{start + 1}'


def probe(now_utc, getter=None):
    from hybrid_engine import current_roster as cr
    getter = getter or cr.native_get
    deadline = time.monotonic() + 20
    rows = []

    def one(label, url):
        try:
            r = getter(url, deadline=deadline)
        except (ValueError, OSError, TimeoutError) as exc:
            rows.append(dict(label=label, result=type(exc).__name__))
            return False
        if r.get('status') == 'RECEIVED':
            body = r.get('body') or b''
            pdf = body.startswith(b'%PDF-')
            rows.append(dict(label=label, result=f'200 · {len(body)} bayt' + (' · PDF' if pdf else '')))
            return pdf
        status = r.get('http_status')
        rows.append(dict(label=label, result=str(status) if type(status) is int else str(r.get('status'))))
        return False

    one('Sezon sayfası (official.nba.com)', cr.season_index(current_season(now_utc)))
    one('nba.com sakatlık sayfası', cr.NBA_COM_INJURY_URL)
    for url in cr.direct_report_urls(now_utc):
        name = url.rsplit('Injury-Report_', 1)[1]
        if one('CDN PDF ' + name, url):
            break
    return rows


def render(rows, now_utc):
    lines = [f'RESMÎ SAKATLIK RAPORU ERİŞİM TESTİ · production · {datetime.fromtimestamp(now_utc, IST):%d.%m.%Y %H:%M} TSİ',
             'Yalnızca HTTP sonucu; içerik okunmadı, hiçbir şey yazılmadı.']
    lines += [f"• {r['label']}: {r['result']}" for r in rows]
    if any(r['result'].endswith('PDF') for r in rows):
        lines.append('Sonuç: resmî PDF dosya sunucusundan doğrudan alınabiliyor.')
    elif any(r['label'].startswith('CDN') and r['result'] == '403' for r in rows):
        lines.append('Sonuç: dosya sunucusu da 403 veriyor; erişim kontrolü aşılmaz, resmî rapor doğrulanmamış kalır.')
    else:
        lines.append('Sonuç: son 30 dakikanın yayın saatlerinde dosya bulunamadı ya da erişim yok; '
                     'maç günü yayın saatlerinde tekrar deneyin.')
    return '\n'.join(lines)


async def telegram_command(update, context):
    from hybrid_engine.manual_result_settlement import USERS_ENV, authorised_user_ids
    message = update.effective_message
    user_id = getattr(getattr(update, 'effective_user', None), 'id', None)
    allowed = authorised_user_ids()
    if not allowed:
        await message.reply_text(f'/{COMMAND} kapalı: yetkili kullanıcı yapılandırılmadı ({USERS_ENV}).')
        return
    if user_id not in allowed:
        await message.reply_text(f'/{COMMAND} için yetkiniz yok.')
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text(f'/{COMMAND} zaten çalışıyor; ikinci çalıştırma başlatılmadı.')
        return

    def run():
        try:
            now = int(time.time())
            return render(probe(now), now)
        finally:
            _RUNNING.release()
    future = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        text = await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        text = f'/{COMMAND} {TIMEOUT_SECONDS} saniyede bitmedi; hiçbir şey yazılmadı.'
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        text = f'/{COMMAND} çalıştırılamadı: {type(exc).__name__}. Hiçbir şey yazılmadı.'
    await message.reply_text(text, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
