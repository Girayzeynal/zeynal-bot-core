"""League-neutral V1/V3 presentation for verified production snapshots.

This module is presentation-only: it never fetches providers, runs simulations,
writes forecasts, or mutates the prediction ledger. Missing candidate evidence
is rendered explicitly rather than inferred.
"""
import html
import secrets
import time

from hybrid_engine.elite_render import split_blocks
from hybrid_engine.telegram_premium_ui import cache_report, keyboard, page_view


def _periods(snapshot):
    prediction = snapshot["prediction"]
    lines = ["📊 <b>PERİYOTLAR | KAYITLI PROJEKSİYON</b>",
             "Skor sırası: Ev sahibi – Deplasman. Yeni hesaplama yapılmadı."]
    quarters = prediction.get("quarters") or {}
    halves = prediction.get("halves") or {}
    quarter_home = quarters.get("home", [])
    quarter_away = quarters.get("away", [])
    for key, label in (("1H", "İlk yarı"), ("2H", "İkinci yarı")):
        index = 0 if key == "1H" else 2
        if len(quarter_home) >= index + 2 and len(quarter_away) >= index + 2:
            home_value = sum(quarter_home[index:index + 2])
            away_value = sum(quarter_away[index:index + 2])
            lines.append(f"<b>{label}</b>: {home_value:.2f} – {away_value:.2f}")
        else:
            pair = halves.get("home", [])
            away = halves.get("away", [])
            half_index = 0 if key == "1H" else 1
            if len(pair) > half_index and len(away) > half_index:
                lines.append(f"<b>{label}</b>: {pair[half_index]:.2f} – {away[half_index]:.2f}")
    for index in range(4):
        home = quarters.get("home", [])
        away = quarters.get("away", [])
        if len(home) > index and len(away) > index:
            lines.append(f"<b>{index + 1}. çeyrek</b>: {home[index]:.2f} – {away[index]:.2f}")
    if len(lines) == 2:
        lines.append("Periyot kırılımı bu kayıtta bulunmuyor: VERİ YOK.")
    return "\n".join(lines)


def _ranges(snapshot):
    simulation = snapshot["prediction"].get("simulation") or {}
    quantiles = simulation.get("total_quantiles") or {}
    lines = ["🎯 <b>DAĞILIM ARALIKLARI</b>",
             "Yalnızca tahmin kaydında saklanan nicelikler gösterilir."]
    found = False
    for key in ("p05", "p10", "p25", "p50", "p75", "p90", "p95"):
        value = quantiles.get(key)
        if isinstance(value, (int, float)):
            lines.append(f"{key.upper()}: {value:.2f}")
            found = True
    if not found:
        lines.append("Bu tahminde saklanmış dağılım nicelikleri yok: VERİ YOK.")
    lines.extend(["P25–P75 veya P05–P95 çifti yoksa bant türetilmez.",
                  "NOT_CALIBRATED · Aralık kapsaması doğrulanmadı."])
    return "\n".join(lines)


def _sections(snapshot, timeline_info):
    prediction = snapshot["prediction"]
    league = str(snapshot.get("league") or "BİLİNMİYOR")
    model = str(snapshot.get("model_version") or "BİLİNMİYOR")
    digest = str(snapshot.get("model_digest") or "BİLİNMİYOR")
    source = str(snapshot.get("provider") or "BİLİNMİYOR")
    market = ("📈 <b>PİYASA</b>\nBu analiz kaydına bağlanmış, maç ve zaman damgası doğrulanmış "
              "piyasa teklifi yok: VERİ YOK.\nEdge veya bahis yönü üretilmedi.")
    roster = ("🏥 <b>KADRO / SAKATLIK / ROTASYON</b>\n"
              "Maç ve tahmin zamanına bağlanmış doğrulanmış oyuncu verisi yok: VERİ YOK.\n"
              "S1 tarihsel rotasyon: ADAY HAZIR DEĞİL.\n"
              "S2 koşullu OUT: ADAY HAZIR DEĞİL.\n"
              "S0_CAL sapma düzeltmesi: ADAY HAZIR DEĞİL.\n"
              "Oyuncu etkisi mevcut tahmine uygulanmadı.")
    archive = ("🗃 <b>İLK TAHMİN — ARŞİV</b>\n"
               "Gösterilen kayıt, analiz servisinin döndürdüğü aynı snapshot'tır.\n"
               f"Lig: {html.escape(league)}\n"
               f"Fixture: {html.escape(str(snapshot.get('fixture_id', 'BİLİNMİYOR')))}\n"
               f"Kayıt SHA-256: {html.escape(str(snapshot.get('snapshot_sha256') or 'ayrı kaydedilmemiş'))}\n"
               "Ayrı bir V1 arşiv kimliği bu raporda doğrulanmadı: VERİ YOK. "
               "Orijinal snapshot değiştirilmedi.")
    audit = ("🛡 <b>MODEL / KAYNAK</b>\n"
             f"Lig: {html.escape(league)}\nModel: {html.escape(model)}\n"
             f"Model SHA: {html.escape(digest)}\nKaynak: {html.escape(source)}\n"
             "Kalibrasyon: NOT_CALIBRATED · Güven endeksi yok.\n"
             "V1/V3 adaylarının doğrulanmış lig kapsamı yoksa etkinleştirilmez.\n"
             "V2 katmanı bu üretim sunum yoluna dahil değildir.\n"
             + timeline_info)
    return {
        "period": _periods(snapshot),
        "ranges": _ranges(snapshot),
        "market": market,
        "audit": audit,
        "roster": roster,
        "archive": archive,
    }


