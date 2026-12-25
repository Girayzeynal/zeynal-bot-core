"""/cekirdek_koruma: authorised, typed-confirmation operator command (scratch archives only)."""
import asyncio
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hybrid_engine import core_guard_command as cmd
from hybrid_engine import core_table_guard as guard
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from tests.test_archive_inventory import Base

RELEASE = "0123456789abcdef0123456789abcdef01234567"


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class CommandTests(Base):
    def setUp(self):
        super().setUp()
        self.settle()

    def run_command(self, args, user_id=42, env='42', release=RELEASE, reader='default', loop=None):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        data = {} if reader is None else dict(accuracy_reports=self.reader if reader == 'default' else reader)
        context = SimpleNamespace(args=list(args), application=SimpleNamespace(bot_data=data))
        with patch.dict('os.environ', {}, clear=False):
            for name, value in (('ZEYNAL_RESULT_SETTLEMENT_USER_IDS', env), ('ZEYNAL_RELEASE_SHA', release)):
                os.environ.pop(name, None)
                if value is not None:
                    os.environ[name] = value
            if loop is None:
                asyncio.run(cmd.telegram_command(update, context))
            else:
                loop.run_until_complete(cmd.telegram_command(update, context))
        return '\n'.join(c.args[0] for c in reply.await_args_list)

    def check_token(self, release=RELEASE):
        text = self.run_command(['kontrol'], release=release)
        return next(l for l in text.splitlines() if l.startswith('Kontrol belirteci: ')).split(': ')[1]

    def apply_args(self, confirm=cmd.CONFIRM_TOKEN, token=None):
        return ['uygula', confirm, token or self.check_token()]

    # --- access and usage -------------------------------------------------------------
    def test_only_authorised_users(self):
        self.assertIn('/cekirdek_koruma kapalı: yetkili kullanıcı yapılandırılmadı', self.run_command(['kontrol'], env=None))
        self.assertIn('/cekirdek_koruma kapalı', self.run_command(['kontrol'], env='42,'))
        self.assertEqual(self.run_command(['kontrol'], user_id=7), '/cekirdek_koruma için yetkiniz yok.')
        before = file_sha(self.path)
        self.assertEqual(self.run_command(self.apply_args(), user_id=7), '/cekirdek_koruma için yetkiniz yok.')
        self.assertEqual(file_sha(self.path), before)

    def test_usage(self):
        for args in ([], ['x'], ['kontrol', 'x'], ['uygula'], ['uygula', cmd.CONFIRM_TOKEN],
                     ['uygula', cmd.CONFIRM_TOKEN, 'a' * 64, 'x']):
            with self.subTest(args=args):
                self.assertEqual(self.run_command(args), cmd.USAGE)
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', self.run_command(['kontrol'], reader=None))

    # --- kontrol ----------------------------------------------------------------------
    def test_check_is_read_only_and_shows_what_apply_needs(self):
        before = file_sha(self.path)
        text = self.run_command(['kontrol'])
        self.assertEqual(file_sha(self.path), before)
        self.assertIn('ZEYNAL | ÇEKİRDEK TABLO KORUMASI | kontrol | salt okunur', text)
        token = guard.inspect(self.path, release=RELEASE)['token']
        self.assertIn(f'Kontrol belirteci: {token}', text)
        self.assertIn(f'Çalışan sürüm: {RELEASE}', text)
        self.assertIn(f'SQLite: {sqlite3.sqlite_version} | journal: ', text)
        self.assertRegex(text, r'Şema: OK \| tanım özeti: [0-9a-f]{64}')
        self.assertIn('Koruma: MISSING (eksik: analysis_result_no_overwrite, live_analysis_no_overwrite, '
                      'live_receipt_no_overwrite)', text)
        for table in guard.TABLE_KEYS:
            self.assertRegex(text, rf'{table}: \d+ satır \| SHA-256 [0-9a-f]{{64}}')
        self.assertIn(f'Uygulamak için: /cekirdek_koruma uygula APPLY-CORE-GUARD {token}', text)
        self.assertIn('Salt okunur: hiçbir kayıt veya şema yazılmadı.', text)

    def test_check_without_a_known_release_offers_no_apply_line(self):
        text = self.run_command(['kontrol'], release=None)
        self.assertIn('Çalışan sürüm: BİLİNMİYOR', text)
        self.assertNotIn('Uygulamak için', text)

    # --- uygula refusals: nothing written -----------------------------------------------
    def test_every_confirmation_mismatch_writes_nothing(self):
        token = self.check_token()
        cases = {
            'confirm_text': (['uygula', 'apply-core-guard', token], {}, 'Onay metni hatalı'),
            'malformed_token': (['uygula', cmd.CONFIRM_TOKEN, 'xyz'], {}, 'Kontrol belirteci geçersiz'),
            'made_up_token': (['uygula', cmd.CONFIRM_TOKEN, 'f' * 64], {}, 'CORE_GUARD_SNAPSHOT_CHANGED'),
            'short_token': (['uygula', cmd.CONFIRM_TOKEN, token[:16]], {}, 'Kontrol belirteci geçersiz'),
            'other_release': (['uygula', cmd.CONFIRM_TOKEN, token], dict(release='f' * 40), 'CORE_GUARD_SNAPSHOT_CHANGED'),
            'unknown_release': (['uygula', cmd.CONFIRM_TOKEN, token], dict(release=None), 'Çalışan sürüm bilinmiyor'),
            'malformed_release': (['uygula', cmd.CONFIRM_TOKEN, token], dict(release='abc'), 'Çalışan sürüm bilinmiyor'),
        }
        before = file_sha(self.path)
        for name, (args, extra, expected) in cases.items():
            with self.subTest(name):
                text = self.run_command(args, **extra)
                self.assertIn(expected, text)
                self.assertIn('Hiçbir şey yazılmadı' if 'SNAPSHOT' in expected else 'hiçbir şey yazılmadı', text)
                self.assertEqual(file_sha(self.path), before)
        self.assertEqual(guard.verify(self.path)['status'], 'MISSING')

    def test_a_new_forecast_between_check_and_apply_refuses(self):
        token = self.check_token()
        self.commit(self.games[1], 'c' * 64)                 # the bot writes a new forecast meanwhile
        before = file_sha(self.path)
        text = self.run_command(['uygula', cmd.CONFIRM_TOKEN, token])
        self.assertIn('uygulanmadı: CORE_GUARD_SNAPSHOT_CHANGED', text)
        self.assertIn('yeni belirteç alın', text)
        self.assertNotIn('geri alındı', text)
        self.assertEqual(file_sha(self.path), before)
        self.assertIn('Commit sonrası doğrulama: GUARDED',
                      self.run_command(self.apply_args()))         # a fresh check's token then works

    def test_post_commit_verification_failure_is_not_reported_as_rollback(self):
        token = self.check_token()
        with patch.object(guard, 'verify', side_effect=sqlite3.OperationalError('database is locked')):
            text = self.run_command(['uygula', cmd.CONFIRM_TOKEN, token])
        self.assertIn('ZEYNAL | ÇEKİRDEK TABLO KORUMASI | uygulandı', text)
        self.assertIn('İşlem commit edildi. Commit sonrası doğrulama başarısız veya belirsiz: UNKNOWN (OperationalError)', text)
        self.assertIn('Geri alındığı iddia edilmiyor', text)
        self.assertNotIn('geri alındı;', text)
        self.assertNotIn('uygulanmadı', text)
        self.assertEqual(guard.verify(self.path)['status'], 'GUARDED')     # the commit did happen

    def test_guard_refusal_is_reported_and_rolled_back(self):
        token = self.check_token()                           # taken while the schema was still valid
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE UNIQUE INDEX extra ON live_analysis_snapshots(sha256)')
        before = file_sha(self.path)
        text = self.run_command(['uygula', cmd.CONFIRM_TOKEN, token])
        self.assertEqual(text, '/cekirdek_koruma uygulanmadı: CORE_GUARD_EXTRA_UNIQUE_INDEX. '
                               'Yazma işlemi tamamlanmadı ve geri alındı; hiçbir kayıt değiştirilmedi.')
        self.assertEqual(file_sha(self.path), before)
        self.assertFalse(cmd._RUNNING.locked())

    # --- uygula success -------------------------------------------------------------------
    def test_confirmed_apply_creates_the_guard_and_proves_rows_unchanged(self):
        check = self.run_command(['kontrol'])
        text = self.run_command(self.apply_args())
        self.assertIn('ZEYNAL | ÇEKİRDEK TABLO KORUMASI | uygulandı', text)
        self.assertIn('Oluşturulan tetikleyici: analysis_result_no_overwrite, live_analysis_no_overwrite, '
                      'live_receipt_no_overwrite', text)
        self.assertIn('Commit sonrası doğrulama: GUARDED', text)
        for table in guard.TABLE_KEYS:
            line = next(l for l in text.splitlines() if l.startswith(f'{table}: önce'))
            self.assertTrue(line.endswith('| AYNI'), line)
            digest = next(l for l in check.splitlines() if l.startswith(f'{table}:')).rsplit(' ', 1)[1]
            self.assertIn(digest, line)                                    # same rows the check showed
        self.assertEqual(guard.verify(self.path)['status'], 'GUARDED')
        again = self.run_command(self.apply_args())
        self.assertIn('Oluşturulan tetikleyici: yok', again)
        self.assertIn('Koruma: GUARDED', self.run_command(['kontrol']))
        self.assertNotIn('Uygulamak için', self.run_command(['kontrol']))

    def test_broken_schema_is_reported_without_a_token(self):
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE UNIQUE INDEX extra ON live_analysis_snapshots(sha256)')
        text = self.run_command(['kontrol'])
        self.assertIn('Şema: CORE_GUARD_EXTRA_UNIQUE_INDEX', text)
        self.assertIn('Kontrol belirteci: YOK (şema doğrulanamadı)', text)
        self.assertIn('Satır özetleri hesaplanmadı: şema doğrulanamadı; uygulama yapılamaz.', text)
        self.assertNotIn('Uygulamak için', text)

    def test_unknown_storage_class_is_reported_by_code(self):
        with patch.object(guard, 'row_digests', side_effect=TypeError('CORE_GUARD_UNKNOWN_STORAGE_CLASS')):
            text = self.run_command(['kontrol'])
        self.assertEqual(text, '/cekirdek_koruma kontrol edilemedi: CORE_GUARD_UNKNOWN_STORAGE_CLASS. Hiçbir şey yazılmadı.')

    def test_reader_path_is_the_ledger_file(self):
        self.assertEqual(RuntimeLedgerReports(self.path).path, Path(self.path).absolute())

    # --- one run at a time ----------------------------------------------------------------
    def test_timeout_keeps_the_lock_until_the_worker_really_ends(self):
        gate, started = threading.Event(), threading.Event()
        real = guard.inspect
        def slow(path, **kwargs):
            started.set()
            gate.wait(5)
            return real(path, **kwargs)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        with patch.object(guard, 'inspect', slow), patch.object(cmd, 'TIMEOUT_SECONDS', 0.05):
            text = self.run_command(['kontrol'], loop=loop)
            self.assertIn('REPORT_TIMEOUT', text)
            self.assertTrue(started.is_set())
            self.assertIn('zaten çalışıyor', self.run_command(['kontrol'], loop=loop))
            gate.set()
            for _ in range(100):
                if not cmd._RUNNING.locked():
                    break
                loop.run_until_complete(asyncio.sleep(0.02))
        self.assertFalse(cmd._RUNNING.locked())
        self.assertIn('Şema: OK', self.run_command(['kontrol']))
