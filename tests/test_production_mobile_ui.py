"""V5 mobile display contract. Presentation never edits archive or probabilities."""
from copy import deepcopy
from unittest import TestCase,IsolatedAsyncioTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine.production_markets import PERIODS,KINDS,compare_quotes
from hybrid_engine.production_mobile_ui import (compact_report,market_summary,market_details,
    outcome,remember,details,NAMES,UI_VERSION)
import tests.test_p2_production_markets as market_fixtures
from tests.test_release_integration import nba_fetcher,NOW
from live_analysis_ledger import LiveAnalysisLedger
from verified_analysis import VerifiedAnalyzeService


class MobileDisplayTests(TestCase):
    def setUp(self):
        case=market_fixtures.MarketContractTests()
        case.setUp()
        self.rows=compare_quotes([case.quote(p,k,0 if k=='WINNER' else -2.5 if k=='HOME_HANDICAP' else 25.5)
            for p in PERIODS for k in KINDS],case.target,case.f, market_fixtures.NOW)

    def test_every_category_and_alternate_line_is_visible(self):
        rows=deepcopy(self.rows)
        first=next(r for r in rows if r['market']=='TOTAL')
        alternate=dict(first,line=42.5,quote_sha256='alternate')
        duplicate=dict(first,bookmaker='Second book',quote_sha256='duplicate')
        rows.extend([alternate,duplicate])
        before=digest(rows)
        lines='\n'.join(market_summary(rows))
        self.assertNotIn('Barem yok:',lines)
        for kind in KINDS:self.assertEqual(lines.count(NAMES[kind]+': '),7+(kind=='TOTAL'))
        self.assertIn('42,50',lines)
        self.assertIn(' +1',lines)
        self.assertEqual(digest(rows),before)
        self.assertEqual('\n'.join(market_details(dict(prediction=dict(market=rows)))).count('Gözlem:'),37)

    def test_missing_scope_and_no_majority_are_explicit(self):
        row=next(r for r in self.rows if r['market']=='TOTAL')
        weak=dict(row,probabilities=dict(under=.495,push=.02,over=.485))
        self.assertIn('net yön yok',outcome(weak))
        self.assertIn('%49,5',outcome(weak))
        r=dict(row,probabilities=None,model=None,declared_scope='INCLUDING_OVERTIME')
        s='\n'.join(market_summary([r]))
        self.assertIn('UZ kapsamı eşleşmedi',s)
        self.assertIn('Barem yok:',s)
        self.assertIn('Hesaplanamadı',s)

    def test_empty_market_summary_is_one_clear_card(self):
        blocks=market_summary([])
        self.assertEqual(len(blocks),1)
        self.assertIn('karşılaştırılabilir piyasa baremi yok',blocks[0])
        self.assertNotIn('Barem yok:',blocks[0])
        self.assertIn('hesaplanmadı',blocks[0])

    def test_large_summary_is_bounded_and_keeps_alternatives(self):
        row=next(r for r in self.rows if r['market']=='TOTAL')
        rows=[dict(row,line=1000+i,quote_sha256=str(i)) for i in range(120)]
        blocks=market_summary(rows)
        self.assertTrue(all(len(b.encode('utf-16-le'))//2<=3200 for b in blocks))
        self.assertEqual('\n'.join(blocks).count('Toplam: '),120)


class MobileServiceTests(IsolatedAsyncioTestCase):
    async def test_real_snapshot_render_keeps_model_and_archive_identical(self):
        with TemporaryDirectory() as tmp,patch('time.time',return_value=NOW):
            service=VerifiedAnalyzeService(LiveAnalysisLedger(Path(tmp)/'test.sqlite'),nba_fetcher())
            report=await service.analyze('NBA','2026-11-11','SH','Synthetic Bears')
            self.assertEqual(report['status'],'ANALYSIS_OK')
            before=digest(report['snapshot'])
            compact=compact_report(report)
            self.assertEqual(compact['presentation_version'],UI_VERSION)
            self.assertEqual(digest(compact['snapshot']),before)
            self.assertEqual(digest(report['snapshot']),before)
            text='\n'.join(compact['html_parts'])
            for label in ('Beklenen toplam','Periyot tahminleri','İlk yarı','İkinci yarı','Güven endeksi','ÖZET'):
                self.assertIn(label,text)
            for noise in ('seed','Kaynak SHA','Kayıt SHA','HIERARCHICAL_RIDGE'):
                self.assertNotIn(noise,text)
            self.assertTrue(all(len(p.encode('utf-16-le'))//2<=3200 for p in compact['html_parts']))
            context=SimpleNamespace(chat_data={})
            remember(context,compact)
            message=SimpleNamespace(text='/analizdetay',reply_text=AsyncMock())
            await details(SimpleNamespace(effective_message=message),context)
            self.assertIn('Kayıt SHA','\n'.join(x.args[0] for x in message.reply_text.await_args_list))
            self.assertEqual(digest(compact['snapshot']),before)


class P0CompactDecisionTests(TestCase):
    def test_clock_binding_single_line_and_no_mutation(self):
        from hybrid_engine.production_mobile_ui import decision_audit_clock_lines
        raw='ESPN/arşiv UTC: 2026-12-03T03:30:00+00:00 | Sağlayıcı UTC: 2026-12-03T03:40:00+00:00 | Fark: 600 sn | Maç öncesi son sınır UTC: 2026-12-03T03:30:00+00:00'
        values=[raw,raw+'\n'+raw]
        before=deepcopy(values)
        lines=decision_audit_clock_lines(values)
        self.assertEqual(len(lines),1)
        self.assertIn('+600 sn',lines[0])
        self.assertIn('06:30:00 / sağlayıcı 03.12 06:40:00',lines[0])
        self.assertIn('kayıtlı son sınır 03.12 06:30:00 TSİ',lines[0])
        self.assertEqual(values,before)
        self.assertIn('tutarsız',decision_audit_clock_lines([raw.replace('600 sn','500 sn')])[0])

    def test_pending_card_keeps_full_source_trace_in_archive(self):
        from hybrid_engine.production_mobile_ui import nba_p0_mobile_report,decision_keyboard
        original=dict(league='NBA',fixture_id='fixture-1',season='2026/2027',
            fixture_start_utc=1796268600,prediction_generated_at_utc=1796140000,
            model_digest='a'*64,home=dict(official_name='Home',provider_id='1'),
            away=dict(official_name='Away',provider_id='2'),
            prediction=dict(home=108.5,away=115.6,total=224.1,margin=-7.1))
        raw='ESPN/arşiv UTC: 2026-12-03T03:30:00+00:00 | Sağlayıcı UTC: 2026-12-03T03:40:00+00:00 | Fark: 600 sn | Maç öncesi son sınır UTC: 2026-12-03T03:30:00+00:00'
        old_summary='Güncel model hesap engeli: CURRENT_RESEARCH_BACKGROUND_PENDING\nESKİ UZUN ÖZET'
        audit=['The Odds API: Gerçek fiyatlar alındı\n'+raw+'\nGözlem SHA: full-proof',
            'The Odds API: Gerçek fiyatlar alındı\n'+raw]
        market=['Oranlar: EV 2.42, DEP 1.6\n'+raw+'\nGözlem SHA: market-proof']
        sections=dict(period='PERIYOT',ranges='ARALIK',audit='\n\n'.join(audit),market=market[0],roster='KADRO',archive='ÖNCEKİ V1 ARŞİVİ')
        prior=dict(chat_id=7,tipoff_utc=original['fixture_start_utc'],summary=old_summary,
            sections=sections,section_pages=dict(period=['PERIYOT'],ranges=['ARALIK'],audit=audit,market=market,roster=['KADRO'],archive=['ÖNCEKİ V1 ARŞİVİ']),
            market_page_valid_until_utc=[1796268000])
        cache={'abcdefabcdef':prior};state={'premium_reports':cache}
        response=dict(status='ANALYSIS_OK',snapshot=original,html=old_summary,reply_markup=decision_keyboard('abcdefabcdef'))
        before=digest(original);prior_before=deepcopy(prior)
        out=nba_p0_mobile_report(response,state,7,blocked='P0_AUTO_SOURCE_FALLBACK · HTTP 403')
        entry=cache[out['p0_mobile_token']]
        summary=out['html']
        self.assertIn('CURRENT_RESEARCH_BACKGROUND_PENDING',summary)
        self.assertIn('V1 İLK TAHMİN — yalnız arşiv',summary)
        self.assertIn('224,10',summary)
        self.assertNotIn('ESKİ UZUN ÖZET',summary)
        self.assertEqual(summary.count('P0_AUTO_SOURCE_FALLBACK'),1)
        self.assertEqual(len(entry['section_pages']['audit']),1)
        overview=entry['section_pages']['audit'][0]
        self.assertEqual(overview.count('+600 sn'),1)
        self.assertEqual(overview.count('The Odds API:'),1)
        self.assertNotIn('full-proof',overview)
        self.assertIn(audit[0],entry['section_pages']['archive'])
        self.assertEqual(entry['section_pages']['archive'].count(market[0]),1)
        self.assertIn('ÖNCEKİ V1 ARŞİVİ',entry['section_pages']['archive'])
        self.assertEqual(entry['market_page_valid_until_utc'],prior['market_page_valid_until_utc'])
        self.assertEqual(entry['section_pages']['market'],market)
        self.assertEqual(digest(original),before)
        self.assertEqual(prior,prior_before)


class EvidencePeriodTests(TestCase):
    def test_grade_unknown_high_risk_not_probability(self):
        from hybrid_engine.production_mobile_ui import evidence_grade,evidence_line
        g=evidence_grade(now=100,tipoff=10000)
        self.assertEqual((g['percent'],g['risk']),(0,'Yüksek'))
        b=dict(p05=90,p25=96,p75=104,p95=110)
        g=evidence_grade(now=100,tipoff=10000,score_current=True,source_fresh=True,roster_verified=True,band=b,total=100)
        self.assertEqual((g['percent'],g['risk']),(80,'Orta'))
        self.assertIn('veri/kanıt endeksi',evidence_line(g))
        self.assertFalse(g['checks']['calibration'])

    def test_p0_bound_period_and_expiry(self):
        from hybrid_engine.production_mobile_ui import decision_p0_periods
        row=dict(period='1Q',market='TOTAL',model=50,line=49.5,bookmaker='Test & Co',
                 probabilities=dict(under=.4,over=.6,push=0),published_at_utc=100,valid_until_utc=200)
        e=dict(decision_p0_primary='S1',decision_p0_period_scores={p:[25,25] for p in ('1Q','2Q','3Q','4Q','1H','2H')},
               p0_candidate_valid_until_utc=250,tipoff_utc=1000,p0_market_rows=[row])
        before=digest(e);s=decision_p0_periods(e,150)
        self.assertIn('%60,0',s);self.assertIn('49,50',s);self.assertIn('Test &amp; Co',s)
        self.assertEqual(s.count('geçerli bağlı barem yok'),5)
        self.assertNotIn('%60,0',decision_p0_periods(e,201))
        self.assertEqual(digest(e),before)

    def test_expired_summary_badge(self):
        from hybrid_engine.production_mobile_ui import decision_expiry_note
        e=dict(tipoff_utc=1000,p0_candidate_valid_until_utc=200)
        s='Güven = %80 (veri/kanıt endeksi) · Risk = Orta'
        self.assertEqual(decision_expiry_note(e,'summary',s,100),s)
        self.assertNotIn('%80',decision_expiry_note(e,'summary',s,201))

    def test_europe_delivery_missing_bound_quote(self):
        from hybrid_engine.production_mobile_ui import europe_display_only
        from hybrid_engine.telegram_premium_ui import keyboard
        token='123456789abc'
        summary='Toplam <b>170.2</b> · Ev farkı +2.0\nNOT_CALIBRATED · Güven endeksi: yok'
        sections=dict(audit='Kaynak',period='<b>1Q</b>: 20.00 – 21.00 | Toplam 41.00',market='original')
        e=dict(summary=summary,sections=sections,section_pages={k:[v] for k,v in sections.items()},
            tipoff_utc=1000,europe_context=dict(intervals={'markets':{'TOTAL':dict(p05=145,p25=160,p75=180,p95=195)}}))
        state={'premium_reports':{token:e}}
        report=dict(html=summary,html_parts=[summary],reply_markup=keyboard(token))
        before=digest(e);r=europe_display_only(report,state,100)
        self.assertIn('Güven = %20',r['html'])
        self.assertIn('bağlı barem/olasılık yok',state['premium_reports'][token]['sections']['period'])
        self.assertEqual(digest(e),before)
        self.assertEqual(state['premium_reports'][token]['sections']['market'],'original')


    def test_compact_p0_market_preserves_both_masses_and_no_repricing(self):
        from hybrid_engine.production_mobile_ui import p0_market_lines
        row=dict(period='FULL',market='TOTAL',model=170.2,line=167.5,delta=2.7,bookmaker='Test',
                 probabilities=dict(under=.438,over=.562,push=0),valid_until_utc=200,published_at_utc=100)
        e=dict(p0_market_rows=[row],p0_candidate_valid_until_utc=200,p0_market_scenario='S1')
        before=digest(e);s='\n'.join(p0_market_lines(e,150,period='FULL'))
        self.assertIn('170,20 vs 167,50 (Test) → ALT %43,8 / ÜST %56,2',s)
        self.assertEqual(digest(e),before)

    def test_v3_band_only_same_clock(self):
        from hybrid_engine.production_mobile_ui import v3_evidence_band
        clock='03.12.2026 15:00 TSİ'
        e=dict(section_pages=dict(period=['Kayıtlı V3 · '+clock],ranges=[
            'Maç toplamı · Medyan 170\nOrta %50 160–180\n%80 150–190 · %90 145–195\nKayıtlı V3 · '+clock]))
        b,total=v3_evidence_band(e,'Beklenen toplam <b>170,2</b>\nV3 kayıt: '+clock)
        self.assertEqual(total,170.2);self.assertEqual(b['p95'],195)
        self.assertEqual(v3_evidence_band(e,'Beklenen toplam 170,2\nV3 kayıt: other'),(None,None))
