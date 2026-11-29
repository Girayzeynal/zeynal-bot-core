from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase,IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,patch
from core.team_identity import digest
from hybrid_engine.rotation_premium import panels,present,install,LABELS,unique_market_pages
from hybrid_engine.telegram_premium_ui import page_view

NOW=1796000000
def packet():
    s=dict(fixture_id='f',fixture_start_utc=NOW+3600,home={'official_name':'Home & Team'},away={'official_name':'Away'})
    band=dict(mean=100.,p05=80,p10=85,p90=115,p95=120)
    m={k:dict(total=dict(band,mean=200.),home=dict(band),away=dict(band),margin=dict(band,mean=0.)) for k,_ in LABELS}
    p=dict(fixture_id='f',original_snapshot_sha256=digest(s),fixture_start_utc=s['fixture_start_utc'],generated_at_utc=NOW-10,
        production_enabled=False,forecast_changed=False,calibrated=False,residual_games=83,simulation=dict(scenarios=8192,markets=m))
    row=dict(fixture_id='f',snapshot_sha256=digest(s))
    return s,(NOW-10,NOW-9,'a'*64,p,row)

def response():
    s,r=packet()
    keys=('period','ranges','market','audit','roster','archive')
    old=dict(summary='OLD SUMMARY',sections={k:'OLD '+k for k in keys},section_pages={k:['OLD '+k] for k in keys},
        chat_id=1,tipoff_utc=s['fixture_start_utc'],iddaa_first_half_total=99)
    markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(callback_data='zui:123456789abc:period')]])
    return dict(status='ANALYSIS_OK',snapshot=s,reply_markup=markup,html='OLD',html_parts=['OLD']),{'123456789abc':old},r

def prematch_minutes(receipt):
    from hybrid_engine.fixture_rotation_input import SOURCE
    return (*receipt[:3],dict(receipt[3],rotation_source=SOURCE,rotation_valid_until_utc=NOW+60),receipt[4])

def sample_paths():
    import numpy as np
    return np.full((8192,4,2),25,dtype=np.int32)

