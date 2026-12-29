"""Faz 4 steps 2-3: read-only production reader, U/D status and the analysis-scope (coverage) report.

/kalibrasyon NBA|EUROLEAGUE|EUROCUP [GG.AA.YYYY GG.AA.YYYY]

Reads the production archive (SQLite mode=ro, query_only, through RuntimeLedgerReports) for the frozen
MODEL_DIGEST only, turns each sealed forecast into a guard record and reports U with the guard's own rule
(calibration_guard.faz4_fit_status). D needs a registered plan (step 3); until then it is not defined.

Plan registration (step 3, decision 29.12.2026): the registration file sits next to this module
(REGISTRATION_FILE) and is outside the two sealed files (calibration_guard.py, faz4_reader.py), so adding it
does not change the seal. Missing file: NOT_REGISTERED, as before. Present file: it must validate
(policy unchanged, registration clock real and past, both implementation hashes equal); a file that does not
validate is REJECTED with its code and neither D nor the scope rule is applied. With a valid plan, D and the
coverage scope start at the registration time; fixtures starting earlier are counted apart, never as missed.

Model input time (decision 29.12.2026): a sealed ``input_clocks`` list also holds the post-forecast fixture
re-check. Receipts observed at or before ``prediction_generated_at_utc`` count as model inputs; later ones are
counted as post-forecast checks and must precede the seal. The split follows the analysis code's order; the
seal has no separate model-input field, and every report says so.

Coverage (decision 29.12.2026): the day's fixture list is fetched on demand and never stored. Europe uses the
official season catalog (one request); NBA uses the ESPN scoreboard, at most 14 TSI days per run. Because no
ABSTAIN journal is kept (Faz 2.6), a fixture without a seal cannot be told apart as ABSTAIN, too late or not
tried; it is reported as such. The coverage window's source statuses are information only; U is changed
only by the per-candidate cancellation check below, which does not depend on the window.

Model history (decision 29.12.2026): the seal's ``history`` holds the exact last-ten games the model used
(series[side].game_ids). Each side needs at least six game ids, consistent with n_games and with one
provider-id entry per game; the target may appear in neither the game ids nor the provider ids. Missing
evidence excludes the record; it is never taken as a pass.

Result status: FINAL with a verified regulation result, otherwise PENDING_RESULT. NBA: every unsettled U
candidate (started or not) is checked on the ESPN scoreboard of its own date; STATUS_CANCELED makes it
OFFICIALLY_CANCELLED (source ESPN, verified at the receipt's observation time) and the next candidate moves
up; postponed or any other status stays PENDING_RESULT. Europe: the catalog read here has no verified
cancellation field, so nothing is cancelled. Nothing is written: no archive, no /data, no forecast.
"""
import asyncio
from collections import Counter
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
import threading
import time
from zoneinfo import ZoneInfo

from hybrid_engine import calibration_guard as cg
from hybrid_engine.runtime_reports import RuntimeLedgerReports

LOG = logging.getLogger(__name__)
REGISTRATION_FILE = Path(__file__).with_name('faz4_plan_registration.json')
COMMAND = 'kalibrasyon'
LEAGUES = ('NBA', 'EUROLEAGUE', 'EUROCUP')
IST = ZoneInfo('Europe/Istanbul')
NBA_MAX_DAYS = 14
TIMEOUT_SECONDS = 25
USAGE = f'Kullanım: /{COMMAND} NBA|EUROLEAGUE|EUROCUP [GG.AA.YYYY GG.AA.YYYY] (NBA için en fazla {NBA_MAX_DAYS} gün)'
HISTORY_NOTE = ('Geçmiş kanıtı (mühürden): modelin kullandığı maç listesi; takım başına en az 6 maç kimliği, '
                'hedef maç ne maç kimliklerinde ne kaynak kimliklerinde.')
INPUT_SPLIT_NOTE = ('Makbuz zamanı (kod sırasından): tahmin anında ya da öncesinde gözlenen makbuzlar model girdisi sayıldı; '
                    'mühürde ayrı bir model girdisi alanı yok.')
CANCELLED_STATUSES = ('STATUS_CANCELED', 'STATUS_CANCELLED')
MIN_HISTORY_GAMES = 6
NO_SEAL = 'NO_SEAL_ABSTAIN_LATE_OR_NOT_TRIED'
_RUNNING = threading.Lock()


