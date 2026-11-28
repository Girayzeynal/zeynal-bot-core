from copy import deepcopy
from unittest import TestCase
from hybrid_engine.rotation_minute_recovery import compatible,native_flags
from hybrid_engine.player_minutes import historical_minutes

class MinuteRecoveryTests(TestCase):
    def box(self):
        players=[]
        for t in ('1','2'):
            for i in range(6):
                players.append(dict(team_id=t,player_id=t+str(i),minutes_display='40',points=0,
                    did_not_play=False,data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP'))
        players.append(dict(team_id='1',player_id='17',minutes_display='--',points=0,
            did_not_play=False,data_kind='POSTGAME_ACTUAL_NOT_PREMATCH_LINEUP'))
        return dict(league='NBA',season='2026/2027',fixture_id='past',fixture_start_utc=1,
            home_team_id='1',away_team_id='2',provider_fixture_ids=['123'],teams={},scope='FINAL_WITH_OT',
            regulation_eligible=True,players=players)
    def test_explicit_dnp_or_valid_minutes_only(self):
        old=self.box();new=deepcopy(old)
        with self.assertRaises(ValueError):compatible(old,new)
        new['players'][-1]['did_not_play']=True
        self.assertEqual(compatible(old,new),new)
        self.assertEqual(old['players'][-1]['minutes_display'],'--')
        new['players'][0]['minutes_display']='39'
        with self.assertRaisesRegex(ValueError,'KNOWN_ROW_CONFLICT'):compatible(old,new)
    def test_valid_zero_from_source_not_imputed(self):
        old=self.box();new=deepcopy(old);new['players'][-1]['minutes_display']='0'
        self.assertEqual(compatible(old,new),new)
    def test_flags_distinguish_false_and_missing(self):
        r={'document':{'boxscore':{'players':[{'team':{'id':'1'},'statistics':[{'names':['MIN','PTS'],
            'athletes':[{'athlete':{'id':'17'},'stats':['--','0'],'didNotPlay':False}]}]}]}}}
        self.assertEqual(native_flags(r,'1','17')['did_not_play'],'False')
        self.assertEqual(native_flags(r,'1','17')['active'],'null')
