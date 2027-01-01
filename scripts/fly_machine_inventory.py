"""Read-only summary of every machine of the Fly app, from `flyctl machines list --json`.

Usage: python3 scripts/fly_machine_inventory.py MACHINES_JSON

Prints machine id, state, region, memory, image tag, recorded release, whether a volume is mounted and the
recent lifecycle events (type, status, time in TSİ, exit code, out-of-memory flag). Environment values,
secrets, addresses and the rest of the config are never printed. Exit 0 = exactly the expected machine,
3 = another machine exists, 1 = unreadable input.
"""
from datetime import datetime, timedelta, timezone
import json
import re
import sys

EXPECTED = '830932f77d2598'
TSI = timezone(timedelta(hours=3))
_WORD = re.compile(r'[A-Za-z0-9_.:\-]{1,80}')


def word(value):
    return value if isinstance(value, str) and _WORD.fullmatch(value) else 'YOK'


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, TSI).strftime('%d.%m.%Y %H:%M:%S TSİ') if type(ms) is int and ms > 0 else 'zaman yok'


def event_line(event):
    request = event.get('request') if isinstance(event.get('request'), dict) else {}
    out = request.get('exit_event') if isinstance(request.get('exit_event'), dict) else {}
    parts = [stamp(event.get('timestamp')), word(event.get('type')), word(event.get('status')), 'kaynak ' + word(event.get('source'))]
    if out:
        parts += [f"çıkış kodu {out['exit_code']}" if type(out.get('exit_code')) is int else 'çıkış kodu yok',
                  'BELLEK YETMEDİ (OOM)' if out.get('oom_killed') is True else 'OOM değil',
                  'istenerek durduruldu' if out.get('requested_stop') is True else 'istenmeden durdu']
    return ' · '.join(parts)


def summarize(machines):
    if not isinstance(machines, list) or not all(isinstance(m, dict) for m in machines):
        raise ValueError('MACHINE_LIST_NOT_READABLE')
    live = [m for m in machines if m.get('state') not in ('destroyed', 'destroying')]
    lines = [f'Makine sayısı: {len(live)}']
    for m in live:
        config = m.get('config') if isinstance(m.get('config'), dict) else {}
        env = config.get('env') if isinstance(config.get('env'), dict) else {}
        guest = config.get('guest') if isinstance(config.get('guest'), dict) else {}
        image = config.get('image') if isinstance(config.get('image'), str) else ''
        release = env.get('ZEYNAL_RELEASE_SHA')
        mounts = config.get('mounts') if isinstance(config.get('mounts'), list) else []
        lines += ['', ('BEKLENEN' if m.get('id') == EXPECTED else 'FAZLADAN') + ' makine ' + word(m.get('id')),
                  f"  durum {word(m.get('state'))} · bölge {word(m.get('region'))} · bellek {guest.get('memory_mb') if type(guest.get('memory_mb')) is int else '?'} MB",
                  f"  imaj {word(image.rsplit(':', 1)[-1])} · sürüm {word(release)[:8]} · bağlı disk {len(mounts)}",
                  f"  oluşturma {word(m.get('created_at'))} · güncelleme {word(m.get('updated_at'))}"]
        events = [e for e in m.get('events') or [] if isinstance(e, dict)]
        lines += ['  olaylar (yeniden eskiye):'] + ['    ' + event_line(e) for e in events[:20]] if events else ['  olay listesi bu çıktıda yok']
    extra = [m for m in live if m.get('id') != EXPECTED]
    present = any(m.get('id') == EXPECTED for m in live)
    lines += ['', 'Sonuç: yalnızca beklenen makine var.' if present and not extra else
              'Sonuç: fazladan makine var; deploy kilidi çalışır.' if extra else 'Sonuç: beklenen makine listede yok.']
    return '\n'.join(lines), 0 if present and not extra else 3


def main(argv):
    try:
        with open(argv[1], encoding='utf-8') as f:
            text, code = summarize(json.load(f))
    except (IndexError, OSError, ValueError) as exc:
        print('Makine listesi okunamadı: ' + type(exc).__name__)
        return 1
    print(text)
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv))
