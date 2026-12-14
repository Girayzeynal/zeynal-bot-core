"""League-neutral V1/V3 presentation for verified production snapshots.

This module is presentation-only: it never fetches providers, runs simulations,
writes forecasts, or mutates the prediction ledger. Missing candidate evidence
is rendered explicitly rather than inferred.
"""
import html
import secrets
import time

from core.team_identity import digest
from hybrid_engine.elite_render import split_blocks
from hybrid_engine.telegram_premium_ui import cache_report, keyboard, page_view


def _canonical_market_label(snapshot):
    """Display entity-level line corroboration, never inventory breadth."""
    prediction = snapshot.get("prediction") or {}
    decision = ((prediction.get("multilayer") or {}).get("market_decision") or {})
    evidence = (snapshot.get("evidence_diagnostics") or {}).get("market") or {}
    state = evidence.get("market_state") or {}
    if state.get("code") == "FIXTURE_OR_MARKET_CONFLICT" or state.get("status") == "ÇELİŞKİ":
        return "ÇELİŞKİ"
    line_status = state.get("line_consensus_status")
    if line_status == "VERIFIED_MULTI_SOURCE_LINE":
        return "ÇOKLU KAYNAK DOĞRULANDI"
    if line_status == "MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS":
        return "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK"
    if line_status == "SINGLE_SOURCE_UNCONFIRMED":
        return "TEK KAYNAK"
    if line_status == "VERİ YOK":
        return "VERİ YOK"
    # Legacy snapshots lack entity-level line consensus. Preserve their
    # single/empty coverage diagnostics, but never infer corroboration from
    # aggregate MULTI_SOURCE_QUOTES or a source inventory count.
    decision_status = decision.get("market_status")
    if decision_status == "ÇELİŞKİ":
        return "ÇELİŞKİ"
    if state.get("status") == "VERİ YOK" or (
            state.get("quote_count") == 0 and state.get("provider_count", 0) == 0):
        return "VERİ YOK"
    provider_count = state.get("provider_count")
    pair_count = state.get("full_game_pair_provider_count")
    if provider_count == 1 or pair_count == 1 or decision_status == "TEK KAYNAK":
        return "TEK KAYNAK"
    if (isinstance(provider_count, int) and provider_count > 1) or (
            isinstance(pair_count, int) and pair_count > 1):
        return "ÇOKLU KAYNAK KAPSAMI · AYNI BAREM TEYİDİ YOK"
    return "DOĞRULANMADI"


