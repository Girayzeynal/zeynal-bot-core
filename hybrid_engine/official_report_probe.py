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
TIMEOUT_SECONDS = 60
# One file is asked once more with a long wait: a slow answer and no answer at all look the same after 4 s.
LONG_READ_SECONDS = 25
_RUNNING = threading.Lock()
IST = timezone(timedelta(hours=3))


def current_season(now_utc):
    """NBA season string ('2026/2027') for a UTC time; the season turns in July (US Eastern)."""
    day = datetime.fromtimestamp(now_utc, timezone(timedelta(hours=-5)))
    start = day.year if day.month >= 7 else day.year - 1
    return f'{start}/{start + 1}'


def probe(now_utc, getter=None):
    from hybrid_engine import current_roster as cr
    from hybrid_engine.nba_injury_source import official_nba_injury_report_reference
    getter = getter or cr.native_get
    deadline = time.monotonic() + 20
    rows = []

    received = {}

    timed_out = []

    def one(label, url, **wait):
        try:
            r = getter(url, **(wait or dict(deadline=deadline)))
        except (ValueError, OSError, TimeoutError) as exc:
            rows.append(dict(label=label, result=type(exc).__name__))
            return False
        if r.get('status') == 'RECEIVED':
            body = r.get('body') or b''
            received[url] = body
            pdf = body.startswith(b'%PDF-')
            rows.append(dict(label=label, result=f'200 · {len(body)} bayt' + (' · PDF' if pdf else '')))
            return pdf
        status = r.get('http_status')
        result = str(status) if type(status) is int else str(r.get('status'))
        if r.get('location'):
            result += ' → ' + _place(r['location'])
        if r.get('error'):
            result += ' · ' + str(r['error'])[:40]
            if r['error'] == 'ReadTimeout' and url not in timed_out:
                timed_out.append(url)
        rows.append(dict(label=label, result=result))
        return False

    one('Sezon sayfası (official.nba.com)', cr.season_index(current_season(now_utc)))
    one('nba.com sakatlık sayfası', cr.NBA_COM_INJURY_URL)
    page = received.get(cr.NBA_COM_INJURY_URL)
    if page is not None:
        links = sorted(cr.report_links(page))
        rows.append(dict(label='nba.com sayfasındaki resmî PDF linki', result=str(len(links))))
        if links:
            stamped = []
            for url in links:
                try:
                    stamped.append((official_nba_injury_report_reference(
                        url, retrieved_at_utc=now_utc, prediction_utc=now_utc)['report_timestamp_utc'], url))
                except ValueError:
                    continue
            if stamped:
                newest = max(stamped)[1]
                if one('En son linkli PDF ' + newest.rsplit('Injury-Report_', 1)[1], newest):
                    return rows
    for url in cr.direct_report_urls(now_utc):
        name = url.rsplit('Injury-Report_', 1)[1]
        if one('CDN PDF ' + name, url):
            return rows
    pdfs = [url for url in timed_out if url.startswith(cr.CDN_REPORT_PREFIX)]
    if pdfs:
        began = time.monotonic()
        one(f"Uzun bekleme ({LONG_READ_SECONDS} sn) PDF " + pdfs[0].rsplit('Injury-Report_', 1)[1], pdfs[0],
            deadline=time.monotonic() + LONG_READ_SECONDS + 5, read_timeout=LONG_READ_SECONDS)
        rows[-1]['result'] = f"{time.monotonic() - began:.1f} sn · " + rows[-1]['result']
    return rows


def _place(location):
    """Host and path of a redirect target, no query (diagnosis only)."""
    from urllib.parse import urlsplit
    parts = urlsplit(location)
    return ((parts.netloc or '') + (parts.path or ''))[:120] or 'VERİ YOK'


def render(rows, now_utc):
    lines = [f'RESMÎ SAKATLIK RAPORU ERİŞİM TESTİ · production · {datetime.fromtimestamp(now_utc, IST):%d.%m.%Y %H:%M} TSİ',
             'Yalnızca HTTP sonucu; içerik okunmadı, hiçbir şey yazılmadı.']
    lines += [f"• {r['label']}: {r['result']}" for r in rows]
    if any(r['result'].endswith('PDF') for r in rows):
        lines.append('Sonuç: resmî PDF dosya sunucusundan doğrudan alınabiliyor.')
    elif any(('PDF' in r['label']) and r['result'].startswith('403') for r in rows):
        lines.append('Sonuç: dosya sunucusu da 403 veriyor; erişim kontrolü aşılmaz, resmî rapor doğrulanmamış kalır.')
    elif any(r['label'].startswith('Uzun bekleme') and 'ReadTimeout' in r['result'] for r in rows):
        lines.append(f'Sonuç: dosya sunucusu bağlantıyı kabul ediyor ama {LONG_READ_SECONDS} saniyede de yanıt vermiyor; '
                     'kısa süre sınırı neden değil. Resmî rapor bu makineden alınamıyor.')
    elif any(('PDF' in r['label']) and r['result'].startswith('SOURCE_UNAVAILABLE') for r in rows):
        lines.append('Sonuç: dosya sunucusuna bağlantı kurulamadı (hata türü satırlarda); dosyanın olmaması değil, '
                     'erişim ya da süre sorunu olabilir.')
    else:
        lines.append('Sonuç: son 30 dakikanın yayın saatlerinde dosya bulunamadı; maç günü yayın saatlerinde tekrar deneyin.')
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
