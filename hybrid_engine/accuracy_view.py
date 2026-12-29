"""Version-separated text view of an already computed /accuracy report.

Display only: every number shown here is read from the report that the
pinned reader and ``live_metrics`` produced. Nothing is predicted, measured,
recomputed, calibrated or written. Different MODEL_DIGEST versions are never
pooled, and another version's results are never presented as the running
version's performance.
"""
from datetime import datetime
import time
from zoneinfo import ZoneInfo

IST = ZoneInfo('Europe/Istanbul')
MAX_PAST_VERSIONS = 10
VERSION_NOTE = ('Sürüm ayrımı: her blok tek bir MODEL_DIGEST sürümüdür. Sürümlerin değerleri '
                'toplanamaz ve birbirinin yerine geçmez; aynı maç birden fazla sürümde yer alabilir.')
CLOSING = 'Araştırma backtestleri dahil değil. Bu değerler model üstünlüğü veya güven yüzdesi değildir.'


def _day(ts):
    return datetime.fromtimestamp(ts, IST).strftime('%d.%m.%Y')


def _archive_range(stamps):
    if not stamps:
        return 'tahmin arşiv tarihi: bilinmiyor'
    first, last = _day(min(stamps)), _day(max(stamps))
    return f'tahmin arşiv tarihi: {first}' + ('' if first == last else f' – {last}')


def _rows(report, group):
    key = (group['league'], group['model_digest'])
    return [r for r in report.get('forecasts', []) if (r.get('league'), r.get('model_digest')) == key]


def _archive_stamps(report, group):
    """Forecast archive times (created_utc) of every forecast of this version,
    settled or pending; result times are never used."""
    return [r['created_utc'] for r in _rows(report, group) if type(r.get('created_utc')) is int]


def _pending(report, group):
    return sum(r.get('actual') is None for r in _rows(report, group))


def _wilson(interval):
    try:
        low, high = interval
        return f'[{low:.3f}, {high:.3f}]'
    except (TypeError, ValueError):
        return 'yok'


def _period_line(title, cells, settled):
    if not cells:
        return f'{title}: çeyrek tahmini olan kayıt yok (sonuçlanmış {settled})'
    counts = {c['n'] for c in cells.values()}
    if len(counts) == 1:
        n = counts.pop()
        values = ' | '.join(f"{k} {v['mae']:.2f}" for k, v in cells.items())
        return f'{title} (çeyrek tahmini olan {n} / sonuçlanmış {settled}): {values}'
    values = ' | '.join(f"{k} {v['mae']:.2f} (n={v['n']})" for k, v in cells.items())
    return f'{title} (sonuçlanmış {settled}): {values}'


def _detail(report, group, interval_note=None):
    d = group['details']
    settled = group['n']
    lines = [f"{_archive_range(_archive_stamps(report, group))} | sonuç bekleyen: {_pending(report, group)}",
             f"Sonuçlanmış n={settled} | MAE {group['team_mae']:.2f} | RMSE {group['team_rmse']:.2f} | "
             f"Toplam MAE {group['total_mae']:.2f} | Takım skoru bias {d['team_scores']['bias']:+.2f} | "
             f"Toplam RMSE {d['total']['rmse']:.2f}"]
    if 'winner' in d:
        w = d['winner']
        lines.append(f"Ham olasılık ölçümü: n={w['n']} | Brier {w['brier']:.4f} | Log loss {w['log_loss']:.4f}")
    total = d.get('coverage', {}).get('markets', {}).get('TOTAL', {})
    for name, label in (('P25_P75', 'P25–P75'), ('P05_P95', 'P05–P95')):
        c = total.get(name)
        if c:
            lines.append(f"Toplam {label}: {c['hits']}/{c['n']} kapsandı | aralığı olan {c['n']} / "
                         f"sonuçlanmış {settled} | gözlenen {c['observed_coverage']:.3f} | "
                         f"Wilson95 {_wilson(c.get('wilson_95'))}")
        elif interval_note:
            lines.append(f'Toplam {label}: {interval_note}')
        else:
            lines.append(f'Toplam {label}: aralık verisi yok (sonuçlanmış {settled}); kapsama hesaplanmadı.')
    score = d.get('interval_scores', {}).get('TOTAL', {}).get('P05_P95')
    if score:
        lines.append(f"Toplam %90 interval skoru {score['mean_interval_score']:.2f} (n={score['n']}; "
                     'düşük daha iyi; güven endeksi değil)')
    lines.append(_period_line('Takım/periyot MAE', d.get('periods') or {}, settled))
    lines.append(_period_line('Çeyrek toplamı MAE', d.get('period_totals') or {}, settled))
    lines.append('NOT_CALIBRATED | Kalibrasyon eğitimi yapılmadı; az örnek güven kanıtı değildir.')
    return lines