class Faz4Reader(RuntimeLedgerReports):
    """The runtime reader, keeping the sealed fields a guard record needs (no extra read)."""

    def __init__(self, path):
        super().__init__(path)
        self.extras = {}

    def _forecast_item(self, row, **kw):
        item, p = super()._forecast_item(row, **kw)
        clocks = p.get('input_clocks') or []
        history = p.get('history') if isinstance(p.get('history'), dict) else {}
        self.extras[(row[0], row[1], row[2])] = dict(
            created_at_utc=p.get('created_at_utc'),
            observed=[c.get('observed_at_utc') for c in clocks if isinstance(c, dict)],
            history={side: history.get(side) if isinstance(history.get(side), dict) else {} for side in ('home', 'away')})
        return item, p


def history_evidence(item, history):
    """(sorted model training ids, None) or (None, exclusion code): the seal's own last-ten game lists."""
    ids, provider_ids = set(), set()
    for side in ('home', 'away'):
        h = history.get(side) or {}
        games, providers, n = h.get('game_ids'), h.get('provider_game_ids'), h.get('n_games')
        if (not isinstance(games, list) or len(games) < MIN_HISTORY_GAMES or type(n) is not int or n != len(games)
                or len(set(games)) != len(games) or not all(isinstance(g, str) and g for g in games)
                or not isinstance(providers, list) or len(providers) != len(games)):
            return None, 'MODEL_HISTORY_EVIDENCE_MISSING'
        ids.update(games)
        for entry in providers:
            provider_ids.update(str(v) for v in (entry if isinstance(entry, list) else [entry]))
    if item['fixture_id'] in ids or provider_ids & {str(v) for v in item.get('provider_fixture_ids') or []}:
        return None, 'TARGET_IN_MODEL_HISTORY'
    return sorted(ids), None


def guard_record(item, extra):
    """(guard record, None) or (None, exclusion code); nothing is defaulted."""
    generated = item.get('prediction_generated_at_utc')
    if type(generated) is not int:
        return None, 'PREDICTION_TIME_MISSING'
    winner = item.get('winner')
    if not isinstance(winner, list) or len(winner) != 3:
        return None, 'WINNER_FIELD_MISSING'
    total = ((item.get('intervals') or {}).get('markets') or {}).get('TOTAL')
    if not isinstance(total, dict) or any(k not in total for k in cg.FAZ4_PLAN_DEFAULTS['pit_levels']):
        return None, 'TOTAL_INTERVALS_MISSING'
    observed = extra['observed']
    if not observed or any(type(o) is not int for o in observed):
        return None, 'INPUT_CLOCKS_INVALID'
    model_inputs = [o for o in observed if o <= generated]
    post = [o for o in observed if o > generated]
    if not model_inputs:
        return None, 'NO_MODEL_INPUT_RECEIPT'
    if type(extra['created_at_utc']) is not int or any(o > extra['created_at_utc'] for o in post):
        return None, 'POST_FORECAST_RECEIPT_AFTER_SEAL'
    training_ids, code = history_evidence(item, extra['history'])
    if code:
        return None, code
    actual = item.get('actual')
    record = dict(fixture_id=item['fixture_id'], league=item['league'], season=item['season'],
                  model_digest=item['model_digest'], snapshot_sha256=item['snapshot_sha256'],
                  probabilities=list(winner), total_quantiles={k: total[k] for k in cg.FAZ4_PLAN_DEFAULTS['pit_levels']},
                  prediction_utc=generated, tipoff_utc=item['fixture_start_utc'],
                  inputs_available_max_utc=max(model_inputs), post_forecast_receipts=len(post),
                  model_fit_cutoff_utc=generated,           # no fitted parameters: last-ten means at prediction time
                  model_training_ids=training_ids, data_class='REAL_CAPTURED_PREMATCH',
                  result_status='FINAL' if actual is not None else 'PENDING_RESULT',
                  label_available_utc=item.get('label_available_utc') if actual is not None else None,
                  outcome=None if actual is None else 0 if actual[0] > actual[1] else 1 if actual[0] == actual[1] else 2,
                  actual_total=None if actual is None else int(sum(actual)),
                  provider_fixture_ids=list(item.get('provider_fixture_ids') or []))
    return record, None


