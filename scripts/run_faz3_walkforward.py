"""Faz 3.0: run the assumed-availability walk-forward on a local manifest and write the report.

Usage: python3 scripts/run_faz3_walkforward.py MANIFEST OUTPUT_DIR

OUTPUT_DIR must not exist. The report JSON and the Turkish summary are written into a temporary
sibling directory and published together by one rename, only after integrity checks pass: every
pinned file still matches its SHA-256, and every scored game is a distinct game of the cohort
(no duplicates, nothing from outside it). Cohort games that were not scored (training-only folds
or abstentions) are counted in the report, not proven individually. On any failure nothing is
published and the exit code is non-zero. Raw source documents never enter the report: only dates, statuses, clocks,
document hashes and counts.
"""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hybrid_engine.assumed_walkforward import LABEL, evaluate_assumed  # noqa: E402
from hybrid_engine.data import load_manifest  # noqa: E402

REPRODUCIBILITY = 'REPRODUCIBILITY_NOT_GUARANTEED'
REPRODUCIBILITY_REASON = ('Raw source documents are not kept and the live ESPN endpoint can change or close; '
                          'the hashes prove which data this run used, not that it can be fetched again.')


def collection_summary(manifest):
    dates, failed, clocks, documents = [], [], [], []
    for item in manifest['files']:
        payload = json.loads(Path(item['path']).read_bytes())['payload']
        for row in payload['receipts']:
            date, receipt = row['request']['date'], row['receipt']
            dates.append(date)
            if row['status'] == 'CATALOG_VALIDATED':
                clocks.append(receipt['observed_at_utc'])
                documents.append(dict(date=date, document_sha256=receipt.get('document_sha256')))
            else:
                failed.append(dict(date=date, status=row['status'], reason=row.get('reason')))
    return dict(provider='ESPN', endpoint='site.api.espn.com scoreboard (daily)',
                requested_dates=len(dates), first_date=min(dates) if dates else None, last_date=max(dates) if dates else None,
                validated_dates=len(documents), failed_dates=sorted(failed, key=lambda f: f['date']),
                observed_from_utc=min(clocks) if clocks else None, observed_to_utc=max(clocks) if clocks else None,
                documents=sorted(documents, key=lambda d: d['date']),
                independent_completeness='NOT_VERIFIED',
                non_regular_season_rows='A date with any row the parser cannot verify (e.g. a non-regular-season '
                                        'game) fails as a whole and is listed in failed_dates; nothing is mixed in.')


def team_counts(cohort):
    counts = Counter()
    for versions in cohort:
        r = versions[0]
        counts[r['home_team_id']] += 1
        counts[r['away_team_id']] += 1
    return dict(teams=len(counts), games_min=min(counts.values()) if counts else 0,
                games_max=max(counts.values()) if counts else 0)


def check_integrity(manifest, cohort, report):
    for item in manifest['files']:
        if hashlib.sha256(Path(item['path']).read_bytes()).hexdigest() != item['sha256']:
            raise ValueError('PINNED_FILE_CHANGED_BEFORE_PUBLICATION')
    known = {versions[0]['fixture_id'] for versions in cohort}
    for target in report['cohorts'].values():
        for name, rows in target.get('model_rows', {}).items():
            ids = [r['fixture_id'] for r in rows]
            if len(ids) != len(set(ids)):
                raise ValueError(f'DUPLICATE_SCORED_GAME:{name}')
            if not set(ids) <= known:
                raise ValueError(f'SCORED_GAME_OUTSIDE_COHORT:{name}')
    if report.get('label') != LABEL:
        raise ValueError('ASSUMED_LABEL_MISSING')


def _f(x):
    return 'yok' if x is None else f'{x:.2f}'


def _interval(metric):
    if not metric or metric.get('interval') is None:
        return 'aralık yok'
    low, high = metric['interval']
    return f"{metric['difference']:+.2f} [{low:+.2f}, {high:+.2f}]"


