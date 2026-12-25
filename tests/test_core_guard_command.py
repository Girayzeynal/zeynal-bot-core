"""/cekirdek_koruma: authorised, typed-confirmation operator command (scratch archives only)."""
import asyncio
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hybrid_engine import core_guard_command as cmd
from hybrid_engine import core_table_guard as guard
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from tests.test_archive_inventory import Base

RELEASE = "0123456789abcdef0123456789abcdef01234567"


def file_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Harness(Base):
    """Scratch archive and a fake Telegram update; holds no tests itself."""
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



class CommandTests(Harness):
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


def corrupt_copy(directory, rows=300):
    """A scratch file whose index no longer matches its table: integrity_check reports rows, it does not raise."""
    path = Path(directory) / 'corrupt.sqlite'
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE t(a INTEGER, b TEXT)')
    db.execute('CREATE INDEX ti ON t(b)')
    db.executemany('INSERT INTO t VALUES(?,?)', [(i, 'v%05d' % (rows - i)) for i in range(rows)])
    db.commit()
    db.execute('PRAGMA writable_schema=ON')
    db.execute("UPDATE sqlite_schema SET sql='CREATE INDEX ti ON t(a)' WHERE name='ti'")
    db.commit()
    db.close()
    return path


class IntegrityCommandTests(Harness):
    """/cekirdek_koruma butunluk: separate, read-only, time-limited integrity_check."""

    def test_integrity_is_read_only_and_separate_from_kontrol(self):
        before = (file_sha(self.path), self.path.stat().st_mtime_ns)
        text = self.run_command(['butunluk'])
        self.assertIn('ZEYNAL | ÇEKİRDEK TABLO KORUMASI | bütünlük | salt okunur', text)
        self.assertIn('integrity_check: ok', text)
        self.assertRegex(text, r'Dosya: \d+\.\d\d MB \(\d+ bayt\) \| sayfa \d+ × \d+ bayt')
        self.assertRegex(text, r'Süre: \d+\.\d{3} sn')
        self.assertIn('Kontrol süresince arşiv yazımı bekler; maç analizi sürerken çalıştırmayın.', text)
        self.assertIn('Salt okunur: hiçbir kayıt veya şema yazılmadı.', text)
        self.assertNotIn('Kontrol belirteci', text)
        self.assertNotIn('Uygulamak için', text)
        self.assertEqual((file_sha(self.path), self.path.stat().st_mtime_ns), before)
        self.assertFalse(cmd._RUNNING.locked())
        # kontrol itself does not run the integrity check
        with patch.object(guard, 'integrity', side_effect=AssertionError('not here')):
            self.assertIn('Şema: OK', self.run_command(['kontrol']))

    def test_usage_and_access(self):
        self.assertIn(f'/cekirdek_koruma butunluk', cmd.USAGE)
        self.assertEqual(self.run_command(['butunluk', 'x']), cmd.USAGE)
        self.assertEqual(self.run_command(['butunluk'], user_id=7), '/cekirdek_koruma için yetkiniz yok.')
        self.assertIn('PRODUCTION_LEDGER_NOT_CONFIGURED', self.run_command(['butunluk'], reader=None))

    def test_damaged_file_is_reported_with_capped_messages_and_nothing_repaired(self):
        path = corrupt_copy(self.path.parent)
        before = file_sha(path)
        report = guard.integrity(path)
        self.assertEqual(report['status'], 'FAILED')
        self.assertEqual(len(report['messages']), guard.INTEGRITY_MAX_MESSAGES)
        self.assertIn('missing from index ti', report['messages'][0])
        self.assertEqual(file_sha(path), before)
        text = cmd.render_integrity(report, RELEASE)
        self.assertIn('integrity_check: HATALI', text)
        self.assertIn('İlk 20 ileti (en fazla 20):', text)
        self.assertIn('· row 1 missing from index ti', text)
        self.assertIn('Hiçbir onarım yapılmadı.', text)
        self.assertNotIn('integrity_check: ok', text)

    def test_time_limit_stops_the_check_and_never_reports_ok(self):
        path = Path(self.path.parent) / 'healthy.sqlite'
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE t(a INTEGER, b TEXT)')
        db.execute('CREATE INDEX ti ON t(b)')
        db.executemany('INSERT INTO t VALUES(?,?)', [(i, 'v%07d' % i) for i in range(20000)])
        db.commit()
        db.close()
        self.assertEqual(guard.integrity(path)['status'], 'OK')
        report = guard.integrity(path, max_seconds=0)
        self.assertEqual(report['status'], 'INTERRUPTED_TIME_LIMIT')
        self.assertEqual(report['messages'], [])
        text = cmd.render_integrity(report, RELEASE)
        self.assertIn('integrity_check: DOĞRULANAMADI (süre sınırı 0 sn doldu)', text)
        self.assertNotIn('integrity_check: ok', text)
        self.assertNotIn('HATALI', text)
        self.assertLess(guard.INTEGRITY_MAX_SECONDS, cmd.TIMEOUT_SECONDS)

    def test_a_failure_to_run_is_reported_without_claiming_a_result(self):
        with patch.object(guard, 'integrity', side_effect=sqlite3.OperationalError('database is locked')):
            text = self.run_command(['butunluk'])
        self.assertEqual(text, '/cekirdek_koruma bütünlük kontrolü yapılamadı: OperationalError. Hiçbir şey yazılmadı.')
        self.assertFalse(cmd._RUNNING.locked())

    def test_messages_are_truncated_by_integrity(self):
        class Rows:
            def fetchall(self):
                return [('y' * 500,)]
        real_connect = sqlite3.connect
        def connect(*args, **kwargs):
            db = real_connect(*args, **kwargs)
            class Wrapped:
                def __getattr__(self, name):
                    return getattr(db, name)
                def execute(self, sql, *rest):
                    return Rows() if sql.startswith('PRAGMA integrity_check') else db.execute(sql, *rest)
            return Wrapped()
        with patch.object(guard.sqlite3, 'connect', connect):
            report = guard.integrity(self.path)
        self.assertEqual(report['status'], 'FAILED')
        self.assertEqual(report['messages'], ['y' * 200])


