"""Offline cutover tests: no credentials or Telegram."""
from pathlib import Path
import fcntl
import os
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused
from hybrid_engine.p0_segment_provision import prepare
from hybrid_engine.p0_segment_startup import open_startup_view


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.legacy=self.root/'legacy';self.legacy.mkdir()
        self.data=self.root/'bot';self.data.mkdir()
        self.lock=self.data/'test-bot.lock';self.lock.write_bytes(b'')
        self.control=self.legacy/'.nba-p0-cycle.lock';self.control.write_bytes(b'123')
        self.proof=self.legacy/'proof.json';self.proof.write_bytes(b'original')
        self.workspace=self.root/'fresh'
    def tearDown(self):self.tmp.cleanup()
    def prepare(self,**kw):
        return prepare(self.legacy,self.workspace,self.lock,**kw)
    def test_requires_quiescence_and_refuses_active_poller(self):
        with self.assertRaisesRegex(StorageRefused,'QUIESCENCE'):
            self.prepare()
        with self.lock.open('rb') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(StorageRefused,'WRITER_ACTIVE'):
                self.prepare(all_writers_stopped=True)
        self.assertFalse(self.workspace.exists())
        self.assertEqual(self.lock.read_bytes(),b'')
    def test_refuses_active_source_cycle(self):
        with self.control.open('rb') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(StorageRefused,'WRITER_ACTIVE'):
                self.prepare(all_writers_stopped=True)
        self.assertFalse(self.workspace.exists())
        self.assertEqual(self.control.read_bytes(),b'123')
    def test_prepare_and_bind_legacy_no_overwrite(self):
        before={p.name:(p.read_bytes(),p.stat().st_mode) for p in self.legacy.iterdir()}
        result=self.prepare(all_writers_stopped=True)
        self.assertEqual(result['status'],'P0_WORKSPACE_PREPARED_NOT_LIVE')
        self.assertEqual(result['legacy_files'],1)
        self.assertEqual(result['incremental_bytes'],0)
        self.assertFalse(result['bot_started'])
        self.assertEqual(before,{p.name:(p.read_bytes(),p.stat().st_mode) for p in self.legacy.iterdir()})
        view=NativeP0Archive(self.workspace,result['baseline_sha256'])
        view.verify_legacy(self.legacy)
        with self.assertRaisesRegex(StorageRefused,'WORKSPACE_EXISTS'):
            self.prepare(all_writers_stopped=True)
        self.control.write_bytes(b'124')
        with self.assertRaisesRegex(StorageRefused,'COOLDOWN_CHANGED'):
            view.verify_legacy(self.legacy)
    def test_startup_refuses_stale_or_wrong_legacy(self):
        result=self.prepare(all_writers_stopped=True)
        env=dict(ZEYNAL_NBA_P0_SEGMENT_ENABLED='1',
            ZEYNAL_NBA_P0_SEGMENT_WORKSPACE=str(self.workspace),
            ZEYNAL_NBA_P0_SEGMENT_BASELINE_SHA256=result['baseline_sha256'],
            ZEYNAL_NBA_P0_ARCHIVE_ROOT=str(self.legacy),
            ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS='1',ZEYNAL_TEST_PROVIDER_QUOTA_HOLD='1',
            ZEYNAL_TEST_MARKET_AUTO_ENABLED='0')
        self.assertIsNotNone(open_startup_view(env,self.data,nba_enabled=True,replay_only=False))
        other=self.root/'other';other.mkdir();(other/'proof.json').write_bytes(b'original')
        with self.assertRaisesRegex(StorageRefused,'LEGACY_BINDING'):
            open_startup_view(dict(env,ZEYNAL_NBA_P0_ARCHIVE_ROOT=str(other)),self.data,nba_enabled=True,replay_only=False)
        self.proof.write_bytes(b'modified')
        with self.assertRaisesRegex(StorageRefused,'LEGACY_CHANGED'):
            open_startup_view(env,self.data,nba_enabled=True,replay_only=False)

if __name__=='__main__':unittest.main()