def component_lines(ablation):
    """Faz 3.1 component table: each variant against ABL_BASE on the same games."""
    if not ablation:
        return []
    lines = ['### Bileşen ölçümü (Faz 3.1, yalnızca varsayım altında)']
    if ablation.get('status') != 'MEASURED_UNDER_ASSUMPTION':
        return lines + [f"Ölçülemedi: {ablation.get('reason')}", '']
    k = ablation['constants']
    lines += [f"Ortak maç: {ablation['common_games']}. Sabitler çalıştırmadan önce bildirildi, değerlendirilen maçlarda ayarlanmadı: "
              f"NBA ev avantajı ön değeri {k['home_advantage_prior'].get('NBA')}, ön değer ağırlığı {k['home_prior_games']:g} maç, "
              f"lig ortalamasına çekme {k['shrink_prior_games']:g} maç, pencere {k['window']} maç.",
              'Fark = model − ABL_BASE (negatif daha iyi); köşeli parantez gün kümeli, Bonferroni düzeltmeli aralık.', '',
              '| Bileşen | n | Takım MAE | Toplam MAE | Fark MAE | Brier | Δ takım MAE | Δ toplam MAE |',
              '|---|---|---|---|---|---|---|---|']
    for name, m in ablation.get('reference_metrics', {}).items():      # same games, same metrics, no difference column
        lines.append(f"| {name} (referans) | {m['n']} | {_f(m['team_scores']['mae'])} | {_f(m['total']['mae'])} | "
                     f"{_f(m['margin']['mae'])} | {_f(m.get('winner', {}).get('brier'))} | — | — |")
    for name, m in ablation['metrics'].items():
        paired = ablation['paired_vs_base'].get(name, {}).get('metrics', {})
        lines.append(f"| {name} | {m['n']} | {_f(m['team_scores']['mae'])} | {_f(m['total']['mae'])} | {_f(m['margin']['mae'])} | "
                     f"{_f(m.get('winner', {}).get('brier'))} | "
                     f"{'—' if name == 'ABL_BASE' else _interval(paired.get('team_mae'))} | "
                     f"{'—' if name == 'ABL_BASE' else _interval(paired.get('total_mae'))} |")
    lines += ['', 'Ölçülemeyen: ' + ', '.join(f"{k} ({v})" for k, v in ablation['not_measured'].items()), '']
    return lines + predeclared_lines(ablation.get('predeclared'))


def predeclared_lines(pre):
    """Variants declared after the first run, shown only on games after the declaration."""
    if not pre:
        return []
    when = datetime.fromtimestamp(pre['declared_at_utc'], timezone.utc).strftime('%d.%m.%Y %H:%M UTC')
    lines = ['### Önceden bildirilen varyant (yalnızca bildirimden sonraki maçlar)',
             f"Bildirim: {when}; varyant: {', '.join(pre['variants'])} (lig ortalamasına çekilmiş toplam, ABL_BASE farkı). "
             "Fikir ilk çalıştırmanın sonuçlarından doğdu; o maçlarda değerlendirilmez."]
    if pre['status'] != 'EVALUATED_AFTER_DECLARATION':
        return lines + [f"Bildirimden sonra ortak maç yok ({pre['status']}).", '']
    lines += [f"Bildirimden sonraki ortak maç: {pre['games']}.", '',
              '| Model | n | Takım MAE | Toplam MAE | Fark MAE | Brier | Δ takım MAE | Δ toplam MAE |',
              '|---|---|---|---|---|---|---|---|']
    for name, m in pre['metrics'].items():
        paired = pre['paired_vs_base'].get(name, {}).get('metrics', {})
        label = f"{name} (referans)" if name == 'PRODUCTION_V1' else name
        diff = name in pre['paired_vs_base']
        lines.append(f"| {label} | {m['n']} | {_f(m['team_scores']['mae'])} | {_f(m['total']['mae'])} | {_f(m['margin']['mae'])} | "
                     f"{_f(m.get('winner', {}).get('brier'))} | {_interval(paired.get('team_mae')) if diff else '—'} | "
                     f"{_interval(paired.get('total_mae')) if diff else '—'} |")
    return lines + ['']


