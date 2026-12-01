from unittest import TestCase
from unittest.mock import patch
from hybrid_engine.rotation_report import render,result_metrics
class RotationReportTests(TestCase):
    def test_no_records_does_not_invent_forecast(self):
        with patch('hybrid_engine.rotation_report.records',return_value=([],{},0)):
            self.assertIn('Yeni tahmin üretilmedi',render('/tmp/a','/tmp/b')[0])
            self.assertIn('Henüz gerçek hata',render('/tmp/a','/tmp/b',['results'])[0])
    def test_invalid_args(self):
        self.assertIn('Kullanım',render('/tmp/a','/tmp/b',['x','y'])[0])
    def test_final_metrics_and_pending(self):
        from hybrid_engine.rotation_joint import MARKETS
        p=dict(simulation=dict(markets={k:dict(total=dict(mean=50*len(v),p10=40*len(v),p90=60*len(v),p05=35*len(v),p95=65*len(v)),
            home=dict(mean=26*len(v)),away=dict(mean=24*len(v))) for k,v in MARKETS.items()}))
        r=dict(season='2026/2027',actual=[100,100],actual_periods=dict(home=[25]*4,away=[25]*4),
            label_available_utc=20,fixture_start_utc=10,prediction=[101,100])
        entries=[(1,1,'x',p,r),(2,2,'y',p,dict(r,actual=None))]
        m=result_metrics(entries,30)['2026/2027']
        self.assertEqual((m['matched'],m['pending']),(1,1))
        self.assertEqual(m['markets']['FULL']['mae'],0)
        self.assertEqual(m['original_total_mae'],1)
        self.assertEqual(m['paired']['TOTAL']['mae_delta'],-1)
        self.assertEqual(m['paired']['HOME']['mae_delta'],3)
        self.assertEqual(m['paired']['AWAY']['mae_delta'],4)
        self.assertEqual(m['paired']['MARGIN']['mae_delta'],7)
        self.assertEqual(m['day_clusters'],1)

    def test_audit_reason_visible(self):
        def fake(*args,diagnostics,**kwargs):
            diagnostics.append(dict(receipt='a'*64,reason='ROTATION_SIMULATION_REPLAY'))
            return [],{'ROTATION_SIMULATION_REPLAY':1},4
        with patch('hybrid_engine.rotation_report.records',side_effect=fake):
            s=' '.join(render('/tmp/a','/tmp/b',['audit']))
            self.assertIn('ROTATION_SIMULATION_REPLAY',s)
            self.assertIn('aaaaaaaaaaaaaaaa',s)
            self.assertIn('Dışlanan: 1',s)
    def test_list_all_and_no_future_recomputation(self):
        rows=[(1,1,str(i),{},dict(fixture_start_utc=9999999999,home='Home'+str(i),away='Away',provider_fixture_ids=[str(i)],fixture_id=str(i))) for i in range(11)]
        with patch('hybrid_engine.rotation_report.records',return_value=(rows,{},0)):
            s=' '.join(render('/tmp/a','/tmp/b',['list'],now=1))
            self.assertIn('Home10',s)
            self.assertIn('/rotation 10',s)


    def test_calibration_command_calls_existing_prequential_module(self):
        with patch('hybrid_engine.rotation_report.records',return_value=([],{},0)), \
             patch('hybrid_engine.rotation_calibration.render',return_value=['CALIBRATION']) as review:
            self.assertEqual(render('/tmp/a','/tmp/b',['calibration'],now=30),['CALIBRATION'])
            review.assert_called_once_with([],30,{},0)

    def test_period_summary_uses_same_bound_market_card_values(self):
        from hybrid_engine.current_assessment_ui import current_period_market_summary
        def card(part,kind,line,mean,side):
            return dict(period=part,market=kind,line=line,mean=mean,side=side,
                        current=True,provider='The Odds API',bookmaker={'id':'one'})
        summary=current_period_market_summary([
            card('1Q','TOTAL',59.5,57.,'under'),
            card('1Q','HOME_HANDICAP',-2.5,4.,'over')])
        self.assertIn('Toplam 57,0/59,5 Δ -2,5 ALT',summary)
        self.assertIn('Hcp 4,0/-2,5 Δ 1,5 EV KARŞILAR',summary)
        self.assertIn('2Ç · Toplam barem yok',summary)
        self.assertIn('Kalibre edilmiş güven yok',summary)

    def test_period_summary_does_not_select_arbitrary_alternate_line(self):
        from hybrid_engine.current_assessment_ui import current_period_market_summary
        cards=[dict(period='FULL',market='TOTAL',line=line,mean=218.2,side='over',
                    current=True,provider='The Odds API',bookmaker={'id':'one'}) for line in (192.5,214.5)]
        summary=current_period_market_summary(cards)
        self.assertIn('MS · Toplam 2 farklı barem',summary)
        self.assertNotIn('192,5',summary)