class IntegrityStopAndLockTests(Harness):
    """The timer/interrupt stop on its own, and what a running check means for an archive write."""

    def big_healthy(self, rows=200000):
        path = Path(self.path.parent) / 'big.sqlite'
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE t(a INTEGER, b TEXT)')
        db.execute('CREATE INDEX ti ON t(b)')
        db.executemany('INSERT INTO t VALUES(?,?)', ((i, 'v%07d' % i) for i in range(rows)))
        db.commit()
        db.close()
        return path

    def test_interrupt_timer_alone_stops_the_check(self):
        """As if the SQLite build never called the progress handler: the timer's interrupt still stops it."""
        path = self.big_healthy()
        real_connect = sqlite3.connect
        handlers = []

        def connect(*args, **kwargs):
            db = real_connect(*args, **kwargs)

            class NoProgressHandler:
                def __getattr__(self, name):
                    return getattr(db, name)

                def set_progress_handler(self, handler, n):
                    handlers.append(handler)          # recorded, never installed

            return NoProgressHandler()

        class EagerTimer:
            """Calls interrupt() repeatedly from another thread until cancelled (no timing guesswork)."""
            created = []

            def __init__(self, interval, function):
                self.interval, self.function, self.stop = interval, function, threading.Event()
                self.thread = threading.Thread(target=self.loop, daemon=True)
                EagerTimer.created.append(self)

            def loop(self):
                while not self.stop.wait(0.001):
                    self.function()

            def start(self):
                self.thread.start()

            def cancel(self):
                self.stop.set()
                self.thread.join(1)

        with patch.object(guard.sqlite3, 'connect', connect), patch.object(guard.threading, 'Timer', EagerTimer):
            report = guard.integrity(path)
        self.assertEqual(report['status'], 'INTERRUPTED_TIME_LIMIT')
        self.assertTrue(handlers and handlers[0] is not None)          # it tried to install one; it was ignored
        timer = EagerTimer.created[0]
        self.assertTrue(timer.stop.is_set())
        self.assertFalse(timer.thread.is_alive())
        self.assertIn('DOĞRULANAMADI', cmd.render_integrity(report, RELEASE))

    def test_real_timer_gets_the_remaining_time_and_is_cancelled(self):
        made = []

        class RecordingTimer:
            def __init__(self, interval, function):
                self.interval, self.function, self.cancelled, self.daemon = interval, function, False, False
                made.append(self)

            def start(self):
                pass

            def cancel(self):
                self.cancelled = True

        with patch.object(guard.threading, 'Timer', RecordingTimer):
            report = guard.integrity(self.path, max_seconds=7)
        self.assertEqual(report['status'], 'OK')
        self.assertEqual(len(made), 1)
        self.assertTrue(0 < made[0].interval <= 7)
        self.assertTrue(made[0].daemon)
        self.assertTrue(made[0].cancelled)

    def test_an_archive_write_during_a_read_lock_fails_cleanly_and_succeeds_after(self):
        """Why the output warns: with journal=delete a reader's shared lock blocks the writer's commit;
        the ledger waits 1 s, then the whole write is rolled back (no partial row), and it works once the
        reader is gone. Scratch archive only."""
        count = lambda: sqlite3.connect(self.path).execute('SELECT count(*) FROM live_analysis_snapshots').fetchone()[0]
        before_rows, before_sha = count(), file_sha(self.path)
        reader = sqlite3.connect(self.path, isolation_level=None)
        self.assertEqual(reader.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        reader.execute('BEGIN')
        reader.execute('SELECT count(*) FROM live_analysis_snapshots').fetchone()
        started = time.monotonic()
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.commit(self.games[1], 'c' * 64)
        waited = time.monotonic() - started
        self.assertIn('locked', str(caught.exception))
        self.assertGreaterEqual(waited, 0.9)
        reader.execute('COMMIT')
        reader.close()
        self.assertEqual((count(), file_sha(self.path)), (before_rows, before_sha))
        self.commit(self.games[1], 'c' * 64)
        self.assertEqual(count(), before_rows + 1)