class PremiumTests(TestCase):
    def test_active_late_minutes_use_new_score_and_expiry_restores_history(self):
        from hybrid_engine.fixture_rotation_input import SOURCE
        from hybrid_engine.rotation_premium import lookup

        snapshot,first=packet()
        updated=(*first[:2],'b'*64,dict(first[3],rotation_source=SOURCE,
            rotation_valid_until_utc=NOW+20),first[4])
        with patch('hybrid_engine.rotation_premium.records',return_value=([first,updated],{},0)):
            self.assertEqual(lookup('root','ledger',snapshot,NOW),updated)
            self.assertEqual(lookup('root','ledger',snapshot,NOW+20),first)

    def test_coherent_archive_and_preserved_legacy(self):
        res,cache,r=response();before=deepcopy(cache);snapshot=deepcopy(res['snapshot'])
        out=present(res,cache,r,NOW)
        e=cache['123456789abc'];self.assertIn('Home &amp; Team',out['html'])
        self.assertIn('200,00',out['html']);self.assertIn('Yeni canlı hesap değil',out['html'])
        self.assertIn('1. çeyrek',e['sections']['period'])
        self.assertEqual(len(e['section_pages']['ranges']),7)
        self.assertEqual(e['sections']['archive'],before['123456789abc']['sections']['archive'])
        self.assertEqual(e['sections']['roster'],before['123456789abc']['sections']['roster'])
        self.assertNotIn('OLD market',e['sections']['market']);self.assertIn('OLD market',e['sections']['audit']);self.assertIn('OLD SUMMARY',e['sections']['audit'])
        self.assertIsNone(e['iddaa_first_half_total'])
        self.assertEqual(out['presented_model']['score_inputs']['player_minutes'],'HISTORICAL_ROTATION_MINUTES')
        self.assertEqual(out['snapshot'],snapshot);self.assertEqual(res['html'],'OLD')
        self.assertIn('ARTIK GÜNCEL DEĞİL',page_view(e,'period',0,now=snapshot['fixture_start_utc']-300)[0])
    def test_iddaa_same_rotation_and_own_expiry(self):
        res,cache,r=response()
        s=res['snapshot']
        observation=dict(platform='İddaa',league='NBA',fixture_id='f',
            observed_at_utc=NOW-10,events=[dict(start=s['fixture_start_utc'],
            home=s['home']['official_name'],away=s['away']['official_name'],
            quotes=[dict(period='1H',line=201.5),dict(period='FULL_OT',line=199.5)])])
        cache['123456789abc']['quote_valid_until_utc']=NOW-1
        out=present(res,cache,r,NOW,observation=observation)
        e=cache['123456789abc']
        self.assertIn('Sayısal model yönü: ALT',out['html'])
        self.assertIn('Fark -1,50 sayı',out['html'])
        self.assertIn('uzatma dahil',out['html'])
        self.assertIn('yön hesaplanmadı',out['html'])
        self.assertIn('Güven endeksi: Kalibrasyon kanıtı yok',out['html'])
        self.assertIn('MODEL / İDDAA BAREMİ',e['sections']['market'])
        self.assertNotIn('ARŞİV PİYASA GÖZLEMİ',page_view(e,'summary',0,now=NOW)[0])
        self.assertIn('Arşiv sayısal model yönü:',page_view(e,'summary',0,now=NOW+50)[0])
        for change in ({'fixture_id':'wrong'},{'observed_at_utc':NOW-60}):
            res,cache,r=response()
            out=present(res,cache,r,NOW,observation=dict(observation,**change))
            self.assertNotIn('MODEL / İDDAA BAREMİ',out['html'])

    def test_all_periods_total_handicap_same_model_and_expiry(self):
        res,cache,r=response()
        rows=[]
        for part,_ in LABELS:
            for kind,line,mean in (('TOTAL',201.5,200.),('HOME_HANDICAP',-2.5,0.),
                                   ('HOME',98.5,100.),('AWAY',102.5,100.),('WINNER',0.,0.)):
                rows.append(dict(period=part,market=kind,line=line,point_mean=mean,
                    valid_until_utc=NOW+30,published_at_utc=NOW-5,
                    bookmaker_name='Test & Book',status='VERIFIED_REGULATION_POINT_DIRECTION'))
        rows.append(dict(rows[0],point_mean=999.,bookmaker_name='MISMATCH'))
        rows.append(dict(rows[0],valid_until_utc=NOW,bookmaker_name='EXPIRED'))
        out=present(res,cache,r,NOW,native_rows=rows)
        entry=cache['123456789abc']
        self.assertIn('Toplam 201,50 / ALT',out['html'])
        self.assertIn('Hcp -2,50 / DEP',out['html'])
        self.assertIn('Test &amp; Book',out['html'])
        for section in ('period','market'):
            report=entry['sections'][section]
            self.assertIn('Model 0,00 | Fark -2,50',report)
            self.assertIn('Ev toplamı',report)
            self.assertIn('Dep toplamı',report)
            self.assertIn('Kazanan',report)
            self.assertNotIn('MISMATCH',report)
            self.assertNotIn('EXPIRED',report)
            page=next(i for i,v in enumerate(entry['section_pages'][section]) if 'ROTASYON / PİYASA' in v)
            self.assertIn('ARŞİV ROTASYON / PİYASA',page_view(entry,section,page,now=NOW+30)[0])
        self.assertIn('ARŞİV ROTASYON / PİYASA',page_view(entry,'summary',0,now=NOW+30)[0])

    def test_missing_and_overtime_markets_do_not_invent_direction(self):
        res,cache,r=response()
        row=dict(period='FULL',market='TOTAL',line=199.5,point_mean=200.,
            valid_until_utc=NOW+30,published_at_utc=NOW-5,
            bookmaker_name='Test Book',status='OVERTIME_MODEL_UNAVAILABLE')
        out=present(res,cache,r,NOW,native_rows=[row])
        self.assertIn('uzatma uyumsuz',out['html'])
        self.assertIn('Barem 199,50 (uzatma dahil) | Uzatma modeli kullanılamıyor',cache['123456789abc']['sections']['market'])
        self.assertNotIn('Barem 199,50 | Model 200,00',cache['123456789abc']['sections']['market'])
        self.assertIn('Hcp barem yok',out['html'])
        self.assertIn('1. çeyrek · Model',out['html'])
        self.assertIn('Eşleşen güncel piyasa baremi yok',cache['123456789abc']['sections']['period'])

    def test_wrong_pin_and_cutoff_refused(self):
        s,r=packet()
        with self.assertRaisesRegex(ValueError,'IDENTITY_OR_CLOCK'):panels(s,r,s['fixture_start_utc']-300)
        s['fixture_id']='different'
        with self.assertRaisesRegex(ValueError,'IDENTITY_OR_CLOCK'):panels(s,r,NOW)