def read_records(path, league):
    """Guard records of the frozen digest for one league, the exclusion counts and post-forecast receipt count."""
    reader = Faz4Reader(path)
    report = reader.read(league, fit=cg.FAZ4_PLAN_DEFAULTS['model_digest'])
    if report.get('status') not in ('VERIFIED_LIVE_REPORT',):
        raise ValueError('FAZ4_ARCHIVE_NOT_VERIFIED:' + str(report.get('status')))
    records, excluded = [], Counter()
    for item in report.get('forecasts', []):
        record, code = guard_record(item, reader.extras[(item['league'], item['fixture_id'], item['model_digest'])])
        if record is not None and record['prediction_utc'] < cg.FAZ4_PLAN_DEFAULTS['production_start_utc']:
            record, code = None, 'BEFORE_PRODUCTION_START'
        if code:
            excluded[code] += 1
        else:
            records.append(record)
    return records, excluded


# --- coverage -------------------------------------------------------------------------------
def scope_days(first, last):
    days = []
    while first <= last:
        days.append(first)
        first += timedelta(days=1)
    return days


def nba_schedule(fetch, days):
    """ESPN scoreboard rows of the TSI days: event id, start, regular season, source status."""
    from nba_command import utc_dates_for_turkey_day
    from verified_history import checked_fetch
    wanted = {d.isoformat() for d in days}
    rows = {}
    for utc_date in sorted({u for d in days for u in utc_dates_for_turkey_day(d.isoformat())}):
        url = ('https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='
               + utc_date.replace('-', '') + '&limit=1000')
        receipt = checked_fetch(fetch, 'ESPN', url)
        for event in receipt['document'].get('events') or []:
            start = datetime.fromisoformat(event['date'].replace('Z', '+00:00'))
            if start.astimezone(IST).date().isoformat() not in wanted:
                continue
            rows[str(event['id'])] = dict(source_id=str(event['id']), start_utc=int(start.timestamp()),
                                          regular=(event.get('season') or {}).get('type') == 2,
                                          status=((event.get('status') or {}).get('type') or {}).get('name'),
                                          observed_at_utc=receipt['observed_at_utc'])
    return list(rows.values())


def europe_schedule(fetch, league, season_start_year, days):
    """Official season catalog (one request): regular-season fixtures of the TSI days."""
    from season_archive_inventory import archive_catalog
    from verified_analysis import _europe_catalog_url
    from verified_history import checked_fetch
    from core.league_identity import resolve_league
    r = checked_fetch(fetch, 'EUROLEAGUE_LIVE', _europe_catalog_url(league, season_start_year))
    catalog = archive_catalog(r['document'], provider='EUROLEAGUE_LIVE', season_start_year=season_start_year,
                              competition_code=resolve_league(league).competition_code,
                              observed_at_utc=r['observed_at_utc'], ingested_at_utc=r['ingested_at_utc'],
                              regular_season_filter=True)
    wanted = {d.isoformat() for d in days}
    return [dict(fixture_id=f['canonical_id'], source_ids=list(f.get('provider_fixture_ids') or []),
                 start_utc=f['start_ts_utc'], regular=True, status='COMPLETED' if f['completed'] else 'NOT_COMPLETED')
            for f in catalog['payload']['fixtures']
            if datetime.fromtimestamp(f['start_ts_utc'], IST).date().isoformat() in wanted]


def load_plan(path=None):
    """dict(status='NOT_REGISTERED') | dict(status='REGISTERED', plan, registered_at_utc) | dict(status='REJECTED', code)."""
    path = REGISTRATION_FILE if path is None else path
    if not path.exists():
        return dict(status='NOT_REGISTERED')
    try:
        plan = cg.Faz4Plan.from_json(path.read_text(encoding='utf-8'))
        plan.validate()
    except (OSError, UnicodeDecodeError):
        return dict(status='REJECTED', code='PLAN_REGISTRATION_FILE_UNREADABLE')
    except ValueError as exc:
        code = str(exc)
        return dict(status='REJECTED', code=code if re.fullmatch(r'[A-Z_]{1,80}', code) else 'PLAN_REGISTRATION_FILE_INVALID')
    return dict(status='REGISTERED', plan=plan, registered_at_utc=plan.payload['registered_at_utc'])


