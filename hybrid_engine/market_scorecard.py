"""Piyasa karnesi: is the sealed forecast closer to the result than the line sealed with it? (read-only)

/piyasa_karnesi [NBA|EUROLEAGUE|EUROCUP]

Approval: FAZ ONAY — Piyasa karnesi (02.01.2027). For every settled forecast of the production archive
with a sealed full-game line: on which side of the line did the result land, and whose error was smaller
on the same games, the model's or the line's? Rules, all fixed before the first production run:

* Line: the median of the seal's own full-game quotes (period_decision_layer.market_consensus, the rule
  behind the cards). It is the line at forecast time, not the closing line: this is not CLV.
* The model forecasts regulation time; most quotes do not state their overtime scope. The main table
  therefore uses only games decided in regulation, where both scopes give the same result. Overtime
  games are counted and shown in one separate line against the final score including overtime.
* Direction: model != line and result != line; otherwise counted as "eşit", neither hit nor miss.
* Versions are never pooled in the per-version table. The league row takes one forecast per game, the
  earliest archived one, over all versions: a record of what the bot said, not of one model.
* Intervals: Wilson 95% for hits, a day-cluster bootstrap 95% for the error difference (games of one night
  are not independent). Under MIN_VERDICT_N games there is no verdict.
* Blend (FAZ ONAY — Harman ölçümü ve Avrupa handikabı, 02.01.2027): the midpoint of model and line, weight
  one half, fixed after the first scorecard but before any midpoint number, and without trying others. If
  the midpoint misses by less than the line alone, the model carries something the line does not.
* European İddaa handicaps, also in old seals, count when handicap_orientation proves the side from the
  seal's own prices; the unused ones are counted, and NBA seals check that proof against known sides.

Nothing is fitted, written, predicted or sent to a provider. Exclusions are the pinned reader's own.
"""
import asyncio
from datetime import datetime
import logging
import random
import threading
from zoneinfo import ZoneInfo

from hybrid_engine.handicap_orientation import side_agreement, verified_handicaps
from hybrid_engine.live_evaluation import EvaluationReader, wilson
from hybrid_engine.period_decision_layer import market_consensus
from hybrid_engine.runtime_reports import REPORT_ERRORS, RuntimeLedgerReports, failure

LOG = logging.getLogger(__name__)
COMMAND = 'piyasa_karnesi'
LEAGUES = ('NBA', 'EUROLEAGUE', 'EUROCUP')
USAGE = f'Kullanım: /{COMMAND} [NBA|EUROLEAGUE|EUROCUP]'
TIMEOUT_SECONDS = 30
MIN_VERDICT_N = 30
MIN_DAYS = 10
MIN_CELL_N = 10                                    # versions with fewer games are only counted
GAP_BUCKETS = ((0, 2, '2 sayıdan az'), (2, 5, '2–5 sayı'), (5, None, '5 sayı ve üstü'))
BOOTSTRAP_DRAWS = 2000
BOOTSTRAP_SEED = 20270102
MARKETS = (('total', 'TOPLAM'), ('margin', 'HANDİKAP (ev farkı)'))
_ZONES = {'NBA': ZoneInfo('America/New_York')}
_IST = ZoneInfo('Europe/Istanbul')
_RUNNING = threading.Lock()


class ScorecardReader(EvaluationReader):
    """The bounded /accuracy read with every inherited validation; notes only the sealed lines."""

    def _note(self, row, snapshot):
        quotes, lines, agreement, offered = snapshot.get('market_snapshot') or (), {}, None, False
        try:
            lines, agreement = market_consensus(verified_handicaps(quotes)), side_agreement(quotes)
            offered = any(q['payload'].get('period') == 'FULL' and q['payload'].get('market') == 'HOME_HANDICAP'
                          for q in quotes if isinstance(q, dict) and isinstance(q.get('payload'), dict))
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        margin = lines.get('market_implied_home_margin')
        self._notes[(row[0], row[1], row[2])] = dict(total=lines.get('market_total'), margin=margin,
                                                     side_unproven=offered and margin is None, side_agreement=agreement)

    def read(self, league):
        if not self._busy.acquire(blocking=False):
            raise RuntimeError('REPORT_EVALUATION_READER_BUSY')
        try:
            self._notes, self._stats = {}, None
            report = RuntimeLedgerReports.read(self, league, summarize=False)
            if report.get('status') != 'VERIFIED_LIVE_REPORT':
                raise ValueError('PRODUCTION_VERIFIED_LIVE_REPORT_UNAVAILABLE')
            return report, dict(self._notes)
        finally:
            self._notes = {}
            self._busy.release()


