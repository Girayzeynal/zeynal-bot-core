from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from core.team_identity import digest
from hybrid_engine.data_agent import DataAgent,source_audit,inspect_snapshot,OBS,GAP,BAD
from tests.test_ledger_reports import fixture
from tests.test_season_archive_audit import NOW


class SourceAssets:
    def __init__(self,receipts):self.receipts=receipts
    def read(self,ref):
        return self.receipts[ref['file']]


class AgentTests(TestCase):
    def test_receipt_pin_and_clock_are_not_invented(self):
        r=dict(status='DOCUMENT_RECEIVED',provider='ESPN',http_status=200,source_url='https://example.test/a',
               observed_at_utc=100,ingested_at_utc=101,document={'v':1})
        r['document_sha256']=digest(r['document'])
        p=dict(source_assets=[{'file':'one'}],prediction_generated_at_utc=102,input_clocks=[dict(r)])
        out=source_audit(p,SourceAssets({'one':r}))
        self.assertEqual(out['matched'],1);self.assertEqual(out['pin_matches'],1)
        r['ingested_at_utc']=103
        out=source_audit(p,SourceAssets({'one':r}))
        self.assertEqual(out['late'],1);self.assertEqual(out['matched'],0)
        r['document']={'v':2}
        self.assertEqual(source_audit(p,SourceAssets({'one':r}))['invalid'],1)

    def test_missing_fields_are_not_success(self):
        p=dict(fixture_id='fixture',league='NBA',model_digest='m',prediction_generated_at_utc=100,
               missing_data=['rotation','injuries','market','verified_pace'],prediction={})
        row=dict(fixture_id='fixture',league='NBA',model_digest='m',snapshot_sha256=digest(p),
                 fixture_start_utc=1000,first_archived_at_utc=110,actual=None)
        flags=inspect_snapshot(row,p,SourceAssets({}))['fields']
        self.assertEqual(flags['raw_source'],GAP);self.assertEqual(flags['rotation'],GAP)
        self.assertEqual(flags['injuries'],GAP);self.assertEqual(flags['pace'],GAP)
        self.assertEqual(flags['fixture'],OBS);self.assertEqual(flags['results'],GAP)

    def test_read_only_archive_all_rows_and_unique_matches(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'games.sqlite';fixture(path,models=2)
            before=path.read_bytes()
            agent=DataAgent((path,path))
            agent.step(NOW)
            self.assertEqual(agent.index,2);self.assertEqual(len(agent.unique),1)
            self.assertEqual(len(agent.settled),1);self.assertIsNotNone(agent.finished)
            self.assertEqual(path.read_bytes(),before)
            self.assertIn('canlı sorgu 0',' '.join(agent.render()))


    def test_post_generation_pin_not_hidden_as_success(self):
        pins=[dict(observed_at_utc=101,ingested_at_utc=102)]
        p=dict(fixture_id='fixture',league='NBA',model_digest='m',prediction_generated_at_utc=100,
               input_clocks=pins,source_digest=digest(pins),prediction={})
        row=dict(fixture_id='fixture',league='NBA',model_digest='m',snapshot_sha256=digest(p),
                 fixture_start_utc=1000,first_archived_at_utc=110,actual=None)
        result=inspect_snapshot(row,p,SourceAssets({}))
        self.assertEqual(result['fields']['source_clock'],BAD)
        self.assertEqual(result['source_audit']['clock_post_generation_prearchive_pins'],1)
        self.assertEqual(result['source_audit']['clock_invalid_order_or_post_archive_pins'],0)
        self.assertEqual(result['source_audit']['clock_digest_mismatch_records'],0)


    def test_split_publication_clock_keeps_original_feature_cutoff(self):
        r=dict(status='DOCUMENT_RECEIVED',http_status=200,provider='ESPN',source_url='https://example.test/fixture',
               observed_at_utc=102,ingested_at_utc=103,document={'x':1})
        r['document_sha256']=digest(r['document'])
        f=dict(observed_at_utc=98,ingested_at_utc=99)
        q={k:v for k,v in r.items() if k!='document'}
        pins=[f,q]
        p=dict(fixture_id='fixture',league='NBA',model_digest='m',prediction_generated_at_utc=100,created_at_utc=105,
               input_clocks=pins,source_digest=digest(pins),feature_input_clocks=[f],publication_input_clocks=[q],
               feature_source_digest=digest([f]),publication_source_digest=digest([q]),prediction={},
               source_assets=[{'file':'one'}])
        row=dict(fixture_id='fixture',league='NBA',model_digest='m',snapshot_sha256=digest(p),
                 fixture_start_utc=1000,first_archived_at_utc=110,actual=None)
        result=inspect_snapshot(row,p,SourceAssets({'one':r}))
        self.assertEqual(result['fields']['source_clock'],OBS)
        self.assertEqual(result['source_audit']['late'],0)
        self.assertEqual(result['source_audit']['pin_matches'],1)
        self.assertEqual(result['fields']['raw_source'],GAP)
