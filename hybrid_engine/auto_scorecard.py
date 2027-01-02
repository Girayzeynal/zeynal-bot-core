"""/otomatik_karne: the automatic forecasts of NBA, EuroLeague and EuroCup, then model, güç modeli, first line and last line (read-only).

Two questions, both fixed before the first automatic forecast:
* Error: whose number was closer to the result on the same games? Games decided in regulation only.
* Line movement (closing line value in points): at forecast time the model stands on one side of the line.
  Did the line then move to that side (plus) or away from it (minus)? The market closes sharper than it
  opens, so a model that knows something sees plus well before its wins and losses say anything.
The lines include overtime, the models do not: the average overtime points are added to both model totals
before the side is taken. Rows of another model version are only counted.

NBA also shows the roster record of hybrid_engine/roster_watch.py: on how many games the list of absent players
was read an hour and half an hour before the start, and whether the güç modeli misses by less with it. Below it
stands the live exam of the candidate (hybrid_engine/candidate.py).
"""
from datetime import date, datetime, timedelta
import threading
import time
from zoneinfo import ZoneInfo

from hybrid_engine import candidate, europe_strength as es, market_scorecard as ms
from hybrid_engine.auto_analysis import league_of
from hybrid_engine.roster_watch import OFFICIAL_REPORT
from hybrid_engine.strength_rating import OVERTIME_POINTS
from hybrid_engine.strength_scorecard import answer

COMMAND = 'otomatik_karne'
IST = ZoneInfo('Europe/Istanbul')
SOURCES = (('model', 'resmî model hesabı'), ('rating', 'güç modeli'))
OVERTIME = dict({league: v['overtime'] for league, v in es.LEAGUES.items()}, NBA=OVERTIME_POINTS)
_RUNNING = threading.Lock()


def joined(rows, games, digest):
    """Notebook rows with total and margin of every number; ``actual`` None until a final is known."""
    scores, out = {g['id']: g['score'] for g in games}, []
    pair = lambda home, away: dict(total=None, margin=None) if home is None else dict(total=home + away, margin=home - away)
    for r in rows:
        if r['model_digest'] != digest:
            continue
        score = scores.get(r['game_id'])
        out.append(dict(r, model=pair(r['model_home'], r['model_away']), rating=pair(r['rating_home'], r['rating_away']),
                        first=dict(total=r['line_total'], margin=r['line_margin']),
                        last=dict(total=r['closing_total'], margin=r['closing_margin']),
                        actual=pair(*score) if score else None, overtime=bool(score) and score[0] == score[1]))
    return out


def movement(rows, source, market, overtime=OVERTIME_POINTS):
    """(gains by day, moved towards, moved away) over games with both lines and a model side."""
    days, towards, away = {}, 0, 0
    for r in rows:
        number, first, last = r[source][market], r['first'][market], r['last'][market]
        if None in (number, first, last):
            continue
        side = number + (overtime if market == 'total' else 0) - first
        if side == 0:
            continue
        gain = (last - first) * (1 if side > 0 else -1)
        towards, away = towards + (gain > 0), away + (gain < 0)
        days.setdefault(r['day'], []).append(gain)
    return days, towards, away


def _with_interval(days, plus, minus):
    mean, low, high = ms.day_interval(days)
    if low is None or sum(map(len, days.values())) < ms.MIN_VERDICT_N:
        return f'{ms._num(mean, 2, sign=True)} (hüküm yok: en az {ms.MIN_VERDICT_N} maç ve {ms.MIN_DAYS} gün gerekir)'
    word = plus if low > 0 else minus if high < 0 else 'ayırt edilemiyor'
    return f'{ms._num(mean, 2, sign=True)} [{ms._num(low, 2, sign=True)} ile {ms._num(high, 2, sign=True)}] → {word}'