def rows_from(report, notes):
    """One row per settled forecast: model, line and result for total and home margin."""
    out = []
    for f in report.get('forecasts') or []:
        if f.get('actual') is None:
            continue
        line = notes.get((f['league'], f['fixture_id'], f['model_digest']))
        if line is None:
            raise ValueError('REPORT_EVALUATION_COUNT_SET_MISMATCH')
        (ph, pa), (rh, ra), (fh, fa) = f['prediction'], f['actual'], f['final_with_ot']
        out.append(dict(
            league=f['league'], fixture_id=f['fixture_id'], model_digest=f['model_digest'],
            archived=f['first_archived_at_utc'],
            day=datetime.fromtimestamp(f['fixture_start_utc'], _ZONES.get(f['league'], _IST)).date().isoformat(),
            overtime=(fh, fa) != (rh, ra), line=line,
            model=dict(total=ph + pa, margin=ph - pa), actual=dict(total=rh + ra, margin=rh - ra),
            final=dict(total=fh + fa, margin=fh - fa)))
    return out


def hits(rows, market, result='actual'):
    """(hits, decided, equal): equal = the model or the result is exactly on the line."""
    good = decided = equal = 0
    for r in rows:
        model, actual = r['model'][market] - r['line'][market], r[result][market] - r['line'][market]
        if model == 0 or actual == 0:
            equal += 1
            continue
        decided += 1
        good += (model > 0) == (actual > 0)
    return good, decided, equal


def estimate(row, source, market):
    """Model, line, or their midpoint."""
    return (row['model'][market] + row['line'][market]) / 2 if source == 'blend' else row[source][market]


def day_interval(days):
    """(mean, low, high) of values grouped by day, resampling whole days; no interval under MIN_DAYS."""
    values = [v for group in days.values() for v in group]
    mean = sum(values) / len(values)
    if len(days) < MIN_DAYS:
        return mean, None, None
    groups, rng = [(sum(g), len(g)) for _, g in sorted(days.items())], random.Random(BOOTSTRAP_SEED)
    draws = []
    for _ in range(BOOTSTRAP_DRAWS):
        picked = rng.choices(groups, k=len(groups))
        draws.append(sum(s for s, _ in picked) / sum(n for _, n in picked))
    draws.sort()
    return mean, draws[int(.025 * BOOTSTRAP_DRAWS)], draws[int(.975 * BOOTSTRAP_DRAWS) - 1]


def difference_interval(rows, market, source='model'):
    """day_interval of |source error| - |line error|."""
    days = {}
    for r in rows:
        actual = r['actual'][market]
        days.setdefault(r['day'], []).append(abs(estimate(r, source, market) - actual) - abs(r['line'][market] - actual))
    return day_interval(days)


def cell(rows, market):
    """Everything about one market on one set of rows; games without a line are only counted."""
    lined = [r for r in rows if r['line'][market] is not None]
    regular = [r for r in lined if not r['overtime']]
    extra = [r for r in lined if r['overtime']]
    out = dict(settled=len(rows), no_line=len(rows) - len(lined), n=len(regular), overtime=len(extra),
               side_unproven=sum(bool(r['line'].get('side_unproven')) for r in rows) if market == 'margin' else 0,
               side_checks=[r['line']['side_agreement'] for r in rows if market == 'margin' and r['line'].get('side_agreement') is not None],
               overtime_hits=hits(extra, market, 'final'))
    if not regular:
        return out
    good, decided, equal = hits(regular, market)
    mae = lambda source: sum(abs(estimate(r, source, market) - r['actual'][market]) for r in regular) / len(regular)
    mean, low, high = difference_interval(regular, market)
    blend, blend_low, blend_high = difference_interval(regular, market, 'blend')
    buckets = []
    for start, stop, label in GAP_BUCKETS:
        inside = [r for r in regular if abs(r['model'][market] - r['line'][market]) >= start
                  and (stop is None or abs(r['model'][market] - r['line'][market]) < stop)]
        buckets.append((label, *hits(inside, market)[:2]))
    out.update(hits=good, decided=decided, equal=equal, wilson=wilson(good, decided), days=len({r['day'] for r in regular}),
               model_mae=mae('model'), line_mae=mae('line'), difference=mean, low=low, high=high, buckets=buckets,
               blend_mae=mae('blend'), blend=blend, blend_low=blend_low, blend_high=blend_high,
               bias=sum(r['model'][market] - r['actual'][market] for r in regular) / len(regular))
    return out


