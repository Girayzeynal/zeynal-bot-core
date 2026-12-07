"""Offline startup gate, exact source routing, no Telegram or provider."""
from pathlib import Path
import ast
import unittest
from p0_test_cleanup import SyntheticDirectory
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused
from hybrid_engine.p0_segment_startup import open_startup_view, BudgetedRosterOnly

class StartupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=SyntheticDirectory();self.root=Path(self.tmp.name)
        self.legacy=self.root/'legacy';self.legacy.mkdir()
        self.data=self.root/'bot-data';self.data.mkdir()
        self.old=self.legacy/'proof.json';self.old.write_bytes(b'old')
        self.view=NativeP0Archive.create(self.legacy,self.root/'workspace',physical_floor=0)
        self.env=dict(ZEYNAL_NBA_P0_SEGMENT_ENABLED='1',
            ZEYNAL_NBA_P0_SEGMENT_WORKSPACE=str(self.view.workspace),
            ZEYNAL_NBA_P0_SEGMENT_BASELINE_SHA256=self.view.baseline_sha256,
            ZEYNAL_NBA_P0_ARCHIVE_ROOT=str(self.legacy),
            ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS='1',ZEYNAL_TEST_PROVIDER_QUOTA_HOLD='1',
            ZEYNAL_TEST_MARKET_AUTO_ENABLED='0')
    def tearDown(self):self.tmp.cleanup()
    def open(self,env=None,**kw):
        return open_startup_view(self.env if env is None else env,self.data,nba_enabled=kw.get('nba_enabled',True),replay_only=kw.get('replay_only',False))
    def test_default_and_pinned_startup(self):
        self.assertIsNone(self.open({}))
        v=self.open()
        self.assertEqual(v.root,self.view.root)
        self.assertEqual(self.old.read_bytes(),b'old')
        self.assertEqual(list(self.data.iterdir()),[])
        self.assertEqual(list(v.segments.iterdir()),[])
    def test_invalid_config_is_fail_closed(self):
        for key,value in [('ZEYNAL_NBA_P0_SEGMENT_ENABLED','0'),('ZEYNAL_NBA_P0_SEGMENT_BASELINE_SHA256','0'*64),
                          ('ZEYNAL_NBA_P0_SEGMENT_WORKSPACE',str(self.legacy)),('ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS','0'),
                          ('ZEYNAL_TEST_PROVIDER_QUOTA_HOLD','0'),('ZEYNAL_TEST_MARKET_AUTO_ENABLED','1')]:
            with self.subTest(key=key),self.assertRaises((StorageRefused,ValueError)):
                self.open(dict(self.env,**{key:value}))
        with self.assertRaises(StorageRefused):self.open(replay_only=True)
        with self.assertRaises(StorageRefused):self.open(nba_enabled=False)
    def test_tampered_view_refused_and_legacy_intact(self):
        copied=self.view.root/'proof.json';copied.chmod(0o600);copied.write_bytes(b'bad')
        with self.assertRaisesRegex(StorageRefused,'NATIVE_PIN'):self.open()
        self.assertEqual(self.old.read_bytes(),b'old')
        with self.assertRaisesRegex(StorageRefused,'BUDGETED_CYCLE'):BudgetedRosterOnly().review({})
    def test_bot_source_contains_explicit_shared_view(self):
        tree=ast.parse((Path(__file__).resolve().parents[1]/'hybrid_engine'/'test_bot.py').read_text())
        fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='install_isolated_services')
        calls=[n for n in ast.walk(fn) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='P0AutomaticSources']
        self.assertEqual(len(calls),1)
        self.assertTrue(any(k.arg=='archive_view' and isinstance(k.value,ast.Name) and k.value.id=='p0_view' for k in calls[0].keywords))

if __name__=='__main__':unittest.main()
