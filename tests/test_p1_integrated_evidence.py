from tools.p1_integrated_evidence import BASELINE, summarize_leagues


def test_three_leagues_distinguish_read_from_paired_coverage():
    archives = {code:dict(status="READ",eligible_fixtures=n) for code,n in BASELINE.items()}
    comparisons = [({}, {"a":[({},dict(league="NBA",season="2026/27",fixture_id="a"))],
                         "b":[({},dict(league="EUROLEAGUE",season="2026/27",fixture_id="b"))]})]
    result = summarize_leagues(archives,comparisons,"COMPLETE",[])
    assert result["NBA"]["archive_status"] == "READ"
    assert result["NBA"]["matched_unique_fixtures"] == 1
    assert result["NBA"]["coverage_state"] == "PARTIAL"
    assert result["EUROCUP"]["matched_unique_fixtures"] == 0
    assert result["EUROCUP"]["coverage_state"] == "PARTIAL"


def test_full_match_coverage_requires_all_protocols_and_no_failure():
    archives = {code:dict(status="READ",eligible_fixtures=n) for code,n in BASELINE.items()}
    groups = {code:[({},dict(league=code,season="2026/27",fixture_id=str(i)))
                    for i in range(n)] for code,n in BASELINE.items()}
    comparisons = [({},groups)]
    assert all(v["coverage_state"]=="COMPLETE" for v in summarize_leagues(archives,comparisons,"COMPLETE",[]).values())
    assert all(v["coverage_state"]=="PARTIAL" for v in summarize_leagues(archives,comparisons,"PENDING",[]).values())
    assert all(v["coverage_state"]=="PARTIAL" for v in summarize_leagues(archives,comparisons,"COMPLETE",[{"reason":"INACCESSIBLE_EPERM"}]).values())


def test_inaccessible_archive_does_not_inherit_another_leagues_success():
    result = summarize_leagues({"EUROCUP":{"status":"FAILED","reason":"INACCESSIBLE_EPERM"}},[],"COMPLETE",[])
    assert result["EUROCUP"]["inaccessible"] is True
    assert result["EUROCUP"]["eligible_fixtures"] is None
    assert result["EUROCUP"]["coverage_state"] == "PARTIAL"
    assert result["EUROLEAGUE"]["archive_status"] == "NOT_OBSERVED"
