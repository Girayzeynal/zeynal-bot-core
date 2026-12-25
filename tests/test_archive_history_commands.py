"""Read-only history/result Telegram rendering regressions."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from hybrid_engine.production_parity import parse_result_args, render_history, render_result, history_command, result_command
from hybrid_engine.universal_premium_ui import _five_card_blocks
from tests.test_phase90 import FrozenPhiladelphiaAudit

DAY = "2026-12-15"
START = int(datetime(2026, 12, 15, 3, 0, tzinfo=ZoneInfo("Europe/Istanbul")).timestamp())

def forecast(**overrides):
    row = dict(league="NBA", fixture_id="fixture-1", fixture_start_utc=START,
        created_utc=START-600, prediction_generated_at_utc=START-620,
        home="Boston Celtics", away="Washington Wizards",
        prediction=[108.25, 103.25], snapshot_sha256="a"*64, actual=[134,103],
        predicted_quarters={"home":[27,29,27,24],"away":[25,24,27,24]},
        actual_periods={"home":[40,31,33,30],"away":[22,25,29,27]})
    row.update(overrides)
    return row

def test_parse_result_command():
    assert parse_result_args(["NBA","2026-12-15","Boston","Celtics","vs","Washington","Wizards"]) == (DAY,"Boston Celtics","Washington Wizards")

def test_parse_result_rejects_wrong_league():
    try: parse_result_args(["EUROLEAGUE",DAY,"A","vs","B"])
    except ValueError as exc: assert "Kullanım" in str(exc)
    else: raise AssertionError("wrong league accepted")

def test_parse_result_rejects_invalid_date():
    try: parse_result_args(["NBA","2026-02-30","A","vs","B"])
    except ValueError: pass
    else: raise AssertionError("invalid date accepted")

def test_parse_result_rejects_same_teams():
    try: parse_result_args(["NBA",DAY,"Boston","vs","Boston"])
    except ValueError: pass
    else: raise AssertionError("same teams accepted")

def test_history_requires_verified_readonly_report():
    assert "kullanılamıyor" in render_history({"status":"ABSTAIN"}).lower()

def test_history_empty_is_explicit():
    assert "bulunamadı" in render_history({"status":"VERIFIED_LIVE_REPORT","query_read_only":True,"forecasts":[]}).lower()

def test_history_renders_first_score_and_sha():
    value=render_history({"status":"VERIFIED_LIVE_REPORT","query_read_only":True,"forecasts":[forecast()]})
    assert "108.25–103.25" in value and "a"*64 in value

def test_history_renders_verified_final():
    value=render_history({"status":"VERIFIED_LIVE_REPORT","query_read_only":True,"forecasts":[forecast()]})
    assert "134–103" in value

def test_result_pending_is_not_fabricated():
    value=render_result([forecast(actual=None)],DAY,"Boston Celtics","Washington Wizards")
    assert "DOĞRULANMIŞ SONUÇ YOK" in value and "Toplam hata" not in value

def test_result_shows_immutable_sha_and_generation_clock():
    value=render_result([forecast()],DAY,"Boston Celtics","Washington Wizards")
    assert "a"*64 in value and "Üretim:" in value and "İlk arşiv:" in value

def test_result_shows_score_and_errors():
    value=render_result([forecast()],DAY,"Boston Celtics","Washington Wizards")
    assert "108.25 – 103.25" in value and "134 – 103" in value
    assert "Toplam hata: -25.50" in value and "Marj hatası:" in value

def test_result_shows_quarter_comparison():
    value=render_result([forecast()],DAY,"Boston Celtics","Washington Wizards")
    assert "1Q · Tahmin 27.00–25.00 | Gerçek 40–22" in value

def test_result_fails_closed_for_missing_fixture():
    value=render_result([forecast()],DAY,"Miami Heat","Chicago Bulls")
    assert "bulunamadı" in value.lower()


def test_missing_market_keeps_primary_five_card_as_first_message():
    snapshot={
        "league":"NBA","home":{"official_name":"Boston Celtics"},
        "away":{"official_name":"Washington Wizards"},"market_snapshot":[],
        "prediction":{
            "home":108.25,"away":103.25,"total":211.5,"margin":5.0,
            "quarters":{"home":[27.0,29.0,27.0,25.25],"away":[25.0,25.0,27.0,26.25]},
            "halves":{"home":[56.0,52.25],"away":[50.0,53.25]},
            "multilayer":{"market_decision":{"market_verified":False,"decision":"LEAN — PLAY DEĞİL"}}
        },
        "calibration_status":"NOT_CALIBRATED"
    }
    cards=_five_card_blocks(snapshot,"")
    assert cards[0].startswith("<b>1/5 · 🏀 ANA MAÇ & KARAR ÖZETİ</b>")
    assert "Beklenen skor: 108.25 – 103.25" in cards[0]
    assert "📈 <b>PİYASA</b>" not in cards[0]


class _CommandMessage:
    def __init__(self): self.sent=[]
    async def reply_text(self,value,**kwargs): self.sent.append(value)


def test_history_command_uses_fixture_isolated_verified_reader_and_warns_on_rejected_group():
    message=_CommandMessage()
    report={"status":"VERIFIED_LIVE_REPORT","query_read_only":True,
        "forecasts":[forecast(actual=None)],"rejected_fixture_groups":1}
    class Reader:
        def read_history(self,league):
            assert league=="NBA"
            return report
    update=SimpleNamespace(effective_message=message)
    context=SimpleNamespace(application=SimpleNamespace(bot_data={"ledger_reports":Reader()}))
    asyncio.run(history_command(update,context))
    assert "108.25–103.25" in message.sent[0]
    assert "1 maç grubu" in message.sent[0]


def test_result_command_uses_fixture_isolated_verified_reader():
    message=_CommandMessage()
    report={"status":"VERIFIED_LIVE_REPORT","query_read_only":True,
        "forecasts":[forecast(actual=None)],"rejected_fixture_groups":0}
    class Reader:
        def read_history(self,league):
            assert league=="NBA"
            return report
    update=SimpleNamespace(effective_message=message)
    context=SimpleNamespace(args=["NBA",DAY,"Boston","Celtics","vs","Washington","Wizards"],
        application=SimpleNamespace(bot_data={"ledger_reports":Reader()}))
    asyncio.run(result_command(update,context))
    assert "108.25 – 103.25" in message.sent[0]
    assert "DOĞRULANMIŞ SONUÇ YOK" in message.sent[0]


def test_history_warning_names_reasons_not_a_seal_failure():
    message=_CommandMessage()
    report={"status":"VERIFIED_LIVE_REPORT","query_read_only":True,"forecasts":[forecast(actual=None)],
        "rejected_fixture_groups":3,"rejected_reasons":{"REPORT_PAYLOAD_LIMIT":2,"REPORT_NATIVE_FINAL_REQUIRED":1}}
    class Reader:
        def read_history(self,league): return report
    asyncio.run(history_command(SimpleNamespace(effective_message=message),
        SimpleNamespace(application=SimpleNamespace(bot_data={"ledger_reports":Reader()}))))
    assert ("Uyarı: 3 maç grubu doğrulamadan geçmedi (REPORT_NATIVE_FINAL_REQUIRED 1, REPORT_PAYLOAD_LIMIT 2); "
            "bu kayıtlar gösterilmedi.") in message.sent[0]
    assert "mühür/kanıt" not in message.sent[0]