def coverage(schedule, records, now_utc, registered_at_utc=None):
    """Eligible (regular season, already started; with a plan, also after its registration) fixtures, which
    have a seal, and why the others do not."""
    sealed_ids = {r['fixture_id'] for r in records}
    sealed_sources = {s for r in records for s in r['provider_fixture_ids']}
    started = [row for row in schedule if row['regular'] and row['start_utc'] <= now_utc]
    before = [row for row in started if registered_at_utc is not None and row['start_utc'] <= registered_at_utc]
    eligible = [row for row in started if row not in before]
    reasons = Counter()
    analysed = 0
    for row in eligible:
        if row.get('fixture_id') in sealed_ids or row.get('source_id') in sealed_sources or \
                set(row.get('source_ids') or []) & sealed_sources:
            analysed += 1
        elif row['status'] in ('STATUS_POSTPONED',):
            reasons['SOURCE_STATUS_POSTPONED'] += 1
        elif row['status'] in ('STATUS_CANCELED', 'STATUS_CANCELLED'):
            reasons['SOURCE_STATUS_CANCELLED'] += 1
        else:
            reasons[NO_SEAL] += 1
    return dict(eligible=len(eligible), analysed=analysed, not_analysed=len(eligible) - analysed,
                reasons=dict(sorted(reasons.items())), before_registration=len(before),
                non_regular=sum(1 for row in schedule if not row['regular']),
                not_started=sum(1 for row in schedule if row['regular'] and row['start_utc'] > now_utc))


def _split(records, plan, asof_utc):
    if plan is None:
        return cg.faz4_fit_status(records, asof_utc=asof_utc)
    return cg.faz4_split(records, plan, asof_utc=asof_utc)


def check_nba_cancellations(records, fetch, now_utc, plan=None):
    """Every unsettled U candidate (and, with a plan, every unsettled D record), started or not, on the ESPN
    scoreboard of its own TSI date.

    STATUS_CANCELED -> OFFICIALLY_CANCELLED (source and receipt time kept); the next candidate then enters U
    and is checked too. Postponed, missing or any other status stays PENDING_RESULT. Returns
    (checked candidates, cancelled, latest receipt time)."""
    checked, days, latest = set(), {}, now_utc
    while True:
        status = _split(records, plan, latest)['NBA']
        todo = [r for r in status['fit'] + status.get('audit_unsettled', [])
                if r['result_status'] == 'PENDING_RESULT' and r['fixture_id'] not in checked]
        if not todo:
            return len(checked), sum(r['result_status'] == 'OFFICIALLY_CANCELLED' for r in records), latest
        for r in todo:
            day = datetime.fromtimestamp(r['tipoff_utc'], IST).date()
            if day not in days:
                days[day] = {row['source_id']: row for row in nba_schedule(fetch, [day])}
            checked.add(r['fixture_id'])
            row = next((days[day][i] for i in r['provider_fixture_ids'] if i in days[day]), None)
            if row is not None and row['status'] in CANCELLED_STATUSES:
                r.update(result_status='OFFICIALLY_CANCELLED', label_available_utc=None,
                         cancellation_source='ESPN_SCOREBOARD_EVENT_' + row['source_id'],
                         cancellation_verified_at_utc=row['observed_at_utc'])
                latest = max(latest, row['observed_at_utc'])


