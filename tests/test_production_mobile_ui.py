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