def first_per_game(rows):
    """The earliest archived forecast of each game, over all versions."""
    best = {}
    for r in sorted(rows, key=lambda r: (r['archived'], r['model_digest'])):
        best.setdefault(r['fixture_id'], r)
    return list(best.values())


def verdict(c):
    """Two plain sentences, or why there is none. Only the pre-declared intervals decide."""
    if c['decided'] < MIN_VERDICT_N or c['low'] is None:
        return f"Hüküm yok: en az {MIN_VERDICT_N} maç ve {MIN_DAYS} ayrı gün gerekir."
    low, high = c['wilson']
    side = ('Yön yazı turadan iyi.' if low > .5 else 'Yön yazı turadan kötü.' if high < .5 else
            'Yön yazı turadan ayırt edilemiyor.')
    near = ('Model sonuca piyasadan daha yakın.' if c['high'] < 0 else 'Piyasa sonuca modelden daha yakın.' if c['low'] > 0
            else 'Model ile piyasanın yakınlığı ayırt edilemiyor.')
    return side + ' ' + near


def blend_verdict(c):
    """Does the model add anything to the line? Only the midpoint's pre-declared interval decides."""
    if c['n'] < MIN_VERDICT_N or c['blend_low'] is None:
        return ''
    return ('Orta nokta piyasadan iyi: modeli katmak piyasanın hatasını azaltıyor, yani model ek bilgi taşıyor.' if c['blend_high'] < 0 else
            'Orta nokta piyasadan kötü: modeli yarı ağırlıkla katmak hatayı artırıyor.' if c['blend_low'] > 0 else
            'Modelin piyasaya bilgi katıp katmadığı ayırt edilemiyor.')


def _percent(good, n):
    return f'{good}/{n} (%{100 * good / n:.0f})' if n else '0/0'


def _num(value, digits=1, sign=False):
    return format(value, ('+' if sign else '') + f'.{digits}f').replace('.', ',')


def _market_lines(c, title):
    unproven = f"; bunların {c['side_unproven']} tanesinde handikap vardı ama hangi takıma ait olduğu doğrulanmadığı için kullanılmadı" if c['side_unproven'] else ''
    if not c['n']:
        return [f"{title}: normal sürede biten ve çizgisi kayıtlı maç yok (çizgisiz {c['no_line']}{unproven}; uzatmalı {c['overtime']})."]
    low, high = c['wilson'] or (0, 1)
    interval = (f" [{_num(c['low'], sign=True)} ile {_num(c['high'], sign=True)}]" if c['low'] is not None else '')
    lines = [f"{title} · {c['n']} maç, {c['days']} gün",
             f"• Yön tuttu: {_percent(c['hits'], c['decided'])}" + (f" · %95 aralık %{100 * low:.0f}–%{100 * high:.0f}" if c['decided'] else '')
             + (f" · eşit {c['equal']}" if c['equal'] else ''),
             f"• Ortalama hata: model {_num(c['model_mae'])} · piyasa {_num(c['line_mae'])} sayı",
             f"• Fark (model − piyasa; eksi olan model lehine): {_num(c['difference'], sign=True)}{interval}",
             f"• Orta nokta (yarı model, yarı piyasa): hata {_num(c['blend_mae'])} · piyasadan farkı {_num(c['blend'], sign=True)}"
             + (f" [{_num(c['blend_low'], sign=True)} ile {_num(c['blend_high'], sign=True)}]" if c['blend_low'] is not None else ''),
             f"• Modelin sapması: {_num(c['bias'], sign=True)} sayı (artı: fazla tahmin)",
             '• Model–çizgi farkına göre tutan: ' + ' · '.join(f'{label} {good}/{n}' for label, good, n in c['buckets'])]
    if c['overtime']:
        lines.append(f"• Uzatmaya giden {c['overtime']} maç (uzatma dahil sonuca göre): {_percent(*c['overtime_hits'][:2])}")
    if c['no_line']:
        lines.append(f"• Çizgisi kayıtlı olmayan: {c['no_line']} maç{unproven}")
    if c['side_checks']:
        lines.append(f"• İddaa handikap yönteminin denetimi: tarafı bilinen {len(c['side_checks'])} maçın {sum(c['side_checks'])} tanesinde doğru tarafı buldu")
    return lines + ['→ ' + ' '.join(filter(None, (verdict(c), blend_verdict(c))))]