def _summary(report, group):
    return (f"{group['model_digest'][:8]} · {group['model_version'][:60]} · "
            f"{_archive_range(_archive_stamps(report, group))} · n={group['n']} | "
            f"MAE {group['team_mae']:.2f} | RMSE {group['team_rmse']:.2f} | Toplam MAE {group['total_mae']:.2f}")


def _latest(report, group):
    stamps = _archive_stamps(report, group)
    return (max(stamps) if stamps else -1, group['model_digest'])


def exclusion_lines(report):
    """Explicit-exclusion notice; empty when the report is complete. Shown before any metric."""
    if not report.get('exclusions_present'):
        return []
    rows = report.get('exclusions') or []
    per_league = {}
    for r in rows:
        per_league.setdefault(r['league'], {}).setdefault(r['model_digest'][:8], 0)
        per_league[r['league']][r['model_digest'][:8]] += 1
    detail = ' | '.join(
        f"{league} {sum(v.values())} (" + ', '.join(f'{m} {n}' for m, n in sorted(v.items(), key=lambda kv: (-kv[1], kv[0]))) + ')'
        for league, v in sorted(per_league.items()))
    return [f"KISMİ RAPOR ({report.get('report_completeness')}): Bu rapor tam arşiv performansı değildir. "
            f"Açık hariç tutma listesindeki {report.get('excluded_count')} kayıt hesaplamaya alınmadı: sonuç satırında "
            "resmî maç verisi boş (REPORT_NATIVE_FINAL_REQUIRED/NO_FIXTURE_MATCH:EMPTY_PAYLOAD); kayıtlar değiştirilmedi.",
            f"Hariç tutulan (lig · sürüm): {detail}"]


def count_lines(report):
    """Archive, in-report and excluded counts kept apart (records and matches separately).

    'Archive' means the committed (receipt-confirmed) forecasts the reader reads: the
    ones in the report plus the explicit exclusions. Counting only; metrics untouched.
    """
    forecasts = report.get('forecasts') or []
    excluded = report.get('exclusions') or []
    groups = report.get('groups') or []
    in_fix = {(f['league'], f['fixture_id']) for f in forecasts}
    ex_fix = {(e['league'], e['fixture_id']) for e in excluded}
    versions = {(f['league'], f['model_digest']) for f in forecasts} | {(e['league'], e['model_digest']) for e in excluded}
    settled_versions = len({(g['league'], g['model_digest']) for g in groups})
    lines = [f"Arşivdeki makbuzlu tahmin kaydı: {len(forecasts) + len(excluded)} | maç: {len(in_fix | ex_fix)} | "
             f"lig·sürüm çifti: {len(versions)}"]
    if excluded:
        lines.append(f"Rapor kapsamındaki tahmin kaydı: {len(forecasts)} | maç: {len(in_fix)} | "
                     f"sonucu beklenen tahmin: {report['pending']}")
        lines.append(f"Hariç tutulan tahmin kaydı: {len(excluded)} | maç: {len(ex_fix)}")
    else:
        lines.append(f"Tamamı rapor kapsamında | sonucu beklenen tahmin: {report['pending']}")
    lines.append(f"Sonuçlanmış tahmini olan lig·sürüm çifti: {settled_versions} (aşağıdaki metrik blokları bu çiftlerindir; aynı MODEL_DIGEST her ligde ayrı sayılır)")
    return lines


# Shown instead of "aralık verisi yok" when the PR-6b block is part of the same reply
# (approved wording 28.12.2026; made version-specific 30.12.2026, Faz 4 step 4). The pinned metric code
# reads a top-level ``intervals`` field. Seals of the single coupled simulation (from 954b2082) write it
# and the pinned code then shows coverage itself, so this note appears only for a version whose settled
# records lack the field; PR-6b measures those from total_quantiles.
LIVE_INTERVAL_NOTE = ('bu sürümün kayıtlarında üst düzey `intervals` alanı yok. '
                      'Toplam skor aralık kapsaması, `prediction.simulation.total_quantiles` '
                      'alanından hesaplanır (PR-6b bölümü).')


# The pinned render_summary shows the first 12 groups with a "league · Sonuç n · Gün kümesi d"
# heading. This view keeps the same groups, order, case lines and shares, and only adds the
# version identity to each heading plus a count of the groups left out.
ERROR_REVIEW_GROUPS = 12


def _error_review_heading(group):
    cohort = group['cohort']
    return (f"{cohort['league']} · {cohort['model_digest'][:8]} · {str(cohort['model_version'])[:100]} · "
            f"Sonuç {group['n']} · Gün kümesi {group['day_clusters']}")