class PremiumInstallTests(IsolatedAsyncioTestCase):
    async def test_opt_in_lookup_and_failure_fallback(self):
        res,cache,r=response();base=SimpleNamespace(analyze=AsyncMock(return_value=res))
        state=dict(verified_analysis_service=base,premium_reports=cache)
        install(state,'root','ledger')
        with patch('hybrid_engine.rotation_premium.time.time',return_value=NOW), \
             patch('hybrid_engine.rotation_premium.lookup',return_value=prematch_minutes(r)), \
             patch('hybrid_engine.rotation_premium.replay_paths',return_value=sample_paths()):
            out=await state['verified_analysis_service'].analyze('NBA','date','home','away')
        self.assertIn('200,00',out['html'])
        with patch('hybrid_engine.rotation_premium.time.time',return_value=NOW),patch('hybrid_engine.rotation_premium.lookup',side_effect=ValueError('bad')):
            out=await state['verified_analysis_service'].analyze('NBA','date','home','away')
        self.assertIs(out,res)
        with patch('hybrid_engine.rotation_premium.lookup') as lookup:
            self.assertIs(await state['verified_analysis_service'].analyze('EUROLEAGUE'),res)
            lookup.assert_not_called()

class RefreshDisplayTests(TestCase):
    def test_retired_shadow_not_presented_as_active(self):
        res,cache,r=response()
        out=present(res,cache,r,NOW,refresh=('retired',))
        self.assertIn('200,00',out['html'])
        self.assertNotIn('GÖLGE ADAY',out['html'])
        e=cache['123456789abc']
        self.assertNotIn('rotation_refresh_receipt_sha256',e)
        self.assertEqual(len(e['section_pages']['ranges']),7)
        self.assertIn('ortak sayı düzeltmesi kapalı',out['html'])

    def test_market_repeat_by_observation_and_decision(self):
        a='V3 fiyat\nGözlem SHA: abcdef123456\nKarar SHA: 123456abcdef'
        b='Eski rapor\n'+a
        c=a.replace('123456abcdef','234567abcdef')
        quarter=a.replace('V3 fiyat','1Q Alt/Üst fiyat')
        self.assertEqual(unique_market_pages([a,b,c,quarter]),[a,c,quarter])


class UnifiedMarketTests(TestCase):
    def test_simulation_frequencies_use_signed_handicap_boundary(self):
        import numpy as np
        from hybrid_engine.rotation_premium import raw_frequency
        p=np.array([[[12,10],[0,0],[0,0],[0,0]],
                    [[15,10],[0,0],[0,0],[0,0]],
                    [[13,10],[0,0],[0,0],[0,0]],
                    [[10,10],[0,0],[0,0],[0,0]]])
        s=raw_frequency(p,'1Q','HOME_HANDICAP',3)
        self.assertIn('DEP %50,00',s)
        self.assertIn('Eşit %25,00',s)
        self.assertIn('EV %25,00',s)

    def test_additional_native_iddaa_markets_appear_separately(self):
        res,cache,r=response()
        s=res['snapshot']
        obs=dict(platform='İddaa',league='NBA',fixture_id='f',observed_at_utc=NOW-1,
                 events=[dict(start=s['fixture_start_utc'],home=s['home']['official_name'],
                    away=s['away']['official_name'],quotes=[],
                    raw_markets=[dict(id=88,label='Test handikap {0}',line='-2.5',
                         outcomes=[dict(label='Ev',price=1.9)])])])
        present(res,cache,r,NOW,observation=obs)
        e=cache['123456789abc']
        self.assertIn('Test handikap -2.5',e['sections']['market'])
        self.assertIn('Model ve ödeme kapsamı eşlenmedi',e['sections']['market'])
        self.assertNotIn('OLD market',e['sections']['market'])