def render(league, report, rows, running_digest):
    first = first_per_game(rows)
    lines = [f'PİYASA KARNESİ · {league} · yalnızca okuma',
             'Tahmin anındaki piyasa çizgisiyle karşılaştırma. Kapanış çizgisi değil (CLV_NOT_VERIFIED).',
             f"Sonuçlanan: {len(rows)} tahmin, {len(first)} maç · bekleyen {report.get('pending', 0)}"
             + (f" · açık hariç tutma listesinde {report['excluded_count']}" if report.get('excluded_count') else ''), '']
    if not rows:
        return '\n'.join(lines + ['Sonuçlanmış tahmin yok; karne çıkarılmadı.'])
    lines.append('BOTUN GEÇMİŞİ (maç başına ilk tahmin, bütün sürümler)')
    for market, title in MARKETS:
        lines += _market_lines(cell(first, market), title) + ['']
    versions = {}
    for r in rows:
        versions.setdefault(r['model_digest'], []).append(r)
    lines.append('SÜRÜM SÜRÜM (birleştirilmez)')
    small = []
    for digest, group in sorted(versions.items(), key=lambda kv: (kv[0] != running_digest, -len(kv[1]), kv[0])):
        if len(group) < MIN_CELL_N and digest != running_digest:
            small.append(len(group))
            continue
        name = digest[:8] + (' (çalışan sürüm)' if digest == running_digest else '')
        for market, title in MARKETS:
            c = cell(group, market)
            lines.append(f"• {name} · {title}: " + (
                f"{c['n']} maç · yön {_percent(c['hits'], c['decided'])} · hata model {_num(c['model_mae'])} / piyasa {_num(c['line_mae'])}"
                if c['n'] else 'çizgili ve normal sürede biten maç yok'))
    if running_digest not in versions:
        lines.append(f'• {running_digest[:8]} (çalışan sürüm): sonuçlanmış tahmin yok')
    if small:
        lines.append(f'• {len(small)} sürümde {MIN_CELL_N} tahminden az var (toplam {sum(small)}); ayrı gösterilmedi')
    lines += ['', 'Ana satırlar normal sürede biten maçlardır; piyasa çizgilerinin uzatma kapsamı çoğu teklifte yazmıyor. '
              'Betimseldir; NOT_CALIBRATED, model üstünlüğü kanıtı değildir.']
    return '\n'.join(lines)


def build(path, league):
    from verified_analysis import MODEL_DIGEST
    report, notes = ScorecardReader(path).read(league)
    return render(league, report, rows_from(report, notes), MODEL_DIGEST)


async def telegram_command(update, context):
    from hybrid_engine.manual_result_settlement import USERS_ENV, authorised_user_ids
    from hybrid_engine.predictions_command import split_plain
    message = update.effective_message
    user_id = getattr(getattr(update, 'effective_user', None), 'id', None)
    allowed = authorised_user_ids()
    if not allowed:
        await message.reply_text(f'/{COMMAND} kapalı: yetkili kullanıcı yapılandırılmadı ({USERS_ENV}).')
        return
    if user_id not in allowed:
        await message.reply_text(f'/{COMMAND} için yetkiniz yok.')
        return
    args = [a.upper() for a in (getattr(context, 'args', None) or [])]
    if len(args) > 1 or (args and args[0] not in LEAGUES):
        await message.reply_text(USAGE)
        return
    path = getattr(context.application.bot_data.get('accuracy_reports'), 'path', None)
    if path is None:
        await message.reply_text(f'/{COMMAND}: PRODUCTION_LEDGER_NOT_CONFIGURED; hiçbir şey yazılmadı.')
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text(f'/{COMMAND} zaten çalışıyor; ikinci çalıştırma başlatılmadı.')
        return

    def run():
        try:
            texts = []
            for league in args or LEAGUES:
                try:
                    texts.append(build(path, league))
                except REPORT_ERRORS as exc:            # one league's failure never hides another league
                    LOG.warning('market_scorecard_failed league=%s code=%s', league, failure(exc))
                    texts.append(f'PİYASA KARNESİ · {league}: okunamadı ({failure(exc)}). Hiçbir şey yazılmadı.')
            return texts
        finally:
            _RUNNING.release()
    future = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        texts = await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        texts = [f'/{COMMAND} {TIMEOUT_SECONDS} saniyede bitmedi: REPORT_TIMEOUT. Hiçbir şey yazılmadı.']
    for text in texts:
        for part in split_plain(text):
            await message.reply_text(part, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
