"""Oyuncu modeli araştırması: run the player walk-forward on local pinned inputs and write the report.

Usage: python3 scripts/run_player_research.py MANIFEST PLAYER_ARCHIVE OUTPUT_DIR

OUTPUT_DIR must not exist. The JSON report and the Turkish summary are published together by one
rename, only after integrity checks: the manifest files and the player archive still match their
SHA-256, every scored game is a distinct cohort game, the labels are present and every number is
finite. The summary carries labels, counts and metrics only: no team names, ids or raw documents.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hybrid_engine import player_research as pr  # noqa: E402
from hybrid_engine.data import load_manifest, local_path  # noqa: E402

REPORT_NAME = 'player-research-report.json'
SUMMARY_NAME = 'player-research-summary.md'
NAMES = {pr.REFERENCE: 'PRODUCTION_V1 (canlı model, 954b2082)', pr.BASE: 'ABL_BASE (canlı ortalamaların yeniden hesabı)',
         pr.PRIMARY: 'PLY_LAST_GAME (son maçta oynayanlar)', pr.ORACLE: 'PLY_ORACLE (maçta gerçekten oynayanlar, üst sınır)'}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_integrity(manifest, archive_path, archive_sha, cohort, report):
    for item in manifest['files']:
        if sha256(item['path']) != item['sha256']:
            raise ValueError('PINNED_FILE_CHANGED_BEFORE_PUBLICATION')
    if sha256(archive_path) != archive_sha:
        raise ValueError('PLAYER_ARCHIVE_CHANGED_BEFORE_PUBLICATION')
    known = {versions[0]['fixture_id'] for versions in cohort}
    for target in report['cohorts'].values():
        for name, rows in target.get('model_rows', {}).items():
            ids = [r['fixture_id'] for r in rows]
            if len(ids) != len(set(ids)):
                raise ValueError(f'DUPLICATE_SCORED_GAME:{name}')
            if not set(ids) <= known:
                raise ValueError(f'SCORED_GAME_OUTSIDE_COHORT:{name}')
    if report.get('label') != pr.LABEL or report.get('model_input') is not False:
        raise ValueError('PLAYER_RESEARCH_LABEL_MISSING')
    pr.finite_report(report)


def _f(x, digits=2):
    return 'yok' if x is None else f'{x:.{digits}f}'


def _interval(metric):
    if not metric or metric.get('interval') is None:
        return 'aralık yok'
    low, high = metric['interval']
    return f"{metric['difference']:+.2f} [{low:+.2f}, {high:+.2f}]"


def summary_markdown(report):
    a = report['archive']
    k = report['constants']
    lines = [f"# Oyuncu modeli araştırması ({pr.LABEL})", '',
             f"- Etiket: **{pr.LABEL}**: kanıtlanmış örneklem dışı sonuç değildir; canlı modele hiçbir şey eklenmedi "
             "(model_input=False, MODEL_DIGEST değişmedi).",
             '- Varsayımlar: sonuç ve kutu skoru maçtan 24 saat sonra erişilebilir; fikstür maçtan önce biliniyordu. '
             'Geçmişte maç öncesi sakatlık raporu yok.',
             f"- PLY_ORACLE maçın kendi kutu skorunu kullanır: kadro kesin bilinseydi ne kazanılırdı sorusunun üst sınırı; "
             'canlıda kullanılamaz.',
             f"- Oyuncu kutu skoru: istenen {a['requested']}, doğrulanan {a['verified']}, doğrulanamayan {a['failed']}"
             + (' · nedenler: ' + ', '.join(f'{r} ×{n}' for r, n in sorted(a['failure_reasons'].items())) if a['failure_reasons'] else '')
             + '.',
             f"- Sabitler (veri görülmeden bildirildi): Game Score/dakika, {k['rate_prior_minutes']:g} dakika ön değer, "
             f"yedek seviyesi < {k['replacement_max_avg_minutes']:g} dk ortalama, ridge {k['ridge_pseudo_games']:g} sözde maç, "
             f"pencere {k['window']} maç.",
             f"- Kabul durumu: {report['acceptance']['status']}; engeller: {', '.join(report['acceptance']['blockers'])}.",
             f"- Kod kimliği: MODEL_DIGEST {report.get('model_digest', 'UNRECORDED')} · commit {report.get('code_commit', 'UNRECORDED')}.",
             '']
    for key, cohort in sorted(report['cohorts'].items()):
        lines.append(f'## {key}')
        if cohort.get('status') == 'ABSTAIN':
            lines += [f"Değerlendirilemedi: {cohort['reason']}", '']
            continue
        lines.append('Test maçı: ' + ', '.join(f'{n} {c}' for n, c in cohort['test_games'].items()) + '.')
        if cohort['abstentions']:
            lines.append('Dışlananlar: ' + ', '.join(f'{r} ×{n}' for r, n in sorted(cohort['abstentions'].items())) + '.')
        lines.append('')
        for variant, comp in cohort['comparisons'].items():
            ch = cohort['players_with_changed_share'][variant]
            lines += [f"### {NAMES[variant]}",
                      f"Ortak maç: {comp['common_games']} · kadro farkı olan maç: {ch['games_with_any_change']} · "
                      f"maç başına payı değişen oyuncu: {_f(ch['mean'], 1)}.", '',
                      '| Model | n | Takım MAE | Toplam MAE | Fark MAE | Brier |', '|---|---|---|---|---|---|']
            for name, m in comp['metrics'].items():
                if m.get('n'):
                    lines.append(f"| {NAMES[name]} | {m['n']} | {_f(m['team_scores']['mae'])} | {_f(m['total']['mae'])} | "
                                 f"{_f(m['margin']['mae'])} | {_f((m.get('winner') or {}).get('brier'), 4)} |")
            paired = comp['paired_vs_base'].get('metrics', {})
            lines += ['', 'Fark (varyant − ABL_BASE, negatif daha iyi; gün kümeli Bonferroni aralığı): '
                      f"fark MAE {_interval(paired.get('margin_mae'))} · toplam MAE {_interval(paired.get('total_mae'))} · "
                      f"takım MAE {_interval(paired.get('team_mae'))}.",
                      'Kabul kapıları (önceden bildirildi, yalnızca varsayım altında): '
                      + ', '.join(f"{g}={'evet' if v else 'hayır'}" for g, v in comp['gates'].items()), '']
        coefficient_lines = []
        for fold in cohort['folds']:
            parts = []
            for variant, c in fold['coefficients'].items():
                parts.append(f"{variant} " + (f"toplam {c['total']:+.3f}, fark {c['margin']:+.3f} ({c['games']} maç)"
                                              if 'total' in c else f"{c['status']} ({c['games']} maç)"))
            coefficient_lines.append(f"- Katman {fold['fold']}: " + ' · '.join(parts))
        lines += ['Katsayılar (her katmanda yalnızca önceki maçlarla, sıfıra çekilerek):'] + coefficient_lines + ['']
    return '\n'.join(lines) + '\n'


def code_identity():
    from verified_analysis import MODEL_DIGEST
    commit = os.environ.get('GITHUB_SHA', '')
    return dict(model_digest=MODEL_DIGEST, code_commit=commit if re.fullmatch('[0-9a-f]{40}', commit) else 'UNRECORDED')


def run(manifest_path, archive_path, output_dir):
    output = Path(output_dir)
    if output.exists() or output.is_symlink():
        raise ValueError('OUTPUT_DIR_MUST_NOT_EXIST')
    manifest = json.loads(local_path(manifest_path).read_text())
    archive_sha = sha256(local_path(archive_path))
    document = json.loads(Path(archive_path).read_bytes())
    boxes = pr.load_archive(document)
    cohort, provenance = load_manifest(manifest_path)
    report = pr.evaluate(cohort, boxes, provenance)
    reasons = {}
    for f in document['failures']:
        reasons[f['reason']] = reasons.get(f['reason'], 0) + 1
    report.update(manifest_sha256=provenance['manifest_sha256'], source_pins=provenance['source_pins'],
                  archive=dict(sha256=archive_sha, requested=document['requested'], verified=len(document['games']),
                               failed=len(document['failures']), failure_reasons=reasons,
                               raw_documents_kept=document['raw_documents_kept']),
                  cohort_games=len(cohort), written_at=datetime.now(timezone.utc).isoformat(), **code_identity())
    check_integrity(manifest, archive_path, archive_sha, cohort, report)
    staging = output.with_name('.' + output.name + '.tmp')
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        (staging / REPORT_NAME).write_text(json.dumps(report, sort_keys=True, default=str, allow_nan=False) + '\n', encoding='utf-8')
        (staging / SUMMARY_NAME).write_text(summary_markdown(report), encoding='utf-8')
        if output.exists() or output.is_symlink():
            raise ValueError('OUTPUT_DIR_MUST_NOT_EXIST')
        os.rename(staging, output)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return report


def main(argv):
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = run(*argv[1:])
    except Exception as exc:
        print(json.dumps(dict(status='REPORT_NOT_PUBLISHED', error_type=type(exc).__name__, reason=str(exc)[:200])))
        return 1
    print(json.dumps(dict(status='REPORT_WRITTEN', label=report['label'], cohorts=sorted(report['cohorts']))))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