def _upcoming(r):
    def numbers(pair):
        margin, total = (('?' if v is None else ms._num(v, sign=sign)) for v, sign in ((pair['margin'], True), (pair['total'], False)))
        return f'{margin} / {total}'
    return (f"{datetime.fromtimestamp(r['start_utc'], IST):%d.%m %H:%M} {r['home_name']}–{r['away_name']}: çizgi {numbers(r['first'])}"
            f" · resmî {numbers(r['model'])} · güç {numbers(r['rating'])}")


def roster_lines(rows, rosters, now, error=None):
    """Coverage of the last seven game days with a record, and the margin error with and without the absent players."""
    kept = {(r['game_id'], r['stage']): r for r in rosters}
    if not kept:
        return ['', 'KADRO KAYDI', '• Henüz kayıt yok.' + (f' Son hata: {error}' if error else '')]
    first = min(r['start_utc'] for r in rosters)
    started = [r for r in rows if first <= r['start_utc'] <= now]
    days = sorted({r['day'] for r in started})[-7:]
    recent = [r for r in started if r['day'] in days]
    lines = ['', 'KADRO KAYDI · ' + ('resmî NBA raporu, okunamazsa ESPN' if OFFICIAL_REPORT else 'ESPN listesi')]
    for stage, name in (('60', '60 dakika kala'), ('30', '30 dakika kala')):
        have = [kept[(r['game_id'], stage)] for r in recent if (r['game_id'], stage) in kept]
        lines.append(f"• {name}: son {len(days)} maç gününde {len(have)}/{len(recent)} maç · etkisi hesaplanan {sum(h['margin_shift'] is not None for h in have)}"
                     + (f" · resmî rapor okunan {sum(h['official_code'] == 'READ' for h in have)}" if OFFICIAL_REPORT else ''))
        both = [(r, kept[(r['game_id'], stage)]['margin_shift']) for r in started if (r['game_id'], stage) in kept and r['actual'] is not None
                and not r['overtime'] and r['rating']['margin'] is not None and kept[(r['game_id'], stage)]['margin_shift'] is not None]
        if both:
            change, plain = {}, 0.0
            for r, shift in both:
                miss = r['rating']['margin'] - r['actual']['margin']
                plain += abs(miss)
                change.setdefault(r['day'], []).append(abs(miss + shift) - abs(miss))
            total = sum(map(sum, change.values()))
            lines.append(f"  Güç ev farkı hatası, {len(both)} maç: {ms._num(plain / len(both), 2)} → eksiklerle {ms._num((plain + total) / len(both), 2)}; fark "
                         + _with_interval(change, 'eksiklerle daha uzak', 'eksiklerle daha yakın'))
    failed = sorted({r['official_code' if OFFICIAL_REPORT else 'espn_code'] for r in rosters[-20:]} - {'READ', 'CLOSED'})
    if failed or error:
        lines.append('• Son kayıtlarda okunamama nedeni: ' + ', '.join([*failed, *([error] if error else [])]))
    return lines


