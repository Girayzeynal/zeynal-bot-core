from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from core.team_identity import digest
from hybrid_engine.boxes import publish_json
from hybrid_engine.rotation_minutes_audit import scan,render,HistoricalMinuteError
from hybrid_engine.player_minutes import historical_minutes

class RotationMinuteAuditTests(TestCase):
    def test_read_only_deduplicated_invalid_values(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);folder=root/'past-boxes';folder.mkdir()
            base=dict(team_id='27',data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP',did_not_play=False)
            source=dict(provider='ESPN_NBA')
            b=dict(league='NBA',regulation_eligible=True,fixture_id='old',source=source,source_digest=digest(source),
                provider_fixture_ids=['401234567'],players=[
                dict(base,player_id='1',minutes_display='25:12'),
                dict(base,player_id='2',minutes_display='--'),
                dict(base,player_id='3',minutes_display=None,did_not_play=True)])
            doc=dict(format='HYBRID_BOX_ARCHIVE_V1',games=[b,b])
            p=folder/('boxes-'+digest(doc)+'.json');publish_json(p,doc);before=p.read_bytes()
            r=scan(root)
            self.assertEqual((r['files'],r['boxes'],r['total_errors']),(1,1,1))
            self.assertEqual(r['details'][0]['player'],'2')
            self.assertIn('401234567',' '.join(render(root)))
            self.assertEqual(p.read_bytes(),before)
    def test_parser_stays_strict(self):
        row=dict(data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP',minutes_display='--')
        with self.assertRaisesRegex(ValueError,'BOUNDED_HISTORICAL_DISPLAY_MINUTES_REQUIRED'):historical_minutes(row)
        e=HistoricalMinuteError('BOUNDED_HISTORICAL_DISPLAY_MINUTES_REQUIRED',
            dict(fixture_id='past',source={},provider_fixture_ids=[]),row,'target')
        self.assertEqual(str(e),'BOUNDED_HISTORICAL_DISPLAY_MINUTES_REQUIRED')
        self.assertEqual(e.detail['target'],'target')
    def test_bad_digest_not_admitted(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);d=root/'past-boxes';d.mkdir()
            (d/'boxes-bad.json').write_text('{}')
            self.assertEqual(scan(root)['invalid'],1)