def test_opening_market_refresh_validates_card_and_does_not_refresh_other_sections(tmp_path):
    from hybrid_engine.rotation_premium import refresh_market
    snapshot,receipt=packet()
    context=dict(snapshot,original_snapshot_sha256=digest(snapshot))
    maybe_source=dict(providers={'THE_ODDS_API':dict(observations=[{}], discovery_source_pin='discovery',source_pin='price')})
    bridge=SimpleNamespace(collect=lambda *_args,**_kwargs: maybe_source)
    row=dict(period='FULL',market='TOTAL',line=199.5,point_mean=200.,valid_until_utc=NOW+60,
             published_at_utc=NOW-1,bookmaker_name='Fixture Book',status='VERIFIED_REGULATION_POINT_DIRECTION')
    receipt[4]['snapshot_sha256']=digest(snapshot)
    receipt[3]['rotation_valid_until_utc']=NOW+22
    with patch('hybrid_engine.rotation_premium.time.time',return_value=NOW), \
         patch('hybrid_engine.rotation_premium.records',return_value=([receipt],{},1)), \
         patch('hybrid_engine.player_inputs.load_snapshot',return_value=snapshot), \
         patch('hybrid_engine.rotation_direction_evidence.display_rows',return_value=[row]) as admission, \
         patch('hybrid_engine.rotation_direction_evidence.capture') as archive, \
         patch('hybrid_engine.rotation_premium.replay_paths',return_value=None), \
         patch('hybrid_engine.provider_bridge.render',return_value='Kaynak'):
        pages,expiry=refresh_market(tmp_path,'ledger',bridge,context,receipt[2])
        assert expiry==NOW+22 and any('Fixture Book' in page for page in pages)
        assert admission.call_args.kwargs['native_pins']==('discovery','price')
        archive.assert_called_once_with(tmp_path,receipt,snapshot,bridge,native_pins=('discovery','price'))
        assert refresh_market(tmp_path,'ledger',bridge,context,'wrong') is None
    entry=dict(summary='ROTASYON / PİYASA',sections={'market':'ROTASYON / PİYASA'},
               rotation_native_valid_until_utc=NOW-1,rotation_market_refresh_expires_at_utc=NOW+60)
    assert 'ARŞİV' in page_view(entry,'summary',0,now=NOW)[0]
    assert 'ARŞİV' not in page_view(entry,'market',0,now=NOW)[0]


def test_iddaa_uses_existing_overtime_paths_and_joint_outcomes():
    import numpy as np
    from hybrid_engine.rotation_premium import iddaa_model_reference,iddaa_summary
    snapshot,receipt=packet()
    scores=np.array([[105,100],[98,101],[112,110],[96,104]])
    offer=dict(period='FULL',market='TOTAL',line=201.5,include_overtime=True)
    assert iddaa_model_reference(receipt,offer,None)==''
    result=iddaa_model_reference(receipt,offer,None,scores)
    assert 'Uzatma dahil' in result and 'ALT %50,00' in result
    combo=iddaa_model_reference(receipt,dict(offer,market='WINNER_TOTAL'),None,scores)
    assert 'EV+ÜST %50,00' in combo and 'DEP+ALT %50,00' in combo
    assert iddaa_model_reference(receipt,dict(offer,market='HANDICAP'),None,scores)==''
    observation=dict(platform='İddaa',league='NBA',fixture_id='f',observed_at_utc=NOW-1,
        events=[dict(start=snapshot['fixture_start_utc'],home=snapshot['home']['official_name'],
                     away=snapshot['away']['official_name'],quotes=[dict(period='FULL_OT',line=201.5)])])
    text,_=iddaa_summary(snapshot,receipt,observation,NOW,full_scores=scores)
    assert 'Model 206,50' in text and 'ALT %50,00' in text
    assert 'Kalibrasyon kanıtı yok' in text


