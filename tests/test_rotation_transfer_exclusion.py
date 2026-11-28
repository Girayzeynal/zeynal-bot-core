from copy import deepcopy
from datetime import datetime,timezone
from unittest import TestCase
from core.team_identity import digest
from hybrid_engine.rotation_transfer_exclusion import exclude
from hybrid_engine.rotation_minutes_audit import HistoricalMinuteError
from hybrid_engine.rotation_minute_recovery import native_flags

class TransferExclusionTests(TestCase):
    def inputs(self):
        players=[]
        for t in ('9','23'):
            for i in range(6):
                players.append(dict(team_id=t,player_id=t+str(i),minutes_display='40',points=10,
                    historical_starter=False,did_not_play=False,data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP'))
        ghost=dict(team_id='23',player_id='4702384',minutes_display='--',points=0,
                   historical_starter=False,did_not_play=False,data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP')
        players.append(ghost)
        old=dict(league='NBA',season='2026/2027',fixture_id='past',fixture_start_utc=int(datetime(2026,11,26,3,tzinfo=timezone.utc).timestamp()),
            home_team_id='9',away_team_id='23',provider_fixture_ids=['401909324'],teams={'home':{'points':60},'away':{'points':60}},
            scope='FINAL_WITH_OT',regulation_eligible=True,players=players,source={})
        raw={'document_sha256':'d'*64,'document':{'boxscore':{'players':[{'team':{'id':'23'},'statistics':[{'names':['MIN','PTS'],
            'athletes':[{'athlete':{'id':'4702384','displayName':'Nique Clifford'},'stats':['--','0'],
            'didNotPlay':False,'active':False,'starter':False}]}]}]}}}
        e=dict(league='NBA',season='2026/2027',fixture_id='past',player_id='4702384',old_team_id='23',new_team_id='25',
            provider_event='401909324',opponent_id='9',original_box_sha256_prefix=digest(old)[:16],player_name='Nique Clifford',
            home_points=60,away_points=60,trade_date='2026-11-08',historical_game_date_et='2026-11-25',review_date='2026-11-28',
            finding='TRADED_BEFORE_HISTORICAL_GAME_PLAYED_FOR_OTHER_TEAM_SAME_DATE',
            method='HUMAN_REVIEWED_PUBLIC_SOURCES_NOT_NATIVE_HTTP_REPLAY')
        err=HistoricalMinuteError('BOUNDED_HISTORICAL_DISPLAY_MINUTES_REQUIRED',old,ghost,'target')
        return old,raw,err,e
    def test_exact_ghost_exclusion_preserves_all_valid_rows(self):
        old,raw,err,e=self.inputs();before=deepcopy(old)
        new=exclude(old,raw,err,[e])
        self.assertEqual(old,before)
        self.assertEqual(new['players'],old['players'][:-1])
        self.assertEqual(new['teams'],old['teams'])
        self.assertEqual(new['reviewed_transfer_exclusion']['original_box_sha256'],digest(old))
        self.assertIsNone(exclude(old,raw,err,[]))
    def test_refuses_wrong_scope_and_active(self):
        old,raw,err,e=self.inputs()
        with self.assertRaisesRegex(ValueError,'SCOPE_CONFLICT'):exclude(old,raw,err,[dict(e,trade_date='2026-11-26')])
        raw['document']['boxscore']['players'][0]['statistics'][0]['athletes'][0]['active']=True
        with self.assertRaisesRegex(ValueError,'FLAGS_CONFLICT'):exclude(old,raw,err,[e])
    def test_rejects_incomplete_team_minutes(self):
        old,raw,err,e=self.inputs()
        old['players'][0]['minutes_display']='30'
        e['original_box_sha256_prefix']=digest(old)[:16]
        with self.assertRaisesRegex(ValueError,'MINUTES_INCOMPLETE'):exclude(old,raw,err,[e])
