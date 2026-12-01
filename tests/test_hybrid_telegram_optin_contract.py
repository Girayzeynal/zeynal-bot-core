"""Static contracts for optional research; runtime tests are separate."""
from pathlib import Path
from unittest import TestCase
ROOT=Path(__file__).resolve().parents[1]

class HybridTelegramOptInContracts(TestCase):
    def test_opt_in_and_production_first(self):
        source=(ROOT/'main.py').read_text()
        self.assertIn("os.getenv('ZEYNAL_HYBRID_NBA_RESEARCH','0')=='1'",source)
        self.assertIn("app.bot_data['verified_analysis_service']=production_service()",source)
        self.assertLess(source.index('await release_service.analyze('),source.index('await reply_analysis(update,context,report,release_service)'))
        self.assertLess(source.index('await reply_analysis(update,context,report,release_service)'),source.index('await run_shadow('))
        self.assertIn('RESEARCH_STARTUP_UNAVAILABLE',source)
        self.assertIn("os.environ['ZEYNAL_HYBRID_PREPARED_SHA256']",source)
        self.assertIn("os.path.realpath(research_dir).startswith('/data/')",source)
    def test_research_not_promoted(self):
        engine=(ROOT/'hybrid_engine/live_nba.py').read_text()
        self.assertIn('production=False',engine)
        self.assertIn("calibration_status='NOT_CALIBRATED'",engine)