def _ci(metric, percent=True, digits=3):
    scale = 100 if percent else 1
    low, high = metric['interval']
    fmt = '{:.1f}' if percent else '{:.' + str(digits) + 'f}'
    return (fmt.format(scale * metric['value']) + ' [' + fmt.format(scale * low) + ', ' + fmt.format(scale * high) + ']')


def simulation_lines(comparison, abstentions=None):
    """Faz 3.2: coupled vs independent single simulation on the same games and draws."""
    if not comparison:
        return []
    lines = ['### Tek simülasyon seçimi (Faz 3.2, yalnızca varsayım altında)']
    excluded = sorted((k.split(':', 1)[1], n) for k, n in (abstentions or {}).items() if k.startswith('SIMULATION:'))
    excluded_line = (f"Dışlanan test maçı: {sum(n for _, n in excluded)}"
                     + (' · nedenler: ' + ', '.join(f'{code} ×{n}' for code, n in excluded) if excluded else '') + '.')
    if comparison.get('status') != 'MEASURED_UNDER_ASSUMPTION':
        return lines + ['Ölçülemedi: maç yok.', excluded_line, '']
    lines += [f"Maç: {comparison['games']} · gün kümesi: {comparison['day_clusters']} · {comparison['simulations']:,} simülasyon, "
              "iki seçenekte aynı rastgele çekilişler. Kapsama: gerçek normal süre toplamı aralığın içinde (uçlar dahil); "
              "köşeli parantez gün kümeli %95 bootstrap aralığı.", excluded_line, '',
              '| Seçenek | P25–P75 kapsama % (hedef 50) | P05–P95 kapsama % (hedef 90) | Kazanan Brier |',
              '|---|---|---|---|']
    names = {'COUPLED': 'Bağlı (tempo bağı)', 'INDEPENDENT': 'Bağımsız'}
    for option in comparison['options']:
        m = comparison['metrics'][option]
        lines.append(f"| {names.get(option, option)} | {_ci(m['coverage_p25_p75'])} | {_ci(m['coverage_p05_p95'])} | "
                     f"{_ci(m['brier'], percent=False)} |")
    d = comparison['paired_difference_coupled_minus_independent']
    lines += ['', 'Fark (bağlı − bağımsız): P25–P75 ' + _ci(d['coverage_p25_p75']) + ' puan · P05–P95 '
              + _ci(d['coverage_p05_p95']) + ' puan · Brier ' + _ci(d['brier'], percent=False) + '.',
              'Senaryo eşikleri (normal süre tam sayı farkı): '
              + ' · '.join(f"{s['name']} {s['abs_margin_min']}" + (f"–{s['abs_margin_max']}" if s['abs_margin_max'] is not None else '+')
                           for s in comparison['scenarios']) + '.', '']
    return lines


