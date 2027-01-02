"""/guc_karnesi [NBA|EUROLEAGUE|EUROCUP]: güç modeli, mühürlü model ve piyasa çizgisi aynı bitmiş maçlarda (read-only).

For each settled game of one league in the production archive: the earliest sealed forecast, the line sealed
with it and the strength rating of the same game, recomputed from results of earlier days only. The rating
was declared on 02.01.2027, so games from DECLARED_DAY on are also shown alone: nobody had seen them when
it was built. Games decided in regulation only, like /piyasa_karnesi. Nothing is written or predicted.
"""
import asyncio
from datetime import date, timedelta
import logging
import threading

from hybrid_engine import market_scorecard as ms
from hybrid_engine.runtime_reports import REPORT_ERRORS, failure

LOG = logging.getLogger(__name__)
COMMAND = 'guc_karnesi'
DECLARED_DAY = '2027-01-03'
TIMEOUT_SECONDS = 30
_RUNNING = threading.Lock()


def joined(report, notes, forecasts):
    """(rows with the rating added, games without one). One row per game, its earliest archived forecast."""
    ids = {f['fixture_id']: str(f['provider_fixture_ids'][0]) for f in report.get('forecasts') or []}
    rows, without = [], 0
    for r in ms.first_per_game(ms.rows_from(report, notes)):
        if r['overtime']:
            continue
        found = forecasts.get(ids[r['fixture_id']])
        if found is None or found['day'].isoformat() != r['day']:
            without += 1
            continue
        rows.append(dict(r, rating=dict(total=found['home'] + found['away'], margin=found['home'] - found['away'])))
    return rows, without


def _error(rows, source, market):
    return sum(abs(r[source][market] - r['actual'][market]) for r in rows) / len(rows)


def _compare(rows, market, other):
    """Rating error minus the other's error, with the day interval of /piyasa_karnesi."""
    swapped = [dict(r, model=r['rating'], line=r[other]) for r in rows]
    mean, low, high = ms.difference_interval(swapped, market)
    if low is None or len(rows) < ms.MIN_VERDICT_N:
        return f'{ms._num(mean, sign=True)} (hüküm yok: en az {ms.MIN_VERDICT_N} maç ve {ms.MIN_DAYS} gün gerekir)'
    word = 'güç modeli daha yakın' if high < 0 else 'güç modeli daha uzak' if low > 0 else 'ayırt edilemiyor'
    return f'{ms._num(mean, sign=True)} [{ms._num(low, sign=True)} ile {ms._num(high, sign=True)}] → {word}'


def section(title, rows):
    lines = [f"{title}: {len(rows)} maç"]
    if not rows:
        return lines
    for market, name in ms.MARKETS:
        lined = [r for r in rows if r['line'][market] is not None]
        lines.append(f"{name} · ortalama hata")
        lines.append(f"• {len(rows)} maç: mühürlü {ms._num(_error(rows, 'model', market), 2)} · güç {ms._num(_error(rows, 'rating', market), 2)}")
        lines.append('  güç − mühürlü: ' + _compare(rows, market, 'model'))
        if lined:
            lines.append(f"• çizgisi olan {len(lined)} maç: mühürlü {ms._num(_error(lined, 'model', market), 2)} · güç "
                         f"{ms._num(_error(lined, 'rating', market), 2)} · piyasa {ms._num(_error(lined, 'line', market), 2)}")
            lines.append('  güç − piyasa: ' + _compare(lined, market, 'line'))
    return lines


def render(rows, without, league='NBA'):
    ahead = [r for r in rows if r['day'] >= DECLARED_DAY]
    return '\n'.join([f'GÜÇ KARNESİ · {league} · yalnızca okuma', 'Eksi fark güç modeli lehine. Normal sürede biten maçlar.', '',
                      *section('Kurulduktan sonraki maçlar (asıl sınav)', ahead), '',
                      *section('Arşivdeki bütün maçlar', rows), '',
                      *([f'Güç tahmini olmayan maç: {without}'] if without else []),
                      *(['EuroCup güç modeli geçmiş ölçümü geçemedi; /analyze cevabında gösterilmez, burada yalnızca sınanır.'] if league == 'EUROCUP' else []),
                      'Güç modeli sakatlıkları bilmez ve resmî tahmin değildir. NOT_CALIBRATED.'])


def build(path, store):
    report, notes = ms.ScorecardReader(path).read('NBA')
    days = [r['day'] for r in ms.rows_from(report, notes)]
    if days and store.missing_days(date.fromisoformat(max(days)) + timedelta(days=1)):
        return 'GÜÇ KARNESİ: son maç sonuçları henüz okunmadı; birkaç dakika sonra yeniden deneyin.'
    return render(*joined(report, notes, store.forecasts()))


def build_europe(path, league, store=None):
    from hybrid_engine.europe_strength import shared_store
    report, notes = ms.ScorecardReader(path).read(league)
    try:
        forecasts = (store or shared_store(league)).forecasts()
    except ValueError:
        return f'GÜÇ KARNESİ · {league}: maç sonuçları okunamadı; birkaç dakika sonra yeniden deneyin.'
    return render(*joined(report, notes, forecasts), league)


async def answer(update, context, command, title, running, prepare):
    """Owner-only, one run at a time, bounded. ``prepare(bot_data)`` returns the blocking report or None."""
    from hybrid_engine.manual_result_settlement import USERS_ENV, authorised_user_ids
    from hybrid_engine.predictions_command import split_plain
    message = update.effective_message
    allowed = authorised_user_ids()
    if not allowed:
        await message.reply_text(f'/{command} kapalı: yetkili kullanıcı yapılandırılmadı ({USERS_ENV}).')
        return
    if getattr(getattr(update, 'effective_user', None), 'id', None) not in allowed:
        await message.reply_text(f'/{command} için yetkiniz yok.')
        return
    report = prepare(context.application.bot_data)
    if report is None:
        await message.reply_text(f'/{command}: arşiv veya güç modeli hazır değil; birkaç dakika sonra yeniden deneyin.')
        return
    if not running.acquire(blocking=False):
        await message.reply_text(f'/{command} zaten çalışıyor; ikinci çalıştırma başlatılmadı.')
        return

    def run():
        try:
            return report()
        except REPORT_ERRORS as exc:
            LOG.warning('%s_failed code=%s', command, failure(exc))
            return f'{title}: okunamadı ({failure(exc)}). Hiçbir şey yazılmadı.'
        finally:
            running.release()
    future = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        text = await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        text = f'/{command} {TIMEOUT_SECONDS} saniyede bitmedi: REPORT_TIMEOUT. Hiçbir şey yazılmadı.'
    for part in split_plain(text):
        await message.reply_text(part, disable_web_page_preview=True)


async def telegram_command(update, context):
    league = ms.LEAGUES[0]
    args = [a.upper() for a in (getattr(context, 'args', None) or [])]
    if args:
        if len(args) > 1 or args[0] not in ms.LEAGUES:
            await update.effective_message.reply_text(f'Kullanım: /{COMMAND} [{"|".join(ms.LEAGUES)}]')
            return
        league = args[0]

    def prepare(bot_data):
        path, store = getattr(bot_data.get('accuracy_reports'), 'path', None), bot_data.get('strength_store')
        if path is None or (league == 'NBA' and store is None):
            return None
        return (lambda: build(path, store)) if league == 'NBA' else (lambda: build_europe(path, league))
    await answer(update, context, COMMAND, 'GÜÇ KARNESİ', _RUNNING, prepare)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
