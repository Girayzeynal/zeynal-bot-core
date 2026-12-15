from verified_analysis import _iddaa_status_code


def test_iddaa_statuses_keep_fixture_market_and_league_failures_distinct():
    cases = {
        "İddaa · Aynı ligde kesin maç eşleşmesi bulunamadı.": "IDDAA_NO_EXACT_FIXTURE",
        "İddaa · Birden fazla kesin maç adayı bulundu.": "IDDAA_AMBIGUOUS_FIXTURE",
        "İddaa · Maç eşleşti ancak desteklenen aktif market bulunamadı.": "IDDAA_NO_SUPPORTED_MARKET",
        "İddaa · Market şeması doğrulanamadı.": "IDDAA_MARKET_SCHEMA_UNAVAILABLE",
        "İddaa · Lig kimliği bültende doğrulanamadı.": "IDDAA_LEAGUE_IDENTITY_CONFLICT",
    }
    for message, expected in cases.items():
        assert _iddaa_status_code(message) == expected


def test_iddaa_structured_diagnostic_code_is_allowlisted():
    assert _iddaa_status_code({"code": "IDDAA_AMBIGUOUS_FIXTURE"}) == "IDDAA_AMBIGUOUS_FIXTURE"
    assert _iddaa_status_code({"code": "UNTRUSTED_CODE"}) == "IDDAA_NO_VERIFIED_EXACT_QUOTE"


def test_iddaa_diagnostic_schema_contains_required_provenance_fields():
    diagnostic = {
        "league_id": 251000,
        "source_document_sha256": "a" * 64,
        "source_observed_at_utc": 1760000000,
        "candidate_count": 0,
        "normalized_home_identity": "valencia",
        "normalized_away_identity": "dubai",
        "start_epoch_difference_seconds": 0,
        "rejection_reason": "NO_EXACT_FIXTURE",
    }
    assert len(diagnostic["source_document_sha256"]) == 64
    assert diagnostic["candidate_count"] == 0
    assert diagnostic["start_epoch_difference_seconds"] == 0

def test_legacy_exact_fixture_message_remains_compatible():
    assert _iddaa_status_code(
        "İddaa · Aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi."
    ) == "IDDAA_NO_EXACT_FIXTURE"


def test_legacy_and_current_no_fixture_messages_share_only_fixture_status():
    messages = (
        "İddaa · Aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi.",
        "İddaa · Aynı ligde kesin maç eşleşmesi bulunamadı.",
    )
    assert {_iddaa_status_code(message) for message in messages} == {
        "IDDAA_NO_EXACT_FIXTURE"
    }
