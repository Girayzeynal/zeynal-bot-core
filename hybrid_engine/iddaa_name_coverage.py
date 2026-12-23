"""On-request, read-only İddaa team-name coverage against the official club catalog.

Lists every pre-match fixture of one league in the İddaa bulletin and shows whether
each published team label resolves to exactly one official club, by the same rules
fixture matching uses (official aliases, the explicit İddaa label table). Nothing is
matched, stored or added automatically; it only shows which labels are missing.
"""
from datetime import datetime
import html
import time
from zoneinfo import ZoneInfo

from core.league_identity import normalize_name
from core.team_identity import IdentityRefusal

LEAGUES = ('EUROLEAGUE', 'EUROCUP')
IST = ZoneInfo('Europe/Istanbul')


def season_for(now):
    """European season string for a UTC timestamp (season starts in July)."""
    d = datetime.fromtimestamp(now, IST)
    year = d.year if d.month >= 7 else d.year - 1
    return f'{year}/{year+1}'


def resolve_label(label, league, season, registry, now):
    """(club code, method) or (None, refusal code); never fuzzy."""
    from hybrid_engine.europe_provider_identity import resolve_provider_name
    from hybrid_engine.iddaa_bulletin import _IDDAA_OFFICIAL_KEYS
    snapshot = dict(league=league, season=season)
    try:
        team = resolve_provider_name(label, snapshot, registry, now)
        return team.provider_ids[0][1], 'CATALOG'
    except IdentityRefusal as exc:
        refusal = str(exc)
    except (ValueError, KeyError, TypeError):
        return None, 'NAME_INVALID'
    mapped = _IDDAA_OFFICIAL_KEYS.get((league, normalize_name(label)))
    if mapped is None:
        return None, refusal
    try:
        team = resolve_provider_name(mapped, snapshot, registry, now)
        return team.provider_ids[0][1], 'IDDAA_TABLE'
    except (IdentityRefusal, ValueError, KeyError, TypeError) as exc:
        return None, 'IDDAA_TABLE_' + str(exc)[:60]


def coverage(league, *, bulletin, fetcher, clock=time.time, season=None):
    league = str(league).upper()
    if league not in LEAGUES:
        return dict(status='LEAGUE_NOT_SUPPORTED', league=league)
    now = int(clock())
    season = season or season_for(now)
    from hybrid_engine.europe_market_identity import _bundle
    from hybrid_engine.europe_provider_identity import catalog_registry
    try:
        bundle = _bundle(league, season, now, fetcher)
        registry, _, asof = catalog_registry(league, season, bundle)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, IdentityRefusal):
        return dict(status='OFFICIAL_CATALOG_UNAVAILABLE', league=league, season=season)
    events, failure = bulletin.league_events(league)
    if failure:
        return dict(status='IDDAA_UNAVAILABLE', league=league, season=season, iddaa_code=failure)
    rows = []
    for e in events:
        row = dict(start=e['start'], home=e['home'], away=e['away'])
        for side in ('home', 'away'):
            code, how = resolve_label(e[side], league, season, registry, asof)
            row[side + '_code'] = code
            row[side + '_how'] = how
        rows.append(row)
    labels = {}
    for r in rows:
        for side in ('home', 'away'):
            if r[side + '_code'] is None:
                labels[r[side]] = r[side + '_how']
    return dict(status='OK', league=league, season=season, fixtures=rows, unresolved=labels,
                resolved_labels=sum(r[s + '_code'] is not None for r in rows for s in ('home', 'away')),
                total_labels=2 * len(rows))


def render(report):
    league = report.get('league', '?')
    if report['status'] == 'LEAGUE_NOT_SUPPORTED':
        return 'Kullanım: /eslesme EUROLEAGUE veya /eslesme EUROCUP'
    head = f'İddaa ad eşleşme raporu · {league} {report.get("season", "")}'
    if report['status'] == 'OFFICIAL_CATALOG_UNAVAILABLE':
        return head + '\nResmî kulüp kataloğu alınamadı; eşleşme değerlendirilmedi.'
    if report['status'] == 'IDDAA_UNAVAILABLE':
        return head + '\nİddaa bülteni okunamadı: ' + html.escape(report['iddaa_code'])
    lines = [head, f'Bültende başlamamış maç: {len(report["fixtures"])} | '
                   f'çözülen ad: {report["resolved_labels"]}/{report["total_labels"]}']
    for r in report['fixtures']:
        when = datetime.fromtimestamp(r['start'], IST).strftime('%d.%m %H:%M')
        side = []
        for s in ('home', 'away'):
            code = r[s + '_code']
            mark = (code + (' (tablo)' if r[s + '_how'] == 'IDDAA_TABLE' else '')) if code else 'EŞLEŞMEDİ'
            side.append(f'{html.escape(r[s])} → {mark}')
        lines.append(f'{when} TSİ · ' + ' – '.join(side))
    if report['unresolved']:
        lines.append('Resmî kulübe çözülemeyen İddaa adları:')
        for label, why in sorted(report['unresolved'].items()):
            lines.append(f'• {html.escape(label)} ({html.escape(str(why))})')
    else:
        lines.append('Bu ligin bültendeki bütün takım adları resmî kulüplere çözülüyor.')
    lines.append('Salt okunur rapor: hiçbir ad otomatik eklenmedi, tahmin veya arşiv değişmedi. '
                 'Saat uyumu bu raporda kontrol edilmez.')
    return '\n'.join(lines)


async def telegram_command(update, context):
    import asyncio
    from tempfile import TemporaryDirectory
    from hybrid_engine import europe_market_identity as emi
    from hybrid_engine.iddaa_bulletin import Bulletin
    from hybrid_engine.predictions_command import split_plain
    args = context.args or []
    if len(args) != 1 or args[0].upper() not in LEAGUES:
        await update.effective_message.reply_text('Kullanım: /eslesme EUROLEAGUE veya /eslesme EUROCUP',
                                                  parse_mode=None)
        return
    fetcher = emi._live_fetcher
    if fetcher is None:
        text = 'Resmî kulüp kataloğu bu süreçte etkin değil; rapor üretilmedi.'
    else:
        with TemporaryDirectory(prefix='zeynal-iddaa-coverage-') as root:
            try:
                report = await asyncio.wait_for(asyncio.to_thread(
                    coverage, args[0], bulletin=Bulletin(root), fetcher=fetcher), timeout=20)
                text = render(report)
            except asyncio.TimeoutError:
                text = 'İddaa ad eşleşme raporu zaman aşımına uğradı; hiçbir şey değiştirilmedi.'
    for part in split_plain(text, limit=3200):
        await update.effective_message.reply_text(part, parse_mode=None)


def command_handler():
    from telegram.ext import CommandHandler
    return CommandHandler('eslesme', telegram_command)