def uncertainty_lines(report, abstentions=None):
    """Paket B1: parameter uncertainty in the coupled simulation, same games and draws."""
    if not report:
        return []
    lines = ['### Parametre belirsizliği (Paket B1, yalnızca varsayım altında)']
    excluded = sorted((k.split(':', 1)[1], n) for k, n in (abstentions or {}).items() if k.startswith('PARAMETER:'))
    excluded_line = (f"Dışlanan test maçı: {sum(n for _, n in excluded)}"
                     + (' · nedenler: ' + ', '.join(f'{code} ×{n}' for code, n in excluded) if excluded else '') + '.')
    if report.get('status') != 'MEASURED_UNDER_ASSUMPTION':
        return lines + ['Ölçülemedi: maç yok.', excluded_line, '']
    lines += [f"Maç: {report['games']} · gün kümesi: {report['day_clusters']} · {report['simulations']:,} simülasyon, "
              f"üç seçenekte aynı oyun gürültüsü; t serbestlik derecesi {', '.join(map(str, report['degrees_of_freedom']))}. "
              "Aralık skoru: genişlik + dışarıda kalan için ceza, düşük daha iyi. Köşeli parantez gün kümeli %95 bootstrap aralığı.",
              excluded_line, '',
              '| Seçenek | P25–P75 kapsama % (hedef 50) | P05–P95 kapsama % (hedef 90) | P25–P75 aralık skoru | '
              'P05–P95 aralık skoru | Kazanan Brier |', '|---|---|---|---|---|---|']
    names = {'COUPLED': 'Bağlı (production)', 'COUPLED_MEAN': '+ ortalama belirsizliği',
             'COUPLED_MEAN_T': '+ ortalama ve kovaryans (t)'}
    for option in report['options']:
        m = report['metrics'][option]
        lines.append(f"| {names.get(option, option)} | {_ci(m['coverage_p25_p75'])} | {_ci(m['coverage_p05_p95'])} | "
                     f"{_ci(m['interval_score_p25_p75'], False, 2)} | {_ci(m['interval_score_p05_p95'], False, 2)} | "
                     f"{_ci(m['brier'], percent=False)} |")
    lines.append('')
    for option, d in report['paired_difference_minus_coupled'].items():
        lines.append(f"Fark ({names.get(option, option)} − bağlı): P25–P75 {_ci(d['coverage_p25_p75'])} puan · "
                     f"P05–P95 {_ci(d['coverage_p05_p95'])} puan · aralık skoru {_ci(d['interval_score_p25_p75'], False, 2)} / "
                     f"{_ci(d['interval_score_p05_p95'], False, 2)} · Brier {_ci(d['brier'], percent=False)}.")
    return lines + ['']


def summary_markdown(report):
    c = report['collection']
    lines = [f"# Faz 3.0 walk-forward raporu ({LABEL})", '',
             f"- Etiket: **{LABEL}**, kanıtlanmış örneklem dışı sonuç değildir.",
             f"- Tekrar üretilebilirlik: **{REPRODUCIBILITY}**: {REPRODUCIBILITY_REASON}",
             f"- Varsayımlar: sonuç maçtan 24 saat sonra erişilebilir; fikstür maçtan önce biliniyordu.",
             f"- Kaynak izni: {report['source_permission']}; bağımsız sezon tamlığı: {c['independent_completeness']}.",
             f"- Tarih aralığı: {c['first_date']} – {c['last_date']}; istenen {c['requested_dates']} gün, "
             f"doğrulanan {c['validated_dates']}, doğrulanamayan {len(c['failed_dates'])}.",
             f"- Takımlar: {report['team_counts']['teams']}; takım başına maç {report['team_counts']['games_min']}–"
             f"{report['team_counts']['games_max']}.",
             f"- Kohort {report['cohort_games']} maç; referans modelle skorlanan {report['scored_reference_games']}, "
             f"skorlanmayan {report['unscored_cohort_games']} (yalnız eğitim katmanı veya ABSTAIN; tek tek kanıtlanmaz).",
             f"- Kabul durumu: {report['acceptance']['status']}; engeller: {', '.join(report['acceptance']['blockers'])}.",
             f"- Kod kimliği: MODEL_DIGEST {report.get('model_digest', 'UNRECORDED')} · commit "
             f"{report.get('code_commit', 'UNRECORDED')}.", '']
    for key, cohort in sorted(report['cohorts'].items()):
        lines.append(f"## {key}")
        if cohort.get('status') == 'ABSTAIN':
            lines += [f"Değerlendirilemedi: {cohort['reason']}", '']
            continue
        lines.append(f"Ortak maç sayısı: {cohort['common_games']} (her model aynı maçlarda)")
        lines.append('| Model | n | Takım MAE | Toplam MAE | Fark MAE | Brier |')
        lines.append('|---|---|---|---|---|---|')
        for name, m in cohort['common_cohort_metrics'].items():
            if not m.get('n'):
                continue
            brier = m.get('winner', {}).get('brier')
            lines.append(f"| {name} | {m['n']} | {_f(m['team_scores']['mae'])} | {_f(m['total']['mae'])} | "
                         f"{_f(m['margin']['mae'])} | {_f(brier)} |")
        g = cohort['gates_under_assumption']
        lines.append('')
        lines.append('Kabul kapıları (mevcut eşikler, yalnızca varsayım altında): ' +
                     ', '.join(f"{k}={'evet' if v else 'hayır'}" for k, v in g.items()))
        lines.append('')
        lines += component_lines(cohort.get('component_ablation'))
        lines += simulation_lines(cohort.get('simulation_comparison'), cohort.get('abstentions'))
        lines += uncertainty_lines(cohort.get('parameter_uncertainty'), cohort.get('abstentions'))
    if c['failed_dates']:
        lines.append('## Doğrulanamayan günler')
        lines += [f"- {f['date']}: {f['status']} ({f['reason']})" for f in c['failed_dates']]
    return '\n'.join(lines) + '\n'