def _error_review_coverage(report, forecasts):
    """How many settled report records the pinned review covers; the rest are counted, never explained."""
    settled = {(f['model_digest'], f['fixture_id']): f for f in forecasts if f.get('actual') is not None}
    covered = {(g['cohort']['model_digest'], c['fixture_id']) for g in report['groups'] for c in g['cases']}
    if not covered <= settled.keys():
        raise ValueError('ERROR_REVIEW_COVERAGE_MISMATCH')
    outside = [f for k, f in settled.items() if k not in covered]
    line = f"Hata incelemesi kapsamı: {len(settled) - len(outside)}/{len(settled)} sonuçlanmış kayıt"
    if outside:
        no_clock = sum(type(f.get('prediction_generated_at_utc')) is not int for f in outside)
        line += f" · dışarıda {len(outside)} (tahmin zamanı alanı yok {no_clock} · diğer {len(outside) - no_clock})"
    return line


def render_error_review(report, forecasts=None):
    """``forecast_error_review.render_summary`` with each group's MODEL_DIGEST and model version.

    With ``forecasts`` (the report rows the review read), a coverage line counts the settled
    records the review covers and those it leaves out.
    """
    lines = ['HATA İNCELEMESİ | Normal süre | Salt okunur']
    for group in report['groups'][:ERROR_REVIEW_GROUPS]:
        if not group['n']:
            continue
        lines.append(_error_review_heading(group))
        for case in group['cases'][:3]:
            lines.append(f"{case['home']} – {case['away']} | Toplam hata {case['signed_total_error']:+.2f}")
        if group['top_three_squared_error_share'] is not None:
            lines.append(f"İlk {min(3, group['n'])} sapmanın kare hata payı: "
                         f"%{100 * group['top_three_squared_error_share']:.1f} (güven yüzdesi değil)")
    hidden = [g for g in report['groups'][ERROR_REVIEW_GROUPS:] if g['n']]
    if hidden:
        lines.append(f"… gösterilmeyen {len(hidden)} grup ({sum(g['n'] for g in hidden)} sonuçlanmış kayıt)")
    if forecasts is not None:
        lines.append(_error_review_coverage(report, forecasts))
    lines.append('Sapmaların nedeni henüz kanıtlanmadı; kayıtlar değiştirilmedi, otomatik kalibrasyon yapılmadı.')
    return '\n'.join(lines)


def render_versioned_accuracy(report, running_digest, interval_note=None):
    """Render ``report`` with the running MODEL_DIGEST separated from past versions."""
    from ledger_reports import render_accuracy
    if report.get('status') != 'VERIFIED_LIVE_REPORT':
        return render_accuracy(report)
    groups = report['groups']
    lines = ['ZEYNAL | DOĞRULANMIŞ CANLI PERFORMANS | Normal süre', *count_lines(report), VERSION_NOTE]
    lines.extend(exclusion_lines(report))
    if not groups:
        lines.append('Doğrulanmış sonuç: 0. Başarı oranı ve kalibrasyon hesaplanamadı.')
    leagues = list(dict.fromkeys(g['league'] for g in groups))
    for league in leagues:
        mine = [g for g in groups if g['league'] == league]
        running = [g for g in mine if running_digest and g['model_digest'] == running_digest]
        past = sorted((g for g in mine if g not in running), key=lambda g: _latest(report, g), reverse=True)
        lines.append('')
        if not running_digest:
            lines.append(f'{league} · ÇALIŞAN SÜRÜM belirlenemedi; hiçbir sürüm çalışan sürüm olarak gösterilmedi.')
        elif running:
            for g in running:
                lines.append(f"{league} · ÇALIŞAN SÜRÜM {g['model_digest'][:8]} · {g['model_version'][:100]}")
                lines.extend(_detail(report, g, interval_note))
        else:
            lines.append(f'{league} · ÇALIŞAN SÜRÜM {running_digest[:8]}: henüz sonucu doğrulanmış tahmini yok. '
                         'Aşağıdaki değerler çalışan sürümün performansı değildir.')
            if past:
                g = past.pop(0)
                lines.append(f"{league} · SON SONUÇLANMIŞ ESKİ SÜRÜM {g['model_digest'][:8]} · "
                             f"{g['model_version'][:100]} (çalışan sürüm değil)")
                lines.extend(_detail(report, g, interval_note))
        if past:
            lines.append(f'{league} · DİĞER ESKİ SÜRÜMLER (son tahmin arşiv tarihine göre, en yeni üstte)')
            lines.extend(_summary(report, g) for g in past[:MAX_PAST_VERSIONS])
            if len(past) > MAX_PAST_VERSIONS:
                lines.append(f'… gösterilmeyen {len(past) - MAX_PAST_VERSIONS} eski sürüm')
    if report.get('forecasts'):
        # Same review call and groups as the pinned render_accuracy; only the group
        # headings carry the version identity (approved slice, 28.12.2026).
        from hybrid_engine.forecast_error_review import review
        error_review = review(report['forecasts'], asof_utc=int(time.time()))
        if any(g['n'] for g in error_review['groups']):
            lines.append(render_error_review(error_review, report['forecasts']))
    lines.append(CLOSING)
    return '\n'.join(lines)
