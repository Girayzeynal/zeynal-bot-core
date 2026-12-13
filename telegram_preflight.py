"""Telegram-only fixture clock diagnostics; deliberately outside pinned model code."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from universal_analysis import render_preflight

ISTANBUL = ZoneInfo("Europe/Istanbul")


def render_identity_preflight(report, requested_day):
    """Add human-readable clocks without changing fixture identity or model pins."""
    rendered = render_preflight(report)
    if report.get("reason") != "FIXTURE_ALREADY_STARTED_OR_COMPLETED":
        return rendered

    fixture = report.get("fixture") or {}
    start_ts = fixture.get("start_ts_utc")
    if type(start_ts) is not int or start_ts <= 0:
        return rendered

    start_utc = datetime.fromtimestamp(start_ts, timezone.utc)
    start_tsi = start_utc.astimezone(ISTANBUL)
    provider_date = start_utc.isoformat(timespec="seconds").replace("+00:00", "Z")
    status = "TAMAMLANDI" if fixture.get("completed") else "Başlangıç saati geçti"
    ids = fixture.get("provider_fixture_ids") or []
    provider = report.get("provider") or "Sağlayıcı"

    lines = [
        "İstenen maç günü (TSİ): " + str(requested_day),
        provider + " sağlayıcı takvim tarihi: " + provider_date,
        "Doğrulanmış başlangıç (UTC): " + provider_date,
        "Doğrulanmış başlangıç (TSİ): " + start_tsi.isoformat(timespec="seconds"),
        "Maç durumu: " + status,
        "Sağlayıcı maç kimliği: " + (", ".join(str(value) for value in ids) or "VERİ YOK"),
    ]
    return rendered + "\n" + "\n".join(lines)



def render_service_preflight(report, requested_day):
    """Render the preflight carried by the production analysis service."""
    preflight = report.get("preflight")
    if report.get("status") != "ABSTAIN" or not isinstance(preflight, dict):
        return report.get("html", "")
    return render_identity_preflight(preflight, requested_day)