def test_iddaa_quarter_and_team_totals_use_selected_model():
    from hybrid_engine.rotation_premium import iddaa_model_reference
    _,receipt=packet()
    offer=dict(period='3Q',market='TOTAL',line=201.5,include_overtime=False)
    assert 'Model 200,00 | Barem 201,50 | Fark -1,50 | ALT' in iddaa_model_reference(receipt,offer,None)
    assert 'Model 100,00' in iddaa_model_reference(receipt,dict(offer,market='HOME'),None)
    assert iddaa_model_reference(receipt,dict(offer,include_overtime=True),None)==''


def test_current_assessment_iddaa_reuses_bound_distribution_and_scope():
    import numpy as np
    from hybrid_engine.current_market_lookup import iddaa_distribution_reference
    from hybrid_engine.data import Abstain

    class Distribution:
        def values(self,part,kind,*,include_overtime=False):
            if include_overtime:raise Abstain('NO_VERIFIED_OVERTIME_SIMULATION_PATHS')
            assert part=='1Q'
            return np.array([50,52,54,56])

    offer=dict(period='1Q',market='TOTAL',line=53.5,include_overtime=False)
    result=iddaa_distribution_reference(Distribution(),offer)
    assert 'Model 53,00 | Barem 53,50 | Fark -0,50 | ALT' in result
    assert 'ALT %50,00' in result and 'ÜST %50,00' in result
    assert iddaa_distribution_reference(Distribution(),dict(offer,include_overtime=True))==''
    assert iddaa_distribution_reference(Distribution(),dict(offer,market='HANDICAP'))==''


