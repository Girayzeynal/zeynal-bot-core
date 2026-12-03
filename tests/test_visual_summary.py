"""Presentation-only checks; no provider or Telegram network."""
import asyncio
import io
import unittest
from unittest.mock import patch

from hybrid_engine.production_mobile_ui import visual_summary_png
from telegram_delivery import prepare_visual_summary, visual_summary_body

SUMMARY = """🏀 <b>Miami Heat – Washington Wizards</b>
NBA · 04.12.2026 03:30:00 TSİ · Normal süre (48 dk)
Ev <b>117,6</b> · Dep <b>108,7</b>
Beklenen toplam <b>226,3</b> (%50: 215–238)
Ev farkı ≈ +8,90 (teorik Ev Hcp -8,90)
48 dk: DEP %27,8 · EV %70,1 · Normal süre eşitliği: %2,1
Güven = %40 (veri/kanıt endeksi) · Risk = Yüksek
🧬 Model katmanları
V3 takım modeli 226,3 · Oyuncu etkisi yok.
S0/S1: canlı P0 adayı yayımlanmadı.
S2: BEKLEMEDE · 02:00–03:15 TSİ
📈 Öne çıkan V3 sayısal farkları
• MS Toplam: 226,30 vs 232,50 (DraftKings) → ALT 232,5 %64,5
V1 ilk: 02.12.2026 22:55:37 TSİ
Ham model · ayrıntı: Model / Kaynak."""

class VisualSummaryTests(unittest.TestCase):
    def test_png_and_exact_display_values(self):
        from PIL import Image, ImageDraw
        from pathlib import Path
        if not Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf').exists():
            self.skipTest('DejaVu staging font missing')
        seen=[]
        original=ImageDraw.ImageDraw.text
        def capture(draw,xy,text,*a,**kw):
            seen.append(text)
            return original(draw,xy,text,*a,**kw)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            png=visual_summary_png(SUMMARY)
        im=Image.open(io.BytesIO(png))
        self.assertEqual(im.format,'PNG')
        self.assertEqual(im.width,1000)
        self.assertLessEqual(im.height,3000)
        display=' '.join(seen)
        for field in ('117,6','108,7','226,3','Risk = Yüksek','ALT 232,5 %64,5','S0/S1: canlı P0 adayı yayımlanmadı.'):
            self.assertIn(field,display)
        self.assertNotIn('ÜST 232,5',display)

    def test_opt_in_and_safe_render_fallback(self):
        with patch.dict('os.environ',{'ZEYNAL_VISUAL_SUMMARY':'0'}):
            self.assertIsNone(asyncio.run(prepare_visual_summary(SUMMARY)))
        with patch.dict('os.environ',{'ZEYNAL_VISUAL_SUMMARY':'1'}), patch(
                'hybrid_engine.production_mobile_ui.visual_summary_png',side_effect=OSError('FONT')):
            self.assertIsNone(asyncio.run(prepare_visual_summary(SUMMARY)))

    def test_archive_warning_and_grade(self):
        e={'summary':SUMMARY,'sections':{},'tipoff_utc':10000,'decision_card':True,
           'restored_archive_session':True,'quote_valid_until_utc':100}
        out=visual_summary_body(e,200)
        self.assertIn('ARŞİV',out)
        self.assertIn('Güven = güncel ölçüm yok',out)
        self.assertNotIn('Güven = %40',out)
        self.assertIn('ALT 232,5 %64,5',out)
        self.assertEqual(e['summary'],SUMMARY)