def render(rows, other, now, last=None, league='NBA', line_error=None, roster=()):
    done = [r for r in rows if r['actual'] is not None]
    coming = [r for r in rows if r['start_utc'] > now]
    started = [r for r in rows if r['start_utc'] <= now]
    lines = [f'OTOMATİK KARNE · {league} · yalnızca okuma',
             f"Kaydedilen maç: {len(rows)} · biten: {len(done)} · son çizgisi yakalanan: "
             f"{sum(r['closing_utc'] is not None for r in started)}/{len(started)}"]
    if other:
        lines.append(f'Başka model sürümüne ait, hesaba katılmayan: {other} maç')
    if last and last['at']:
        lines.append(f"Son çalışma: {datetime.fromtimestamp(last['at'], IST):%d.%m.%Y %H:%M} TSİ"
                     + (f" · HATA: {last['error']}" if last['error'] else ' · sorunsuz'))
    if line_error:
        lines.append(f'İddaa çizgisi son denemede okunamadı: {line_error}')
    if league != 'NBA' and not rows:
        return '\n'.join(lines + ['• Henüz kayıt yok; normal sezon maçları başlamadan en çok 10 saat önce kaydedilir.'])
    lines += ['', 'SIRADAKİ MAÇLAR · ev farkı / toplam', *(map(_upcoming, coming) if coming else ['• Henüz kayıt yok; maçlar başlamadan en çok 10 saat önce kaydedilir.'])]
    for market, name in ms.MARKETS:
        lines += ['', name]
        ready = [r for r in done if not r['overtime'] and None not in (r['rating'][market], r['first'][market], r['last'][market])]
        if ready:
            error = lambda source: ms._num(sum(abs(r[source][market] - r['actual'][market]) for r in ready) / len(ready), 2)
            lines.append(f"• Ortalama hata, {len(ready)} maç: resmî {error('model')} · güç {error('rating')} · ilk çizgi {error('first')} · son çizgi {error('last')}")
        else:
            lines.append('• Ortalama hata: bütün sayıları tam, biten maç henüz yok.')
        for source, label in SOURCES:
            days, towards, away = movement(started, source, market, OVERTIME[league])
            if days:
                lines.append(f"• Çizgi hareketi, {label} ({sum(map(len, days.values()))} maç): modele doğru {towards}, tersine {away}; ortalama "
                             + _with_interval(days, 'çizgi modele doğru kayıyor', 'çizgi modelden uzaklaşıyor'))
    lines += roster
    if league != 'NBA':
        lines += ['', 'Yukarıdaki açıklama burada da geçerlidir. Çizgi: yalnızca İddaa bülteni.' + (' EuroCup güç modeli geçmiş ölçümü geçemedi; burada yalnızca sınanıyor.' if league == 'EUROCUP' else '')]
    return '\n'.join(lines + ([] if league != 'NBA' else ['', 'Çizgi hareketi artıysa model piyasadan önce bir şey görmüş olabilir; çizgi hareketi tek başına kâr kanıtı değildir. Normal sürede biten maçlar sayılır; '
                              'sakatlıklar yalnızca KADRO KAYDI satırlarında hesaba katılır. Resmî tahmin değildir. NOT_CALIBRATED.']))


def build(worker, store, now):
    from verified_analysis import MODEL_DIGEST
    stored = [r for r in worker.notebook.rows() if league_of(r['game_id']) == 'NBA']
    past = [r['day'] for r in stored if r['start_utc'] <= now]
    if past and store.missing_days(date.fromisoformat(max(past)) + timedelta(days=1)):
        return 'OTOMATİK KARNE: son maç sonuçları henüz okunmadı; birkaç dakika sonra yeniden deneyin.'
    games = store.schedule()
    rows = joined(stored, games, MODEL_DIGEST)
    watch = getattr(worker, 'roster', None)
    roster = []
    if watch is not None:
        kept = worker.notebook.rosters()
        roster = roster_lines(rows, kept, now, watch.error) + candidate.lines(rows, kept, {g['id']: g.get('final') for g in games})
    return render(rows, len(stored) - len(rows), now, worker.last, roster=roster)


def build_europe(worker, league, now, store=None):
    from verified_analysis import MODEL_DIGEST
    stored = [r for r in worker.notebook.rows() if league_of(r['game_id']) == league]
    try:
        games = (store or es.shared_store(league)).current(now) if any(r['start_utc'] <= now for r in stored) else []
    except ValueError:
        return f'OTOMATİK KARNE · {league}: son maç sonuçları okunamadı; birkaç dakika sonra yeniden deneyin.'
    rows = joined(stored, games, MODEL_DIGEST)
    return render(rows, len(stored) - len(rows), now, worker.last, league, worker.line_error)


async def telegram_command(update, context):
    def prepare(bot_data):
        worker, store = bot_data.get('auto_analysis'), bot_data.get('strength_store')
        if worker is None or store is None:
            return None
        now, europe = int(time.time()), bot_data.get('auto_europe') or {}
        return lambda: '\n\n'.join([build(worker, store, now), *(build_europe(w, league, now) for league, w in europe.items())])
    await answer(update, context, COMMAND, 'OTOMATİK KARNE', _RUNNING, prepare)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