def _periods(snapshot):
    prediction = snapshot["prediction"]
    lines = ["📊 <b>PERİYOTLAR | KAYITLI PROJEKSİYON</b>",
             "Skor sırası: Ev sahibi – Deplasman. Yeni hesaplama yapılmadı.",
             "Projeksiyon: kayıtlı dinlenme düzeltmeleri uygulanmış değerler; tarihsel eşleşme matrisi ham temel karşılaştırmadır."]
    quarters = prediction.get("quarters") or {}
    quarter_home = quarters.get("home", [])
    quarter_away = quarters.get("away", [])
    halves = prediction.get("halves") or {}
    for key, label in (("1H", "İlk yarı"), ("2H", "İkinci yarı")):
        index = 0 if key == "1H" else 1
        quarter_index = 0 if key == "1H" else 2
        if (len(quarter_home) >= quarter_index + 2 and
                len(quarter_away) >= quarter_index + 2):
            home_value = sum(quarter_home[quarter_index:quarter_index + 2])
            away_value = sum(quarter_away[quarter_index:quarter_index + 2])
            lines.append(f"<b>{label}</b>: {home_value:.2f} – {away_value:.2f}")
        else:
            pair = halves.get("home", [])
            away = halves.get("away", [])
            if len(pair) > index and len(away) > index:
                lines.append(f"<b>{label}</b>: {pair[index]:.2f} – {away[index]:.2f}")
    for index in range(4):
        home = quarters.get("home", [])
        away = quarters.get("away", [])
        if len(home) > index and len(away) > index:
            lines.append(f"<b>{index + 1}. çeyrek</b>: {home[index]:.2f} – {away[index]:.2f}")

    layer = prediction.get("multilayer")
    lines.extend(["", "🧩 <b>V1/V3 | ÇOK KATMANLI PERİYOT DENETİMİ</b>"])
    if not isinstance(layer, dict):
        lines.append("Bu arşiv kaydında çok katmanlı periyot çıktısı bulunmuyor: VERİ YOK.")
        lines.append("Eski kayıt geriye dönük değiştirilmedi veya yeniden hesaplanmadı.")
        return "\n".join(lines)

    profile = layer.get("historical_profile") or {}
    matrix = profile.get("matchup") or []
    lines.append(
        f"Son 10 maç çeyrek matrisi | En net: {html.escape(str(profile.get('clearest_period', 'VERİ YOK')))}"
        f" | En riskli: {html.escape(str(profile.get('riskiest_period', 'VERİ YOK')))}"
    )
    tied_periods = profile.get("clearest_period_candidates") or []
    if len(tied_periods) > 1:
        lines.append("Gösterilen S/G eşitliği (3 basamak): " + ", ".join(
            html.escape(str(x)) for x in tied_periods) +
            " | eşitlik bozma: düşük gözlenen varyans, ardından erken periyot.")
    lines.append("Tarihsel eşleşme satırları: ham tarihsel temel; dinlenme etkisi bu satırlara geri dağıtılmaz.")
    market_state = ((prediction.get("multilayer") or {}).get("market_decision") or {})
    lines.append("Ortak piyasa durumu: " + html.escape(_canonical_market_label(snapshot))
                 + " | " + html.escape(str(market_state.get("decision", "LEAN — PLAY DEĞİL"))))
    rest = (prediction.get("multilayer") or {}).get("rest_adjustment") or {}
    if rest:
        for side, label in (("home", "Ev"), ("away", "Dep")):
            item = rest.get(side) or {}
            lines.append(f"{label} dinlenme: {item.get('rest_days', 'VERİ YOK')} gün"
                         + (" | B2B" if item.get("b2b") is True else "")
                         + f" | etki {float(item.get('score_delta', 0.0)):+.2f}"
                         + " | " + html.escape(str(item.get("status", "VERİ YOK"))))
    lines.append(
        "1H veri sınıfı: " + html.escape(str(profile.get("first_half_confidence", "VERİ YOK")))
        + " (kalibre edilmiş olasılık değildir)."
    )
    if matrix:
        for row in matrix:
            line = (f"{html.escape(str(row.get('period', 'Q?')))} tarihsel eşleşme: "
                    f"{float(row['home_expected']):.1f} – {float(row['away_expected']):.1f}"
                    f" | fark {float(row['expected_margin']):+.1f}")
            if type(row.get("margin_variance")) in (int, float):
                line += f" | gözlenen fark varyansı {float(row['margin_variance']):.2f}"
            if type(row.get("signal_to_noise")) in (int, float):
                line += f" | sinyal/gürültü {float(row['signal_to_noise']):.3f}"
            lines.append(line)
    else:
        lines.append("Tarihsel eşleşme matrisi: VERİ YOK.")

    adjustment = layer.get("injury_rotation") or {}
    lines.append("<b>Sakatlık / rotasyon etkisi</b>")
    for side, label in (("home", "Ev"), ("away", "Dep")):
        item = adjustment.get(side) or {}
        raw = item.get("raw_quarters") or []
        adjusted = item.get("adjusted_quarters") or []
        if len(raw) == 4 and len(adjusted) == 4:
            lines.append(
                f"{label}: ham {sum(raw):.1f} → revize {sum(adjusted):.1f}"
                f" | {html.escape(str(item.get('status', 'VERİ YOK')))}"
            )
        else:
            lines.append(f"{label}: oyuncu etkisi {html.escape(str(item.get('status', 'VERİ YOK')))}")
        for reason in item.get("reasons") or []:
            lines.append(html.escape(str(reason)))
    lines.append("Oyuncu bazlı doğrulanmış girdi yoksa skor etkisi uygulanmaz.")

    covariance = layer.get("covariance_simulation") or {}
    if covariance:
        lines.append(
            f"Deterministik periyot toplamı: {sum(quarters.get('home', [])):.2f} – "
            f"{sum(quarters.get('away', [])):.2f}"
        )
        lines.append(
            f"<b>Kovaryanslı simülasyon</b>: {int(covariance.get('simulations', 0)):,} senaryo"
            f" | {html.escape(str(covariance.get('covariance_assumption', 'varsayım belirtilmedi')))}"
        )
        lines.append(
            "Cross-team pace correlation: "
            + f"{float(covariance.get('cross_team_pace_correlation', 0.0)):+.3f}"
            + " | gözlem " + str(int(covariance.get("cross_team_pace_observations", 0)))
            + " | " + html.escape(str(covariance.get("cross_team_pace_method", "VERİ YOK")))
        )
        lines.append(
            f"Simülasyon örneklem ortalaması: {float(covariance.get('home_total', 0)):.1f} – "
            f"{float(covariance.get('away_total', 0)):.1f}"
            f" | 1H {float(covariance.get('home_1h', 0)):.1f} – {float(covariance.get('away_1h', 0)):.1f}"
            f" | 2H {float(covariance.get('home_2h', 0)):.1f} – {float(covariance.get('away_2h', 0)):.1f}"
        )
        cumulative = covariance.get("cumulative_margin") or []
        if len(cumulative) == 4:
            lines.append("Kümülatif fark Δ1→Δ2→Δ3→Δ4: " + " → ".join(f"{float(v):+.1f}" for v in cumulative))
        scenarios = covariance.get("scenario_counts") or {}
        if scenarios:
            lines.append("Senaryolar: " + " | ".join(
                f"{html.escape(str(key))} {int(value)}" for key, value in sorted(scenarios.items())
            ))
    else:
        lines.append("Kovaryanslı simülasyon: VERİ YOK.")

    market = layer.get("market_decision") or {}
    lines.append(
        "Piyasa: " + html.escape(_canonical_market_label(snapshot))
        + " | " + html.escape(str(market.get("decision", "LEAN — PLAY DEĞİL")))
    )
    lines.append("NOT_CALIBRATED · Simülasyon sonucu doğrulanmış bahis olasılığı değildir.")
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
    p05, p50, p95 = (quantiles.get("p05"), quantiles.get("p50"), quantiles.get("p95"))
    if all(type(v) in (int, float) for v in (p05, p50, p95)) and p95 >= p05 and p50 > 0:
        width = float(p95) - float(p05)
        lines.append(f"Dağılım riski · P05–P95 genişliği: {width:.2f} sayı ({100*width/float(p50):.1f}% P50).")
        lines.append("Bu, arşivlenmiş simülasyon yayılımıdır; kalibre hata olasılığı değildir.")
    else:
        lines.append("Dağılım riski: P05, P50 ve P95 birlikte bulunmadığından hesaplanmadı.")
    lines.extend(["P25–P75 veya P05–P95 çifti yoksa bant türetilmez.",
                  "NOT_CALIBRATED · Aralık kapsaması doğrulanmadı."])
    return "\n".join(lines)


