"""Presentation-only checks; no provider or Telegram network."""
import asyncio
import io
import unittest
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

from hybrid_engine.production_mobile_ui import visual_summary_png, visual_summary_panel, VISUAL_HEIGHT, VISUAL_WIDTH, VISUAL_DETAIL_HEIGHT
from telegram_delivery import prepare_visual_summary, visual_summary_body, install_decision_callbacks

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
            png,count=visual_summary_panel(SUMMARY)
            images=[png]+[visual_summary_panel(SUMMARY,i)[0] for i in range(1,count)]
        for png in images:
            im=Image.open(io.BytesIO(png))
            self.assertEqual(im.format,'PNG')
            self.assertEqual(im.width,VISUAL_WIDTH)
            self.assertLessEqual(im.height,VISUAL_HEIGHT)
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


    def test_long_detail_no_lost_rows(self):
        from PIL import ImageDraw
        from pathlib import Path
        if not Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf').exists():
            self.skipTest('DejaVu staging font missing')
        body='\n'.join('Kayıt '+str(i)+' · ALT 232,5 %64,5' for i in range(90))
        seen=[]
        original=ImageDraw.ImageDraw.text
        def capture(draw,xy,text,*a,**kw):
            seen.append(text)
            return original(draw,xy,text,*a,**kw)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            _,count=visual_summary_panel(body)
            for page in range(1,count):
                visual_summary_panel(body,page)
        self.assertGreater(count,1)
        for i in range(90):
            self.assertIn('Kayıt '+str(i)+' · ALT 232,5 %64,5',seen)
        with self.assertRaises(ValueError):
            visual_summary_panel(body,count)


class VisualNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_photo_details_edit_same_message(self):
        from telegram.ext import ApplicationHandlerStop
        token='123456abcdef'
        entry=dict(decision_card=True,chat_id=17,tipoff_utc=2000000000,
                   sections={'ranges':'test'},section_pages={'ranges':['test']})
        handlers=[]
        app=SimpleNamespace(bot_data={'premium_reports':{token:entry}},
                            add_handler=lambda handler,**kw:handlers.append(handler))
        install_decision_callbacks(app)
        message=SimpleNamespace(photo=[object()],reply_markup=None,
                                reply_photo=AsyncMock(),reply_text=AsyncMock())
        query=SimpleNamespace(data='zdec:'+token+':ranges:0:1',message=message,
                              answer=AsyncMock(),edit_message_media=AsyncMock(),
                              edit_message_text=AsyncMock(),edit_message_caption=AsyncMock())
        update=SimpleNamespace(callback_query=query,effective_chat=SimpleNamespace(id=17))
        with patch('hybrid_engine.telegram_premium_ui.page_view',return_value=('test',1)), patch(
                'telegram_delivery.prepare_visual_panel',new_callable=AsyncMock,
                return_value=(b'test',3)) as render:
            with self.assertRaises(ApplicationHandlerStop):
                await handlers[0].callback(update,None)
        render.assert_awaited_once_with('test',1,match_name=None)
        query.edit_message_media.assert_awaited_once()
        query.edit_message_text.assert_not_awaited()
        message.reply_text.assert_not_awaited()
        message.reply_photo.assert_not_awaited()
        markup=query.edit_message_media.await_args.kwargs['reply_markup']
        self.assertTrue(any(b.callback_data=='zdec:'+token+':ranges:0:2'
                            for row in markup.inline_keyboard for b in row))

    async def test_photo_render_failure_keeps_existing_card(self):
        from telegram.ext import ApplicationHandlerStop
        token='123456abcdef'
        entry=dict(decision_card=True,chat_id=17,tipoff_utc=2000000000,sections={'ranges':'test'})
        handlers=[]
        app=SimpleNamespace(bot_data={'premium_reports':{token:entry}},
                            add_handler=lambda handler,**kw:handlers.append(handler))
        install_decision_callbacks(app)
        message=SimpleNamespace(photo=[object()],reply_markup=None,
                                reply_photo=AsyncMock(),reply_text=AsyncMock())
        query=SimpleNamespace(data='zdec:'+token+':ranges',message=message,
                              answer=AsyncMock(),edit_message_media=AsyncMock(),
                              edit_message_text=AsyncMock(),edit_message_caption=AsyncMock())
        update=SimpleNamespace(callback_query=query,effective_chat=SimpleNamespace(id=17))
        with patch('hybrid_engine.telegram_premium_ui.page_view',return_value=('test',1)), patch(
                'telegram_delivery.prepare_visual_panel',new_callable=AsyncMock,return_value=None):
            with self.assertRaises(ApplicationHandlerStop):
                await handlers[0].callback(update,None)
        query.edit_message_caption.assert_awaited_once()
        query.edit_message_media.assert_not_awaited()
        message.reply_text.assert_not_awaited()
        message.reply_photo.assert_not_awaited()


