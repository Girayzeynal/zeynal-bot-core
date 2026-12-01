"""Exercise the real launcher with a local synthetic Git origin and no token."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase


class PlayerInputLauncherTests(TestCase):
    def test_batch_plan_collect_and_results_dispatch_without_token_or_bot(self):
        root=Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as tmp:
            home=Path(tmp); checkout=home/'zeynal-hybrid-844'; checkout.mkdir()
            installed=checkout/'scripts/run_isolated_test_bot.sh'; installed.parent.mkdir()
            installed.write_text((root/'scripts/run_isolated_test_bot.sh').read_text())
            def git(*args):
                return subprocess.run(['git',*args],cwd=checkout,check=True,capture_output=True,text=True,timeout=10)
            branch='feature/hybrid-market-roster-evidence-20261114'
            git('init','-b',branch)
            git('add','scripts/run_isolated_test_bot.sh')
            git('-c','user.name=Synthetic','-c','user.email=synthetic@example.invalid','commit','--allow-empty','-m','Synthetic launcher fixture')
            git('remote','add','origin',str(checkout))
            binary=checkout/'.venv/bin/python'; binary.parent.mkdir(parents=True); binary.symlink_to(sys.executable)
            package=checkout/'hybrid_engine'; package.mkdir(); (package/'__init__.py').write_text('')
            for module in ('player_inputs','player_shadow','current_roster','official_report_link','challenger_review','challenger_forward','challenger_summary','europe_models','europe_data'):
                (package/(module+'.py')).write_text('import json,sys\nprint(json.dumps(dict(argv=sys.argv[1:],module=__name__)))\n')
            env=dict(os.environ,HOME=str(home),GIT_TERMINAL_PROMPT='0')
            for flag,expected in (('--player-inputs-plan','--dry-run'),('--player-inputs-all','--all-pending'),
                                  ('--player-shadow-results','--report-ledger'),('--roster-status','--inspect'),
                                  ('--roster-pdf','--url'),('--challenger-review','--ledger'),('--challenger-summary','--directory'),
                                  ('--challenger-plan','--directory'),('--challenger-capture','--ledger'),('--challenger-results','--ledger'),('--prepare-europe','--directory'),('--europe-data-check','--data-directory')):
                with self.subTest(flag=flag):
                    args=[flag,'401910001'] if flag=='--roster-status' else [flag]
                    if flag=='--europe-data-check':args=[flag,'EUROLEAGUE','E2026_112']
                    if flag=='--roster-pdf': args=[flag,'https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-11-16_10_45AM.pdf']
                    p=subprocess.run(['bash',str(installed),*args],env=env,
                        capture_output=True,text=True,check=True,timeout=15)
                    d=json.loads(next(line for line in p.stdout.splitlines() if line.startswith('{')))
                    self.assertIn(expected,d['argv'])
                    expected_path=home/'zeynal-test-isolated/data/player-shadow'
                    if flag=='--roster-status': expected_path=expected_path/'current-roster'
                    if flag=='--roster-pdf': expected_path=home/'zeynal-test-isolated/data/official-reports'
                    if flag in ('--challenger-review','--challenger-summary'): expected_path=home/'zeynal-test-isolated/data/challenger-research/reports'
                    if flag in ('--challenger-plan','--challenger-capture','--challenger-results'): expected_path=home/'zeynal-test-isolated/data/challenger-research/protocol'
                    if flag=='--europe-data-check':expected_path=home/'zeynal-test-isolated/data'
                    if flag=='--prepare-europe':expected_path=home/'zeynal-test-isolated/data/europe/models'
                    self.assertIn(str(expected_path),d['argv'])
                    self.assertNotIn('test_bot',p.stdout)
                    if flag=='--player-inputs-all': self.assertNotIn('--dry-run',d['argv'])
            self.assertFalse((home/'.zeynal-elite-test-token').exists())


class LauncherUpdateTests(TestCase):
    """Actual Bash/Git update boundary; all Python bot endpoints are local shims."""
    def setUp(self):
        tmp=TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.home=Path(tmp.name)
        self.root=Path(__file__).resolve().parents[1]
        self.origin=self.home/'publisher'; self.origin.mkdir()
        self.checkout=self.home/'zeynal-hybrid-844'
        self.branch='feature/hybrid-market-roster-evidence-20261114'
        self.current=(self.root/'scripts/run_isolated_test_bot.sh').read_text()

    def git(self,path,*args):
        return subprocess.run(['git',*args],cwd=path,check=True,capture_output=True,text=True,timeout=10)

    def setup_installation(self,old,new=None):
        self.git(self.origin,'init','-b',self.branch)
        script=self.origin/'scripts/run_isolated_test_bot.sh'; script.parent.mkdir()
        script.write_text(old); self.commit()
        self.git(self.home,'clone',str(self.origin),str(self.checkout))
        if new is not None:
            script.write_text(new); self.commit()
        binary=self.checkout/'.venv/bin/python'; binary.parent.mkdir(parents=True); binary.symlink_to(sys.executable)
        package=self.checkout/'hybrid_engine'; package.mkdir(); (package/'__init__.py').write_text('')
        for name in ('player_inputs','player_shadow','test_bot'):
            (package/(name+'.py')).write_text('import json,sys\nprint(json.dumps(dict(module='+repr(name)+',argv=sys.argv[1:])))\n')

    def commit(self):
        self.git(self.origin,'add','scripts/run_isolated_test_bot.sh')
        self.git(self.origin,'-c','user.name=Synthetic','-c','user.email=synthetic@example.invalid',
            'commit','-m','Synthetic launcher revision')

    def bootstrap_bot_shim(self):
        (self.home/'.zeynal-elite-test-token').write_text('SYNTHETIC_NOT_A_REAL_TOKEN')
        models=self.home/'zeynal-test-isolated/models'; models.mkdir(parents=True,exist_ok=True)
        (models/'nba-prepared-ae4e578f441770883247e648314c1a7a29c86caa76ab4aa6af006fda4b10254e.json').write_text('{}')

    def call(self,*args,real_module=False):
        # Override only the child test installation, not the user's environment.
        env=dict(os.environ,HOME=str(self.home),GIT_TERMINAL_PROMPT='0')
        if real_module:
            env['PYTHONPATH']=str(self.root)
        return subprocess.run(['bash',str(self.checkout/'scripts/run_isolated_test_bot.sh'),*args],
            env=env,capture_output=True,text=True,timeout=20)

    def json_reply(self,p):
        self.assertEqual(p.returncode,0,p.stderr)
        return json.loads(next(line for line in p.stdout.splitlines() if line.startswith('{')))

    def test_pinned_legacy_self_update_reproduces_wrong_bot_then_new_invocation_routes_plan(self):
        import hashlib
        legacy=(self.root/'tests/fixtures/launcher-8042f2d.sh').read_bytes()
        self.assertEqual(hashlib.sha256(legacy).hexdigest(),'42d77e81cffb9cc247ca8fe32fe94d307eaa1efc1f2f6d263374aa8171c31cd4')
        self.setup_installation(legacy.decode(),self.current)
        self.bootstrap_bot_shim()
        first=self.json_reply(self.call('--player-inputs-plan'))
        # This assertion documents OLD 8042f2d behavior in an isolated shim;
        # no actual Telegram poller or historical prediction is created.
        self.assertEqual(first['module'],'test_bot')
        self.assertEqual((self.checkout/'scripts/run_isolated_test_bot.sh').read_text(),self.current)
        (self.home/'.zeynal-elite-test-token').unlink()
        second=self.json_reply(self.call('--player-inputs-plan'))
        self.assertEqual(second['module'],'player_inputs'); self.assertIn('--dry-run',second['argv'])

    def test_changed_launcher_reexecs_once_and_preserves_requested_mode(self):
        self.setup_installation(self.current,self.current+'\n# Synthetic publisher update\n')
        p=self.call('--player-inputs-plan'); d=self.json_reply(p)
        self.assertEqual(d['module'],'player_inputs'); self.assertIn('--dry-run',d['argv'])
        self.assertEqual(p.stderr.count('RESTARTING_UPDATED_LAUNCHER'),1)
        self.assertFalse((self.home/'.zeynal-elite-test-token').exists())

    def test_reexec_preserves_numeric_fixture_argument_and_releases_polling_lock(self):
        self.setup_installation(self.current,self.current+'\n# Synthetic numeric-mode update\n')
        p=self.call('--player-inputs','401909994'); d=self.json_reply(p)
        self.assertEqual(d['module'],'player_inputs')
        self.assertIn('401909994',d['argv']); self.assertIn('--fixture-id',d['argv'])
        self.assertNotIn('TEST_BOT_ALREADY_RUNNING',p.stdout)
        self.assertEqual(p.stderr.count('RESTARTING_UPDATED_LAUNCHER'),1)

    def test_unknown_mode_does_not_fall_through_to_configured_bot(self):
        self.setup_installation(self.current); self.bootstrap_bot_shim()
        p=self.call('--player-inputs-plna')
        self.assertEqual(p.returncode,2); self.assertIn('UNKNOWN_LAUNCHER_OPTION',p.stderr)
        self.assertNotIn('"module": "test_bot"',p.stdout)
        self.assertNotIn('SYNTHETIC_NOT_A_REAL_TOKEN',p.stdout+p.stderr)

    def test_integration_branch_starts_its_own_modules_and_reports_its_head_using_old_venv(self):
        self.branch='feature/integrated-test-bot-20261119'
        self.checkout=self.home/'integrated checkout'
        self.setup_installation(self.current);self.bootstrap_bot_shim()
        old=self.home/'zeynal-hybrid-844';old.mkdir()
        (self.checkout/'.venv').rename(old/'.venv')
        (self.checkout/'hybrid_engine/test_bot.py').write_text(
            'import json,os\nprint(json.dumps(dict(cwd=os.getcwd(),release=os.environ["ZEYNAL_RELEASE_SHA"])))\n')
        head=self.git(self.checkout,'rev-parse','HEAD').stdout.strip()
        p=self.call();r=self.json_reply(p)
        self.assertEqual(r['cwd'],str(self.checkout));self.assertEqual(r['release'],head)
        self.assertNotIn('SYNTHETIC_NOT_A_REAL_TOKEN',p.stdout+p.stderr)

    def test_staging_prepares_injury_decoder_once_and_continues_when_install_fails(self):
        self.branch='fix/unified-market-runtime-20261129'
        self.setup_installation(self.current);self.bootstrap_bot_shim()
        # The bounded Docker runner mounts its writable /tmp with noexec.
        # Keep the real Python executable and intercept only the probe/pip calls.
        (self.home/'sitecustomize.py').write_text('''import os
from pathlib import Path
import sys

root = Path.home()
installed = root / 'pdf-installed'
if sys.orig_argv[1:] == ['-B', '-c', 'import pdfplumber']:
    os._exit(0 if installed.is_file() else 1)
if sys.orig_argv[1:4] == ['-B', '-m', 'pip']:
    if 'requirements-injury-research.txt' not in sys.orig_argv or os.environ.get('ZEYNAL_TEST_BOT_TOKEN'):
        os._exit(3)
    with (root / 'pdf-install-log').open('a') as stream:
        print('installed', file=stream)
    if (root / 'simulate-install-error').is_file():
        os._exit(1)
    installed.touch()
    os._exit(0)
''')
        (self.checkout/'main.py').write_text('print(\'{"module":"main.py"}\')\n')
        env=dict(os.environ,HOME=str(self.home),PYTHONPATH=str(self.home),
                 GIT_TERMINAL_PROMPT='0',ZEYNAL_TEST_BOT_TOKEN='')
        def launch():
            return subprocess.run(['bash',str(self.checkout/'scripts/run_isolated_test_bot.sh'),'--staging'],
                env=env,capture_output=True,text=True,timeout=20)
        for _ in range(2):
            self.assertEqual(self.json_reply(launch())['module'],'main.py')
        self.assertEqual((self.home/'pdf-install-log').read_text(),'installed\n')
        (self.home/'pdf-installed').unlink()
        (self.home/'simulate-install-error').touch()
        failure=launch()
        self.assertEqual(self.json_reply(failure)['module'],'main.py')
        self.assertIn('NBA_INJURY_PDF_DECODER_UNAVAILABLE',failure.stderr)

    def test_extra_arguments_do_not_silently_start_a_different_mode(self):
        self.setup_installation(self.current); self.bootstrap_bot_shim()
        for args in (('--player-inputs-plan','unexpected'),('--player-shadow-results','unexpected'),
                     ('--player-inputs','401909994','unexpected')):
            with self.subTest(args=args):
                p=self.call(*args)
                self.assertEqual(p.returncode,2); self.assertIn('INVALID_LAUNCHER_ARGUMENTS',p.stderr)
                self.assertNotIn('"module":',p.stdout)

    def test_plan_reaches_real_python_cli_and_keeps_actual_sqlite_bytes(self):
        from tests.test_ledger_reports import fixture
        self.setup_installation(self.current)
        # No shim package: run the actual module and dependencies, with no token.
        for p in (self.checkout/'hybrid_engine').glob('*.py'): p.unlink()
        ledger=self.home/'zeynal-test-isolated/data/live-nba/nba-hybrid.sqlite'
        ledger.parent.mkdir(parents=True); fixture(ledger,settled=False)
        before=ledger.read_bytes(); reply=self.json_reply(self.call('--player-inputs-plan',real_module=True))
        self.assertEqual(reply['format'],'PLAYER_INPUT_BATCH_V1'); self.assertEqual(reply['status'],'DRY_RUN')
        self.assertTrue(reply['database_bytes_unchanged']); self.assertEqual(ledger.read_bytes(),before)
        self.assertFalse((self.home/'zeynal-test-isolated/data/player-shadow').exists())
        self.assertFalse((self.home/'.zeynal-elite-test-token').exists())