def _dedupe_distribution_card(text):
    """Keep one canonical distribution card if upstream render fragments were merged."""
    heading = "🎯 <b>DAĞILIM ARALIKLARI</b>"
    if not isinstance(text, str) or text.count(heading) <= 1:
        return text
    first = text.find(heading)
    second = text.find(heading, first + len(heading))
    # The ranges section is a standalone card; a repeated copy is never a
    # second independent evidence item and must not be shown twice.
    return text[:second].rstrip()


def _sections(snapshot, timeline_info):
    prediction = snapshot["prediction"]
    league = str(snapshot.get("league") or "BİLİNMİYOR")
    model = str(snapshot.get("model_version") or "BİLİNMİYOR")
    model_digest = str(snapshot.get("model_digest") or "BİLİNMİYOR")
    source = str(snapshot.get("provider") or "BİLİNMİYOR")
    record_sha = digest(snapshot) if snapshot.get("created_at_utc") and snapshot.get("model_digest") else None
    market_quotes = snapshot.get("market_snapshot") or []
    market_decision = ((prediction.get("multilayer") or {}).get("market_decision") or {})
    market_diag = (snapshot.get("evidence_diagnostics") or {}).get("market") or {}
    market_state = market_diag.get("market_state") or {}
    market_label = _canonical_market_label(snapshot)
    market_verified = (market_decision.get("market_verified") is True and
                       market_label in {"TEK KAYNAK", "ÇOKLU KAYNAK DOĞRULANDI"})
    model_total = prediction.get("total")
    model_spread = prediction.get("margin")
    market_total = market_decision.get("market_total")
    market_spread = market_decision.get("market_spread")
    if market_quotes:
        market_lines = [
            "📈 <b>PİYASA</b>",
            f"{len(market_quotes)} maç ve zaman penceresi doğrulanmış teklif bu tahmin kaydına salt-okunur bağlandı.",
            "Piyasa: " + html.escape(str(market_label)),
        ]
        if market_verified and all(type(v) in (int, float) for v in (model_total, model_spread, market_total, market_spread)):
            market_lines.append(f"Toplam · Model {model_total:.2f} | Piyasa medyanı {market_total:.2f}")
            implied_margin = market_decision.get("market_implied_home_margin")
            market_lines.append(
                f"Ev marjı (ev−dep) · Model {model_spread:+.2f}"
                + f" | ham ev handikap çizgisi {market_spread:+.2f}"
                + (f" | aynı eksende piyasanın ima ettiği ev marjı {float(implied_margin):+.2f}"
                   if type(implied_margin) in (int, float) else " | piyasanın ima ettiği ev marjı doğrulanmadı"))
        else:
            market_lines.append("Karşılaştırılabilir tam maç toplamı ve ev handikapı birlikte doğrulanmadı.")
        if market_decision.get("p_fair_total_over") is not None:
            market_lines.append(f"No-vig toplam ÜST p_fair: %{100*market_decision['p_fair_total_over']:.1f} "
                                f"({market_decision.get('no_vig_total_books', 0)} eşleşmiş fiyat çifti)")
        if market_decision.get("p_fair_home_cover") is not None:
            market_lines.append(f"No-vig ev handikap p_fair: %{100*market_decision['p_fair_home_cover']:.1f} "
                                f"({market_decision.get('no_vig_spread_books', 0)} eşleşmiş fiyat çifti)")
        if market_decision.get("edge_total_points") is not None:
            market_lines.append(f"Model − piyasa toplam farkı: {market_decision['edge_total_points']:+.2f} sayı")
        if market_decision.get("edge_home_cover_points") is not None:
            market_lines.append(f"Model − piyasa ima edilen ev marjı farkı: {market_decision['edge_home_cover_points']:+.2f} sayı")
        market_lines.extend(["Bu farklar kalibre bahis olasılığı veya PLAY sinyali değildir.",
                             "NOT_CALIBRATED · Kalibrasyon yok.", "LEAN — PLAY DEĞİL"])
        market = "\n".join(market_lines)
    else:
        missing_market_label = market_label
        market = ("📈 <b>PİYASA</b>\nBu analiz kaydına bağlanmış, maç ve zaman damgası doğrulanmış "
                  "piyasa teklifi yok: VERİ YOK.\nPiyasa: " + html.escape(str(missing_market_label))
                  + "\nLEAN — PLAY DEĞİL")
    if market_diag:
        market_sources = market_diag.get("source_summary") or {}
        current_error = market_diag.get("error_code")
        if (not current_error and not market_quotes and market_diag.get("status") in {
                "AUTHENTICATION_FAILED","ACCESS_OR_PLAN_DENIED","RATE_LIMITED",
                "PROVIDER_COOLDOWN","PROVIDER_NETWORK_OR_RESPONSE_ERROR",
                "KEY_NOT_AVAILABLE_IN_TEST_PROCESS","PROVIDER_QUOTA_EXHAUSTED",
                "LOCAL_DAILY_REQUEST_BUDGET"}):
            current_error = market_diag.get("status")
        market += ("\n<b>SAĞLAYICI / EŞLEŞME TANISI</b>"
                   + "\nAşama: " + html.escape(str(market_diag.get("stage", "MARKET_QUOTES")))
                   + " | piyasa sonucu: " + html.escape(str(market_diag.get("status", "VERİ YOK")))
                   + (" | mevcut adım hatası: " + html.escape(str(current_error))
                      if current_error else "")
                   + (" | HTTP: " + str(market_diag.get("http_status"))
                      if current_error and type(market_diag.get("http_status")) is int else "")
                   + "\nTeklif kaynağı: " + html.escape(", ".join(market_sources.get("sources") or []) or "VERİ YOK")
                   + " | sağlayıcı sayısı: " + str(market_sources.get("source_count", 0))
                   + " | İddaa: " + html.escape(str(market_diag.get("iddaa_status", "NOT_CONFIGURED"))))
        provider_failures = market_diag.get("provider_failures") or []
        if provider_failures:
            details = []
            for failure in provider_failures:
                provider = str(failure.get("provider") or "BİLİNMİYOR")
                status = str(failure.get("error_code") or failure.get("status") or "BAŞARISIZ")
                http_status = failure.get("http_status")
                details.append(provider + ": " + status +
                               ((" (HTTP " + str(http_status) + ")") if type(http_status) is int else ""))
            market += "\nSağlayıcı erişim sorunu: " + html.escape("; ".join(details))
        iddaa_status = str(market_diag.get("iddaa_status") or "")
        if iddaa_status == "IDDAA_SOURCE_OR_SCHEMA_UNAVAILABLE":
            market += "\nİddaa kapsamı: kaynak erişimi veya veri şeması doğrulanamadı; doğrulanmış İddaa baremi yok."
        elif iddaa_status not in ("", "NOT_CONFIGURED", "IDDAA_QUOTES_VERIFIED"):
            market += "\nİddaa kapsamı: doğrulanmış İddaa baremi yok (" + html.escape(iddaa_status) + ")."
        if market_diag.get("auth_fallback_status"):
            market += chr(10) + "Kimlik doğrulama yedeği: " + html.escape(str(market_diag["auth_fallback_status"]))
        if market_state:
            market += ("\nTam maç toplam + ev handikapı: "
                       + html.escape(str(market_state.get("full_game_total_and_home_handicap", "VERİ YOK")))
                       + " | ortak sağlayıcı " + str(market_state.get("full_game_pair_provider_count", 0))
                       + " | sağlayıcılar " + html.escape(", ".join(market_state.get("full_game_pair_providers") or [])))
        fixture_clock = market_diag.get("fixture_clock") or {}
        if fixture_clock:
            market += ("\nMaç saati UTC / TSİ / ET: "
                       + html.escape(str(fixture_clock.get("fixture_start_utc", "VERİ YOK"))) + " / "
                       + html.escape(str(fixture_clock.get("fixture_start_tsi", "VERİ YOK"))) + " / "
                       + html.escape(str(fixture_clock.get("fixture_start_et", "VERİ YOK"))))
        window_views = fixture_clock.get("provider_window_tsi_et") or {}
        if window_views:
            for key in ("commenceTimeFrom", "commenceTimeTo"):
                view = window_views.get(key) or {}
                if view:
                    market += ("\nPiyasa pencere " + ("başlangıç" if key.endswith("From") else "bitiş")
                               + " UTC / TSİ / ET: "
                               + html.escape(str(view.get("utc", "VERİ YOK"))) + " / "
                               + html.escape(str(view.get("tsi", "VERİ YOK"))) + " / "
                               + html.escape(str(view.get("et", "VERİ YOK"))))
        fixture_diag = market_diag.get("fixture_diagnostic") or {}
        if market_diag.get("fixture_reason"):
            market += "\nFixture eşleşme nedeni: " + html.escape(str(market_diag["fixture_reason"]))
        if fixture_diag.get("target", {}).get("start_utc"):
            market += "\nHedef başlangıç UTC: " + html.escape(str(fixture_diag["target"]["start_utc"]))
        for candidate in (fixture_diag.get("candidates") or [])[:3]:
            market += ("\nAday: " + html.escape(str(candidate.get("home", "?"))) + " – "
                       + html.escape(str(candidate.get("away", "?"))) + " | "
                       + html.escape(str(candidate.get("start_utc", "?"))) + " | Δ "
                       + html.escape(str(candidate.get("delta_seconds", "?"))) + " sn")
    assessment = snapshot.get("player_input_assessment") or {}
    signals = assessment.get("signals") or {}
    eligible = assessment.get("eligible") is True
    gate = "UYGUNLUK KAPISI: VERIFIED_PLAYER_INPUTS_ELIGIBLE" if eligible else "UYGUNLUK KAPISI: UNVERIFIED_NO_PLAYER_INPUTS"
    roster_packet = snapshot.get("roster_evidence") or {}
    roster_observations = roster_packet.get("records") or []
    roster_source_line = ("Resmî kadro gözlemi: " + str(len(roster_observations))
                          + " kayıt · Kaynak durumu: " + str(roster_packet.get("status", "VERİ YOK"))
                          + " · Kaynak sayısı: " + str(roster_packet.get("source_count", 0)))
    roster = ("🏥 <b>KADRO / SAKATLIK / ROTASYON</b>\n"
              + html.escape(gate) + "\n"
              + "S1 tarihsel rotasyon: " + ("KANIT VAR" if signals.get("S1") is True else "ADAY HAZIR DEĞİL") + "\n"
              + "S2 koşullu OUT: " + ("KANIT VAR" if signals.get("S2") is True else "ADAY HAZIR DEĞİL") + "\n"
              + "S0_CAL sapma düzeltmesi: " + ("KANIT VAR" if signals.get("S0_CAL") is True else "ADAY HAZIR DEĞİL") + "\n"
              + ("Doğrulanmış oyuncu girdisi uygunluk kapısından geçti." if eligible else
                 "Oyuncu etkisi mevcut tahmine uygulanmadı; veri yok veya kanıt yetersiz."))
    diagnostics = snapshot.get("evidence_diagnostics") or {}
    roster_diag = diagnostics.get("roster") or {}
    rotation_diag = diagnostics.get("rotation") or {}
    market_diag = diagnostics.get("market") or {}
    maturity = roster_diag.get("evidence_maturity") or {}
    pre_signals = roster_packet.get("pre_signals") or []
    roster += ("\nÖn sinyal havuzu: " + str(len(pre_signals))
               + " | " + html.escape(str(maturity.get("status", "VERİ YOK")))
               + " | " + html.escape(str(maturity.get("tier", "NO_OBSERVATION")))
               + " | maça kalan Δt " + str(maturity.get("delta_seconds", "VERİ YOK")) + " sn")
    for item in pre_signals[:12]:
        roster += ("\nÖN SİNYAL · " + html.escape(str(item.get("player") or "Oyuncu kimliği yok"))
                   + " | " + html.escape(str(item.get("status") or "DURUM YOK"))
                   + " | " + html.escape(str(item.get("source_status") or "ÖN SİNYAL"))
                   + " | kaynak " + html.escape(", ".join(item.get("sources") or []))
                   + " | Δt " + str(item.get("delta_seconds", "VERİ YOK")) + " sn"
                   + " | model etkisi YOK")
    roster += ("\nÖn sinyaller ayrı inceleme kuyruğunda tutulur; S1/S2/S0_CAL uygunluk bayraklarına otomatik terfi etmez. "
               "Teyitli oyuncu kimliği, resmî saat, rotasyon ve kalibrasyon kapıları korunur.")
    rejected_team_rows = roster_diag.get("cross_team_rejected_count")
    if type(rejected_team_rows) is int:
        roster += "\nMaç dışı takım kayıtları reddedildi: " + str(rejected_team_rows)
    roster += ("\n<b>KANIT KABUL/RET TANISI</b>"
               + "\nKadrolar: " + html.escape(str(roster_diag.get("outcome", "NOT_RECORDED")))
               + " | " + html.escape(str(roster_diag.get("error_code") or roster_packet.get("status", "UNKNOWN")))
               + "\nResmî PDF: " + html.escape(str(roster_diag.get("official_extraction_status") or
                    ("PDF_NOT_REACHED" if not roster_diag.get("official_report_discovered") else "EXTRACTION_STATUS_NOT_RECORDED")))
               + " | eşleşen satır " + str(roster_diag.get("official_fixture_rows", 0))
               + " | saat doğrulandı " + ("EVET" if roster_diag.get("official_pdf_clock_verified") is True else "HAYIR")
               + " | aday engeli " + html.escape(str(roster_diag.get("candidate_block_reason") or "YOK"))
               + "\nResmî kaynak aşaması: " + html.escape(str(roster_diag.get("official_stage") or "NOT_RECORDED"))
               + " | kod: " + html.escape(str(roster_diag.get("official_code") or "YOK"))
               + " | HTTP: " + html.escape(str(roster_diag.get("official_http_status") or "YOK"))
               + " | keşif: " + html.escape(str(roster_diag.get("official_discovery_mode") or "YOK"))
               + "\nRotasyon: " + html.escape(str(rotation_diag.get("outcome", "NOT_RECORDED")))
               + f" | aday {rotation_diag.get('candidates_before', 0)} → {rotation_diag.get('candidates_after', 0)}"
               + " | neden " + html.escape(str(rotation_diag.get("error_code") or "YOK"))
               + "\nPiyasa: " + html.escape(str(market_diag.get("outcome", "NOT_RECORDED")))
               + f" | kabul {market_diag.get('accepted', 0)} | ret {market_diag.get('rejected', 0)}"
               + " | " + html.escape(str(market_diag.get("error_code") or market_diag.get("status", "UNKNOWN"))))
    archive = ("🗃 <b>İLK TAHMİN — ARŞİV</b>\n"
               "Gösterilen kayıt, analiz servisinin döndürdüğü aynı snapshot'tır.\n"
               f"Lig: {html.escape(league)}\n"
               f"Fixture: {html.escape(str(snapshot.get('fixture_id', 'BİLİNMİYOR')))}\n"
               f"Kayıt SHA-256: {html.escape(str(record_sha or 'KALICI TAHMİN KAYDI YOK'))}\n"
               "Ayrı bir V1 arşiv kimliği bu raporda doğrulanmadı: VERİ YOK. "
               "Orijinal snapshot değiştirilmedi.")
    diagnostics = snapshot.get("evidence_diagnostics") or {}
    model_sources = diagnostics.get("model_sources") or {}
    evidence_sources = diagnostics.get("sources") or {}
    audit = ("🛡 <b>MODEL / KAYNAK</b>\n"
             f"Lig: {html.escape(league)}\nModel: {html.escape(model)}\n"
             f"Model SHA: {html.escape(model_digest)}\nFixture sağlayıcısı: {html.escape(source)}\n"
             + "Model tarihsel girdileri: " + html.escape(str(model_sources.get("status", "VERİ YOK")))
             + f" | {model_sources.get('source_count', 0)}/16 | "
             + html.escape(", ".join(model_sources.get("sources") or []) or "VERİ YOK")
             + "\nÇok kaynaklı kanıt havuzu: " + html.escape(str(evidence_sources.get("status", "VERİ YOK")))
             + f" | {evidence_sources.get('source_count', 0)}/16 | "
             + html.escape(", ".join(evidence_sources.get("sources") or []) or "VERİ YOK")
             + "\nModel güveni: NOT_CALIBRATED · 100 fit + 100 ayrık audit tamamlanmadan güven endeksi üretilmez.\n"
             + "Risk görünümü: periyot varyansı ve P05–P95 dağılım genişliği ham tanı metrikleridir; kalibre risk olasılığı değildir.\n"
             + "Yalnızca doğrulanmış V1/V3 kapsamı etkinleştirilir.\n"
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
            f"🏀 <b>ZEYNAL | {html.escape(league)} ANALİZ</b>\n"
            "<b>TAHMİN ÜRETİLMEDİ</b> · Bu lig için doğrulanmış üretim analiz motoru hazır değil.\n"
            + html.escape(str(report.get("html") or "VERİ YOK / ADAY HAZIR DEĞİL"))
            + "\nDetay düğmeleri yalnızca eksik veri ve kapsam durumunu gösterir."
        )
    else:
        layer = prediction.get("multilayer") or {}
        profile = layer.get("historical_profile") or {}
        market_decision = layer.get("market_decision") or {}
        market_quick_line = ("📈 Piyasa: " + html.escape(_canonical_market_label(snapshot))
            + " | " + html.escape(str(market_decision.get("decision", "LEAN — PLAY DEĞİL"))) + chr(10))
        layer_line = (
            "🧩 Çok katmanlı periyot: AKTİF · En net "
            + html.escape(str(profile.get("clearest_period", "VERİ YOK")))
            + " · En riskli " + html.escape(str(profile.get("riskiest_period", "VERİ YOK")))
            + " (ayrıntı: Periyotlar).\n"
            if layer else "🧩 Çok katmanlı periyot: bu kayıtta VERİ YOK.\n"
        )
        summary = (
            f"🏀 <b>ZEYNAL | {html.escape(league)} ANALİZ</b>\n"
            f"<b>{home}</b> 🆚 <b>{away}</b>\n"
            f"Skor: <b>{prediction.get('home', 0):.2f} – {prediction.get('away', 0):.2f}</b>\n"
            f"Toplam: {prediction.get('total', 0):.2f} · Ev farkı: {prediction.get('margin', 0):+.2f}\n"
            + layer_line
            + market_quick_line
            + "NOT_CALIBRATED · Güven endeksi yok.\n"
            "Detay düğmeleri aynı kayıtlı tahmini okur; yeni tahmin üretmez."
        )
    sections = _sections(snapshot, timeline_info)
    sections = {key: _dedupe_distribution_card(value) for key, value in sections.items()}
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