class VisualV3Tests(unittest.TestCase):
    def capture(self, body, **kwargs):
        from PIL import Image, ImageDraw
        from pathlib import Path
        if not Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf').exists():
            self.skipTest('DejaVu staging font missing')
        rendered=[]
        original=ImageDraw.ImageDraw.text
        def capture(draw,xy,text,*a,**kw):
            rendered.append((xy,text))
            return original(draw,xy,text,*a,**kw)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            png,count=visual_summary_panel(body,**kwargs)
            for i in range(1,count):
                visual_summary_panel(body,i,**kwargs)
        return rendered,count,Image.open(io.BytesIO(png))

    def test_v3_summary_keeps_values_and_translates_status(self):
        body=SUMMARY.replace('S2: BEKLEMEDE · 02:00–03:15 TSİ',
            'S2: BEKLEMEDE · 02:00–03:15 TSİ\nNeden: P0_AUTO_HISTORY_READY_WAITING_WINDOW')
        rows,count,img=self.capture(body,match_name='Miami Heat – Washington Wizards')
        flat=' '.join(v for _,v in rows)
        for value in ('117,6','108,7','226,3','ALT 232,5 %64,5',
                      'Geçmiş veriler hazır; kadro kontrol penceresi bekleniyor'):
            self.assertIn(value,flat)
        self.assertNotIn('P0_AUTO_HISTORY_READY_WAITING_WINDOW',flat)
        self.assertLessEqual(img.height,VISUAL_HEIGHT)
        self.assertEqual(count,1)

    def test_v3_range_and_period_tables(self):
        ranges='Sayı aralıkları — V3\nMedyan · %50 / %80 / %90\n• Maç toplamı 226 · 215–238 · 205–248 · 199–255\n• 3. çeyrek 60 · 54–65 · 49–70 · 46–73,05'
        rows,_,_=self.capture(ranges)
        values=[v for _,v in rows]
        for field in ('Medyan','%50','%80','%90','226','215–238','46–73,05'):
            self.assertIn(field,values)
        period='Periyotlar — V3\nEv – Dep · Toplam / barem\n• 2. çeyrek 27,3 – 24,0 · 51,3 | 58,50 (DraftKings) → ALT 58,5 %81,2'
        rows,_,_=self.capture(period)
        values=[v for _,v in rows]
        for field in ('2Ç','Ev','Dep.','Toplam','27,3','24,0','51,3'):
            self.assertIn(field,values)
        self.assertIn('58,50 (DraftKings) → ALT 58,5 %81,2',' '.join(values))

    def test_iddaa_scope_and_odds_are_retained(self):
        rows,_,_=self.capture('• Toplam Sayı Alt/Üst (Uzt. Dahil) 231.5 · Alt 1.61 / Üst 1.65 · Uzatma dahil · İddaa oyun kuralı · #91030747')
        text=' '.join(v for _,v in rows)
        for value in ('231.5','Alt 1.61 / Üst 1.65','Uzatma dahil','#91030747'):
            self.assertIn(value,text)


    def test_wide_range_header_has_clear_gaps(self):
        from PIL import ImageDraw
        from pathlib import Path
        if not Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf').exists():
            self.skipTest('DejaVu staging font missing')
        seen={}
        original=ImageDraw.ImageDraw.text
        def capture(draw,xy,text,*a,**kw):
            if text in ('Bölüm','Medyan','%50','%80','%90'):
                seen[text]=(xy[0],draw.textbbox(xy,text,font=kw['font'])[2])
            return original(draw,xy,text,*a,**kw)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            png,count=visual_summary_panel('Sayı aralıkları — V3\n• Maç toplamı 226 · 215–238 · 205–248 · 199–255')
        self.assertEqual(count,1)
        self.assertEqual(VISUAL_WIDTH,1600)
        self.assertEqual(VISUAL_HEIGHT,2400)
        self.assertEqual(VISUAL_DETAIL_HEIGHT,1800)
        labels=('Bölüm','Medyan','%50','%80','%90')
        for a,b in zip(labels,labels[1:]):
            self.assertGreaterEqual(seen[b][0]-seen[a][1],20)

    def test_realistic_three_row_summary_fits_wide_card(self):
        body=SUMMARY.replace('S2: BEKLEMEDE · 02:00–03:15 TSİ',
            'S2: BEKLEMEDE · 02:00–03:15 TSİ\nNeden: P0_AUTO_HISTORY_READY_WAITING_WINDOW\nV3 kayıt: 03.12.2026 17:37:34 TSİ')
        body=body.replace('• MS Toplam:', '• 2Ç Toplam: 51,30 vs 58,50 (DraftKings) → ALT 58,5 %81,2\n• İY Toplam: 112,20 vs 119,00 (BetOnline.ag) → ALT 119 %70,0 · İade/Eşit %2,9\n• MS Toplam:')
        rows,count,img=self.capture(body,match_name='Miami Heat – Washington Wizards')
        self.assertEqual(count,1)
        self.assertEqual(img.width,VISUAL_WIDTH)
        self.assertLessEqual(img.height,VISUAL_HEIGHT)
        self.assertLessEqual(img.height/img.width,1.5)
        text=' '.join(v for _,v in rows)
        for field in ('ALT 58,5 %81,2','ALT 119 %70,0','ALT 232,5 %64,5'):
            self.assertIn(field,text)


    def test_explicit_model_market_gap_columns_and_handicap_sign(self):
        body=('Piyasa — Ana Baremler (1/3)\nV3 · Arşiv fiyatı · güncel değil\n'
              '• MS Toplam: 226,30 vs 232,50 (DraftKings) → ALT 232,5 %64,5\n'
              '• MS Ev Hcp: 8,90 vs -10,50 (BetOnline.ag) → DEP KARŞILAR %54,2\n'
              '• MS Ev TT: 117,60 vs 121,00 (BetOnline.ag) → ALT 121 %59,5\n'
              'Oran: ÜST 1,91, ALT 1,91\n'
              '• MS Sonuç: 8,90 (BetOnline.ag) → EV %70,1 · Eşit %2,1')
        rows,_,_=self.capture(body)
        values=[v for _,v in rows]
        for field in ('Model','Piyasa','Fark','226,30','232,50','−6,20','-8,90','-10,50','+1,60','−3,40'):
            self.assertIn(field,values)
        flat=' '.join(values)
        for field in ('Arşiv fiyatı · güncel değil','DEP KARŞILAR %54,2','Model ev farkı 8,90','Oran: ÜST 1,91, ALT 1,91','EV %70,1'):
            self.assertIn(field,flat)

    def test_period_barem_gap_and_missing_without_invention(self):
        body=('Periyotlar — V3\n'
              '• 2. çeyrek 27,3 – 24,0 · 51,3 | 58,50 (DraftKings) → ALT 58,5 %81,2\n'
              '• 3. çeyrek 30,3 – 29,4 · 59,7 | geçerli bağlı barem yok')
        rows,_,_=self.capture(body)
        values=[v for _,v in rows]
        for field in ('Toplam','Piyasa','Fark','51,3','58,50','−7,20','59,7','—','geçerli bağlı barem yok'):
            self.assertIn(field,values)
        # Reject silent fallback to the narrower four-column table.
        positions={v:xy[0] for xy,v in rows if v in ('Bölüm','Ev','Dep.','Toplam','Piyasa','Fark')}
        headers=('Bölüm','Ev','Dep.','Toplam','Piyasa','Fark')
        self.assertEqual(set(positions),set(headers))
        self.assertTrue(all(positions[a]<positions[b] for a,b in zip(headers,headers[1:])))

    def test_unmatched_and_p0_rows_not_reinterpreted(self):
        for body in (
            'İddaa Programı (2/3)\n• MS Toplam: 226,30 vs 232,50 (DraftKings) → ALT 232,5 %64,5',
            'P0 S2 — geçerli fiyat gözlemi\nAyrı V3 referansı\n• MS Ev Hcp: +8,90 vs -10,50 (Test) → DEP %54,2'):
            rows,_,_=self.capture(body)
            values=[v for _,v in rows]
            self.assertNotIn('Fark',values)
            self.assertIn('vs',' '.join(values))


    def test_every_long_detail_page_respects_wide_aspect(self):
        from PIL import Image
        body='Model / Kaynak — denetim özeti\n'+'\n'.join(
            'Kayıt '+str(i)+' · Kaynak saati bilinmiyor; ödeme kuralı teyitsiz.' for i in range(65))
        png,count=visual_summary_panel(body,match_name='Miami Heat – Washington Wizards')
        self.assertGreater(count,1)
        for i in range(count):
            data,_=visual_summary_panel(body,i,match_name='Miami Heat – Washington Wizards')
            image=Image.open(io.BytesIO(data))
            self.assertEqual(image.width,1600)
            self.assertLessEqual(image.height,VISUAL_DETAIL_HEIGHT)


    def test_short_summary_grows_by_content_not_blank_padding(self):
        from PIL import ImageDraw
        body=SUMMARY.replace('48 dk: DEP %27,8 · EV %70,1 · Normal süre eşitliği: %2,1',
            '48 dk olasılık: geçerli bağlı kayıt yok.')
        body=body.replace('• MS Toplam: 226,30 vs 232,50 (DraftKings) → ALT 232,5 %64,5',
            'Geçerli bağlı fiyat yok; arşiv Piyasa sekmesinde.')
        body=body.replace('S2: BEKLEMEDE · 02:00–03:15 TSİ',
            'S2: BEKLEMEDE · 02:00–03:15 TSİ\nNeden: P0_AUTO_HISTORY_READY_WAITING_WINDOW\nV3 kayıt: 03.12.2026 18:50:23 TSİ')
        seen=[]
        original=ImageDraw.ImageDraw.text
        def capture(draw,xy,text,*a,**kw):
            seen.append((xy,text,kw['font'].size))
            return original(draw,xy,text,*a,**kw)
        with patch.object(ImageDraw.ImageDraw,'text',capture):
            png,count=visual_summary_panel(body,match_name='Miami Heat – Washington Wizards')
        from PIL import Image
        im=Image.open(io.BytesIO(png))
        self.assertEqual(count,1)
        self.assertEqual(im.width,1600)
        self.assertGreater(im.height,1300)
        self.assertLessEqual(im.height,VISUAL_HEIGHT)
        self.assertTrue(any('Geçerli bağlı fiyat yok' in text and size>=60
                            for xy,text,size in seen))
        self.assertTrue(any('kalibrasyon teyitsiz' in text and im.height-xy[1]<=100
                            for xy,text,size in seen))