class SingleSelectionTests(IsolatedAsyncioTestCase):
    async def test_explicit_team_model_selection_does_not_switch_to_a_late_rotation(self):
        res,cache,_=response()
        res['rotation_selection']=None
        res['presented_model']=dict(role='CURRENT_ASSESSMENT',projection_sha256='c'*64)
        state=dict(verified_analysis_service=SimpleNamespace(analyze=AsyncMock(return_value=res)),premium_reports=cache)
        install(state,'root','ledger')
        with patch('time.time',return_value=NOW),patch('hybrid_engine.rotation_premium.lookup') as lookup:
            self.assertIs(await state['verified_analysis_service'].analyze('NBA'),res)
        lookup.assert_not_called()

    async def test_failed_rotation_render_reuses_original_and_existing_source_to_fall_back(self):
        res,cache,receipt=response()
        res.update(rotation_selection=receipt,provider_report_pin='e'*64)
        original=AsyncMock(return_value=res)
        expected=dict(presented_model={'role':'CURRENT_ASSESSMENT'})
        fallback=AsyncMock(return_value=expected)
        state=dict(verified_analysis_service=SimpleNamespace(analyze=original,present=fallback),premium_reports=cache)
        install(state,'root','ledger')
        with patch('time.time',return_value=NOW), \
             patch('hybrid_engine.rotation_premium.replay_paths',return_value=sample_paths()), \
             patch('hybrid_engine.rotation_premium.present',side_effect=ValueError('expired')):
            self.assertIs(await state['verified_analysis_service'].analyze('NBA'),expected)
        original.assert_awaited_once_with('NBA')
        prepared=fallback.await_args.args[0]
        self.assertEqual(fallback.await_args.kwargs,{'reuse_price_source':True})
        self.assertNotIn('rotation_selection',prepared)
        self.assertIs(prepared['snapshot'],res['snapshot'])
        self.assertEqual(prepared['provider_report_pin'],'e'*64)

    async def test_pinned_rotation_bypasses_later_v3_and_rotation_lookup(self):
        from hybrid_engine.current_assessment_ui import install_dual_clock_display
        res,cache,r=response()
        res['rotation_selection']=r
        state=dict(verified_analysis_service=SimpleNamespace(analyze=AsyncMock(return_value=res)),premium_reports=cache)
        reader=SimpleNamespace(latest=AsyncMock(side_effect=AssertionError('V3 must not be selected')))
        install_dual_clock_display(state,reader)
        install(state,'root','ledger')
        with patch('hybrid_engine.rotation_premium.time.time',return_value=NOW), \
             patch('hybrid_engine.rotation_premium.lookup',side_effect=AssertionError('Must not reselect')) as lookup, \
             patch('hybrid_engine.rotation_premium.replay_paths',return_value=sample_paths()):
            out=await state['verified_analysis_service'].analyze('NBA','date','home','away')
        self.assertEqual(out['presented_model']['projection_sha256'],r[2])
        lookup.assert_not_called()
        reader.latest.assert_not_called()

    async def test_early_selection_requests_existing_worker_when_absent(self):
        from unittest.mock import Mock
        res,cache,r=response()
        request=Mock(return_value=True)
        state=dict(verified_analysis_service=SimpleNamespace(analyze=AsyncMock(return_value=res)),
                   premium_reports=cache,rotation_cycle=SimpleNamespace(request_fixture=request))
        install(state,'root','ledger')
        with patch('hybrid_engine.rotation_premium.time.time',return_value=NOW), \
             patch('hybrid_engine.rotation_premium.lookup',return_value=None):
            self.assertIsNone(await state['rotation_selection_reader'](res['snapshot']))
        request.assert_called_once_with(res['snapshot'])


    async def test_unrenderable_rotation_receipt_preserves_v3_selection(self):
        res,cache,receipt=response()
        state=dict(verified_analysis_service=SimpleNamespace(analyze=AsyncMock(return_value=res)),
                   premium_reports=cache)
        install(state,'root','ledger')
        receipt=prematch_minutes(receipt)
        bad=(*receipt[:3],dict(receipt[3],simulation=dict(receipt[3]['simulation'],markets={})),receipt[4])
        with patch('hybrid_engine.rotation_premium.time.time',return_value=NOW), \
             patch('hybrid_engine.rotation_premium.lookup',return_value=bad):
            selected=await state['rotation_selection_reader'](res['snapshot'])
        self.assertIsNone(selected)
        self.assertNotIn('rotation_selection',res)

    async def test_historical_rotation_cannot_displace_current_team_model(self):
        res,cache,receipt=response()
        state=dict(verified_analysis_service=SimpleNamespace(analyze=AsyncMock(return_value=res)),
                   premium_reports=cache)
        install(state,'root','ledger')
        with patch('time.time',return_value=NOW),patch('hybrid_engine.rotation_premium.lookup',return_value=receipt):
            self.assertIsNone(await state['rotation_selection_reader'](res['snapshot']))
            self.assertIs(await state['verified_analysis_service'].analyze('NBA'),res)

    async def test_only_one_rotation_replay_feeds_all_market_views(self):
        res,cache,receipt=response()
        receipt=prematch_minutes(receipt)
        res['rotation_selection']=receipt
        state=dict(verified_analysis_service=SimpleNamespace(analyze=AsyncMock(return_value=res)),premium_reports=cache)
        paths=sample_paths()
        install(state,'root','ledger',bridge=object())
        with patch('time.time',return_value=NOW), \
             patch('hybrid_engine.rotation_premium.replay_paths',return_value=paths) as replay, \
             patch('hybrid_engine.rotation_direction_evidence.display_rows',return_value=[]) as native, \
             patch('hybrid_engine.rotation_premium.secondary_reference_pages',return_value=[]) as secondary, \
             patch('hybrid_engine.rotation_direction_evidence.capture'), \
             patch('hybrid_engine.rotation_iddaa_direction.capture_one'), \
             patch('hybrid_engine.rotation_premium.iddaa_summary',return_value=None) as iddaa:
            out=await state['verified_analysis_service'].analyze('NBA')
        replay.assert_called_once_with('root',receipt)
        self.assertIs(native.call_args.kwargs['distribution'].paths,paths)
        self.assertIs(secondary.call_args.args[3],paths)
        self.assertIs(iddaa.call_args.args[4],paths)
        self.assertEqual(out['presented_model']['projection_sha256'],receipt[2])

    async def test_provider_source_only_preserves_native_pins_without_second_distribution(self):
        from hybrid_engine.provider_bridge import nba_provider_review
        from unittest.mock import Mock
        report=dict(source_pin='a'*64,providers={'THE_ODDS_API':dict(observations=[{}],
                    discovery_source_pin='b'*64,source_pin='c'*64,status='SOURCE_OK')})
        bridge=SimpleNamespace(collect=Mock(return_value=report))
        with patch('hybrid_engine.provider_bridge.render',return_value='SOURCE'), \
             patch('hybrid_engine.provider_bridge.nba_provider_panel',side_effect=AssertionError('No second model')) as panel:
            out=await nba_provider_review({},None,bridge,source_only=True)
        self.assertEqual(out['native_price_pins'],('b'*64,'c'*64))
        self.assertEqual(out['provider_report_pin'],'a'*64)
        self.assertEqual(out['cards'],[])
        self.assertEqual(out['market_review_status'],'SOURCE_ONLY_SELECTED_ROTATION')
        bridge.collect.assert_called_once_with({},primary_priority=True)
        panel.assert_not_called()

    def test_fallback_uses_an_exact_saved_source_without_another_provider_request(self):
        from unittest.mock import Mock
        from hybrid_engine.current_market_lookup import review_saved_nba_source

        snapshot=dict(fixture_id='game',prediction_generated_at_utc=NOW-60)
        report=dict(format='ISOLATED_PROVIDER_REVIEW_V1',fixture_id='game',prediction_utc=NOW-60)
        saved=digest(report)
        bridge=SimpleNamespace(read_receipt=Mock(return_value=report))
        reference=object(); cancel=object()
        with patch('hybrid_engine.provider_bridge.nba_provider_panel') as evaluate:
            review_saved_nba_source(bridge,saved,snapshot,reference,cancel)
            evaluate.assert_called_once_with(snapshot,None,bridge,structured=True,source_report=report,
                cancel=cancel,assessment_reference=reference)
            with self.assertRaisesRegex(ValueError,'SAVED_SOURCE_BINDING'):
                review_saved_nba_source(bridge,saved,{**snapshot,'fixture_id':'other'},reference,cancel)

    def test_same_receipt_outcome_summary_and_overtime(self):
        import numpy as np
        from hybrid_engine.rotation_premium import score_outcome_summary
        _,r=packet()
        sim=r[3]['simulation'];sim['scenarios']=4
        sim['regulation_outcomes']=dict(home=.5,tie=.25,away=.25)
        scores=np.array([[106,100],[100,101],[103,100],[99,101]])
        result=score_outcome_summary(r,scores)
        self.assertIn('Normal süre ham: Ev %50,00 | X %25,00 | Dep %25,00',result)
        self.assertIn('Uzatma dahil: 102,00 – 100,50 | Toplam 202,50',result)
        self.assertIn('Ham sonuç: Ev %50,00 | X %0,00 | Dep %50,00',result)