# --- report ---------------------------------------------------------------------------------
def build(path, league, fetch, *, first=None, last=None, now_utc=None):
    now_utc = int(time.time()) if now_utc is None else now_utc
    records, excluded = read_records(path, league)
    registration = load_plan()
    plan = registration.get('plan')
    registered_at = registration.get('registered_at_utc')
    if league != 'NBA':
        cancellation = dict(performed=False, reason='NO_VERIFIED_CANCELLATION_FIELD_IN_CATALOG')
    elif fetch is None:
        cancellation = dict(performed=False, reason='SOURCE_ACCESS_NOT_CONFIGURED')
    else:
        checked, cancelled, now_utc = check_nba_cancellations(records, fetch, now_utc, plan)
        cancellation = dict(performed=True, checked=checked, cancelled=cancelled)
    status = _split(records, plan, now_utc)[league]
    report = dict(league=league, model_digest=cg.FAZ4_PLAN_DEFAULTS['model_digest'],
                  plan=dict(status=registration['status'], registered_at_utc=registered_at, code=registration.get('code')),
                  audit=None if plan is None else dict(
                      start_after_utc=status['audit_start_after_utc'], settled=len(status['audit_settled']),
                      pending=status['audit_pending'], gap=status['gap'], fit_before_plan=status['fit_before_plan']),
                  records=len(records), excluded=dict(sorted(excluded.items())),
                  post_forecast_receipts=sum(1 for r in records if r['post_forecast_receipts']),
                  fit=dict(members=len(status['fit']), pending=status['fit_pending'], closed=status['fit_closed'],
                           closed_at_utc=status['fit_closed_at_utc'], required=cg.FAZ4_PLAN_DEFAULTS['fit_records']),
                  cancelled=status['cancelled'], cancellation=cancellation, coverage=None)
    if first is not None:
        days = scope_days(first, last)
        if league == 'NBA':
            schedule = nba_schedule(fetch, days)
        else:
            schedule = europe_schedule(fetch, league, int(cg.FAZ4_PLAN_DEFAULTS['season'][:4]), days)
        report['coverage'] = dict(first=first.isoformat(), last=last.isoformat(),
                                  **coverage(schedule, records, now_utc, registered_at))
    return report


def _day(d):
    return f'{d[8:10]}.{d[5:7]}.{d[:4]}'


def _clock(ts):
    return datetime.fromtimestamp(ts, IST).strftime('%d.%m.%Y %H:%M:%S') + ' TSİ'


def render(r):
    fit, plan, audit = r['fit'], r['plan'], r['audit']
    registered = plan['status'] == 'REGISTERED'
    plan_text = {'NOT_REGISTERED': 'plan kaydı: YOK',
                 'REGISTERED': f"plan kaydı: {_clock(plan['registered_at_utc'])} · doğrulandı (guard + okuyucu özeti)" if registered else '',
                 'REJECTED': f"plan kaydı: REDDEDİLDİ ({plan['code']}) · D ve kapsam kuralı uygulanmadı"}[plan['status']]
    if not registered:
        d_line = 'Değerlendirme seti D: geçerli plan kaydı olmadan tanımlı değil.'
    elif audit['start_after_utc'] is None:
        d_line = (f"Değerlendirme seti D: U kapanmadan açılmaz (kayıt ve U kapanışından sonraki tahminler) · "
                  f"U'da kayıttan önce üretilen: {audit['fit_before_plan']}")
    else:
        d_line = (f"Değerlendirme seti D: {_clock(audit['start_after_utc'])} sonrası · sonuçlanmış {audit['settled']} · "
                  f"sonuçlanmamış {audit['pending']} · U ile D arası (ikisine de girmeyen) {audit['gap']}")
    lines = [f"ZEYNAL | KALİBRASYON DURUMU (Faz 4) | {r['league']} | salt okunur",
             f"Model sürümü: {r['model_digest'][:8]} · {plan_text} · NOT_CALIBRATED",
             f"Okunan kayıt: {r['records']}" + (' · dışlanan: ' + ', '.join(f'{k} {v}' for k, v in r['excluded'].items())
                                               if r['excluded'] else ' · dışlanan: 0'),
             f"Uyum seti U: aday {fit['members']}/{fit['required']} · sonuçlanmamış {fit['pending']} · "
             + ('kapandı' if fit['closed'] else 'kapanmadı') + f" · doğrulanmış iptal {r['cancelled']}",
             d_line,
             HISTORY_NOTE,
             INPUT_SPLIT_NOTE + f" Tahmin sonrası kontrol makbuzu olan kayıt: {r['post_forecast_receipts']} "
             '(mühürden önce; model girdisi sayılmadı).']
    k = r['cancellation']
    if k['performed']:
        lines.append(f"İptal kontrolü (ESPN, her sonuçlanmamış U adayı{' ve D kaydı' if registered else ''} kendi tarihinde): kontrol edilen {k['checked']} · "
                     f"doğrulanmış iptal {k['cancelled']}; ertelenen ya da belirsiz olan PENDING_RESULT kaldı.")
    elif k['reason'] == 'NO_VERIFIED_CANCELLATION_FIELD_IN_CATALOG':
        lines.append('İptal kontrolü: kullanılan katalogda doğrulanmış iptal alanı yok; sonuçlanmamış adaylar '
                     'PENDING_RESULT, iptal tahmin edilmedi.')
    else:
        lines.append('İptal kontrolü yapılamadı: kaynak erişimi yapılandırılmamış; sonuçlanmamış adaylar PENDING_RESULT.')
    c = r['coverage']
    if c is None:
        lines.append(f"Kapsam: tarih aralığı verilmedi; kapsam kuralı {_clock(plan['registered_at_utc'])} kaydından itibaren yürürlükte."
                     if registered else 'Kapsam: tarih aralığı verilmedi; geçerli plan kaydı olmadan kapsam kuralı henüz yürürlükte değil.')
    else:
        limit = f' · NBA maç listesi tek çalıştırmada en fazla {NBA_MAX_DAYS} gün' if r['league'] == 'NBA' else ''
        rule = 'kapsam kuralı yürürlükte' if registered else 'geçerli plan kaydı yok; yalnızca bilgi'
        lines.append(f"Kapsam {_day(c['first'])}–{_day(c['last'])} ({rule}{limit}): uygun maç {c['eligible']} · "
                     f"analiz edilen {c['analysed']} · edilmeyen {c['not_analysed']}")
        if c['reasons']:
            names = {NO_SEAL: 'kayıt yok (ABSTAIN, geç ya da denenmedi; ABSTAIN günlüğü tutulmadığı için ayırt edilemez)',
                     'SOURCE_STATUS_POSTPONED': 'kaynakta ertelendi', 'SOURCE_STATUS_CANCELLED': 'kaynakta iptal'}
            lines.append('Nedenler: ' + ' · '.join(f'{names.get(k, k)} {v}' for k, v in c['reasons'].items()))
        lines.append(f"Normal sezon dışı: {c['non_regular']} · henüz başlamamış: {c['not_started']}"
                     + (f" · kayıttan önce başlamış: {c['before_registration']}" if registered else '') + ' (uygun sayılmadı)')
    lines.append('Kapsamdaki kaynak durumu yalnızca bilgi; U\'yu yalnızca iptal kontrolü etkiler. Salt okunur: hiçbir kayıt yazılmadı.')
    return '\n'.join(lines)


