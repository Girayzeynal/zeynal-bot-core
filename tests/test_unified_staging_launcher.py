import os
from pathlib import Path
import subprocess
import sys


def test_unified_launcher_selects_one_release_and_preserves_local_files(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/start_unified_staging.sh'
    origin = tmp_path / 'synthetic-origin'
    home = tmp_path / 'test home'
    origin.mkdir()
    home.mkdir()
    env = dict(os.environ, HOME=str(home), GIT_CONFIG_GLOBAL=str(home / '.gitconfig'),
               GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    branch = 'fix/unified-market-runtime-20261129'
    public_origin = 'https://github.com/Girayzeynal/zeynal-bot-core.git'

    def run(args, *, cwd=tmp_path, check=True):
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True,
                              text=True, check=check, timeout=20)

    run(['git', 'config', '--global', f'url.{origin.as_uri()}.insteadOf', public_origin])
    run(['git', 'init', '-b', branch], cwd=origin)
    (origin / 'scripts').mkdir()
    relative_launcher = 'scripts/run_isolated_test_bot.sh'
    (origin / relative_launcher).write_text('printf "%s\\n" "$@"\n')
    run(['git', 'add', relative_launcher], cwd=origin)
    run(['git', '-c', 'user.name=Synthetic', '-c', 'user.email=local@example.invalid',
         'commit', '-m', 'Synthetic upstream launcher'], cwd=origin)
    legacy_python = home / 'zeynal-hybrid-844/.venv/bin/python'
    legacy_python.parent.mkdir(parents=True)
    legacy_python.symlink_to(sys.executable)
    sentinel = home / 'zeynal-test-isolated/archive/history'
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text('existing predictions')

    for _ in range(2):
        result = run(['bash', str(script)])
        assert result.stdout.strip() == '--staging'
    checkout = home / 'zeynal-unified-staging'
    assert run(['git', 'branch', '--show-current'], cwd=checkout).stdout.strip() == branch

    launcher = checkout / relative_launcher
    launcher.write_text('echo local change\n')
    result = run(['bash', str(script)], check=False)
    assert result.returncode == 2
    assert 'Mevcut dosyalar korundu' in result.stderr
    assert launcher.read_text() == 'echo local change\n'
    assert sentinel.read_text() == 'existing predictions'