def test_iddaa_conditional_handicap_uses_same_paths_across_models():
    import numpy as np
    from hybrid_engine.current_market_lookup import iddaa_distribution_reference
    from hybrid_engine.rotation_premium import iddaa_model_reference
    _,receipt=packet()
    paths=np.array([[[30,25],[30,30],[25,25],[25,25]],
                    [[25,30],[25,30],[25,25],[25,25]]])
    full=paths.sum(axis=1)
    class Distribution:
        def values(self,part,kind,*,include_overtime=False):
            assert kind=='HOME_HANDICAP'
            scores=full if include_overtime else paths[:,:2,:].sum(axis=1)
            return scores[:,0]-scores[:,1]
    half=dict(native_type=2,native_subtype=115,period='1H',market='HANDICAP',
              line=3.5,prices={'home':1.9,'away':1.9},include_overtime=False)
    first=iddaa_model_reference(receipt,half,paths)
    assert first==iddaa_distribution_reference(Distribution(),half)
    assert 'Düzeltilmiş fark 1,00 | Koşullu yön: EV' in first
    assert 'EV %50,00 · DEP %50,00' in first
    assert 'barem tarafı teyitsiz' in first
    game=dict(half,native_subtype=113,period='FULL',line=-3.5,include_overtime=True)
    assert iddaa_model_reference(receipt,game,paths)==''
    result=iddaa_model_reference(receipt,game,paths,full)
    assert result==iddaa_distribution_reference(Distribution(),game)
    assert 'Düzeltilmiş fark -6,00 | Koşullu yön: DEP' in result
    for bad in (dict(half,line=3),dict(half,native_subtype=999),dict(half,prices={'home':1.9})):
        assert iddaa_model_reference(receipt,bad,paths)==''