def parse_args(args):
    if len(args) not in (1, 3) or args[0].upper() not in LEAGUES:
        raise ValueError(USAGE)
    league = args[0].upper()
    if len(args) == 1:
        return league, None, None
    try:
        first, last = (datetime.strptime(a, '%d.%m.%Y').date() for a in args[1:])
    except ValueError:
        raise ValueError(USAGE) from None
    if last < first or (league == 'NBA' and (last - first).days + 1 > NBA_MAX_DAYS):
        raise ValueError(USAGE)
    return league, first, last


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
    try:
        league, first, last = parse_args(list(getattr(context, 'args', None) or []))
    except ValueError:
        await message.reply_text(USAGE)
        return
    reader = context.application.bot_data.get('accuracy_reports')
    path = getattr(reader, 'path', None)
    service = context.application.bot_data.get('verified_analysis_service')
    if path is None or (first is not None and service is None):
        await message.reply_text(f'/{COMMAND}: PRODUCTION_LEDGER_NOT_CONFIGURED; hiçbir şey yazılmadı.')
        return
    if not _RUNNING.acquire(blocking=False):
        await message.reply_text(f'/{COMMAND} zaten çalışıyor; ikinci çalıştırma başlatılmadı.')
        return

    def run():
        try:
            return render(build(path, league, getattr(service, 'fetch', None), first=first, last=last))
        finally:
            _RUNNING.release()
    future = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        text = await asyncio.wait_for(asyncio.shield(future), timeout=TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        text = f'/{COMMAND} {TIMEOUT_SECONDS} saniyede bitmedi: REPORT_TIMEOUT. Hiçbir şey yazılmadı.'
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        LOG.warning('faz4_report_failed', exc_info=True)
        text = (f'/{COMMAND} çalıştırılamadı: '
                + (str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__) + '. Hiçbir şey yazılmadı.')
    await message.reply_text(text, disable_web_page_preview=True)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler(COMMAND, telegram_command)