REPORT_NAME = 'faz3-walkforward-report.json'
SUMMARY_NAME = 'faz3-walkforward-summary.md'


def code_identity():
    """Which production code PRODUCTION_V1 ran: MODEL_DIGEST and the checked-out commit (Actions' GITHUB_SHA)."""
    from verified_analysis import MODEL_DIGEST
    commit = os.environ.get('GITHUB_SHA', '')
    return dict(model_digest=MODEL_DIGEST,
                code_commit=commit if re.fullmatch('[0-9a-f]{40}', commit) else 'UNRECORDED')


def run(manifest_path, output_dir):
    output = Path(output_dir)
    if output.exists() or output.is_symlink():
        raise ValueError('OUTPUT_DIR_MUST_NOT_EXIST')
    manifest = json.loads(Path(manifest_path).read_text())
    cohort, provenance = load_manifest(manifest_path)
    report = evaluate_assumed(cohort, provenance)
    report.update(reproducibility=REPRODUCIBILITY, reproducibility_reason=REPRODUCIBILITY_REASON,
                  manifest_sha256=provenance['manifest_sha256'], source_pins=provenance['source_pins'],
                  collection=collection_summary(manifest), team_counts=team_counts(cohort),
                  cohort_games=len(cohort), written_at=datetime.now(timezone.utc).isoformat(), **code_identity())
    scored = {f for c in report['cohorts'].values() for f in (r['fixture_id'] for r in c.get('model_rows', {}).get('PRODUCTION_V1', []))}
    report.update(scored_reference_games=len(scored), unscored_cohort_games=len(cohort) - len(scored))
    check_integrity(manifest, cohort, report)
    staging = output.with_name('.' + output.name + '.tmp')
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        (staging / REPORT_NAME).write_text(json.dumps(report, sort_keys=True, default=str) + '\n', encoding='utf-8')
        (staging / SUMMARY_NAME).write_text(summary_markdown(report), encoding='utf-8')
        if output.exists() or output.is_symlink():
            raise ValueError('OUTPUT_DIR_MUST_NOT_EXIST')
        os.rename(staging, output)            # one rename publishes both files together
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return report


def main(argv):
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = run(*argv[1:])
    except Exception as exc:                     # nothing is published on failure
        print(json.dumps(dict(status='REPORT_NOT_PUBLISHED', error_type=type(exc).__name__, reason=str(exc)[:200])))
        return 1
    print(json.dumps(dict(status='REPORT_WRITTEN', label=report['label'], cohorts=sorted(report['cohorts']))))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