def present(report, cache, chat_id, timeline_info=""):
    """Attach a cached, league-neutral detail keyboard to verified or abstained analyses."""
    if not isinstance(report, dict):
        return report
    unavailable = report.get("status") == "ABSTAIN"
    if unavailable:
        league = str(report.get("requested_league") or "UNKNOWN")
        snapshot = {
            "league": league, "fixture_id": "NOT_CREATED", "prediction": {},
            "home": {}, "away": {}, "model_version": "NOT_CONFIGURED",
            "model_digest": "NOT_AVAILABLE", "provider": "NOT_VERIFIED",
        }
    else:
        if report.get("status") != "ANALYSIS_OK":
            return report
        snapshot = report.get("snapshot")
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("prediction"), dict):
            return report
        league = str(snapshot.get("league") or "UNKNOWN")
    home = html.escape(str(snapshot.get("home", {}).get("official_name", "Ev sahibi")))
    away = html.escape(str(snapshot.get("away", {}).get("official_name", "Deplasman")))
    prediction = snapshot["prediction"]
    if unavailable:
        summary = (
            f"🏀 <b>ZEYNAL | {html.escape(league)} ANALİZ</b>\\n"
            "<b>TAHMİN ÜRETİLMEDİ</b> · Bu lig için doğrulanmış üretim analiz motoru hazır değil.\\n"
            + html.escape(str(report.get("html") or "VERİ YOK / ADAY HAZIR DEĞİL"))
            + "\\nDetay düğmeleri yalnızca eksik veri ve kapsam durumunu gösterir."
        )
    else:
        summary = (
            f"🏀 <b>ZEYNAL | {html.escape(league)} ANALİZ</b>\\n"
            f"<b>{home}</b> 🆚 <b>{away}</b>\\n"
            f"Skor: <b>{prediction.get('home', 0):.2f} – {prediction.get('away', 0):.2f}</b>\\n"
            f"Toplam: {prediction.get('total', 0):.2f} · Ev farkı: {prediction.get('margin', 0):+.2f}\\n"
            "NOT_CALIBRATED · Güven endeksi yok.\\n"
            "Detay düğmeleri aynı kayıtlı tahmini okur; yeni tahmin üretmez."
        )
    sections = _sections(snapshot, timeline_info)
    pages = {key: split_blocks(value.splitlines(), limit=3200) for key, value in sections.items()}
    token = secrets.token_hex(6)
    entry = {
        "summary": summary,
        "sections": sections,
        "section_pages": pages,
        "chat_id": chat_id,
        "tipoff_utc": snapshot.get("fixture_start_utc"),
        "decision_card": False,
        "league": league,
    }
    cache_report(cache, token, entry)
    return dict(report, html_parts=[summary], html=summary,
                reply_markup=keyboard(token),
                presentation_version="UNIVERSAL_V1_V3_PRODUCTION_UNAVAILABLE" if unavailable
                else "UNIVERSAL_V1_V3_PRODUCTION_V1")


def install(app):
    """Register cache-only zui callbacks for production /analyze reports."""
    from telegram.ext import CallbackQueryHandler

    async def callback(update, context):
        query = update.callback_query
        if query is None:
            return
        parts = (query.data or "").split(":")
        if len(parts) not in (3, 4) or parts[0] != "zui":
            return
        _, token, section = parts[:3]
        raw_page = parts[3] if len(parts) == 4 else "0"
        if not raw_page.isascii() or not raw_page.isdigit():
            await query.answer("Sayfa numarası geçersiz.", show_alert=True)
            return
        page = int(raw_page)
        cache = context.application.bot_data.get("premium_reports", {})
        entry = cache.get(token)
        if not entry or entry.get("chat_id") != update.effective_chat.id:
            await query.answer("Bu raporun oturumu sona erdi. /analyze ile tekrar açın.", show_alert=True)
            return
        if section not in ("summary", "period", "ranges", "market", "audit", "roster", "archive"):
            await query.answer("Bölüm bulunamadı.", show_alert=True)
            return
        try:
            body, count = page_view(entry, section, page, now=int(time.time()))
        except (KeyError, TypeError, ValueError):
            await query.answer("Sayfa bulunamadı.", show_alert=True)
            return
        await query.answer()
        try:
            await query.edit_message_text(
                body, parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=keyboard(token, section=section, page=page, pages=count))
        except Exception as exc:
            if "Message is not modified" not in str(exc):
                raise

    app.add_handler(CallbackQueryHandler(
        callback,
        pattern=r"^zui:[0-9a-f]{12}:(summary|period|market|ranges|audit|roster|archive)(?::[0-9]{1,3})?$",
    ), group=-40)
