from hybrid_engine.data_agent_benchmark import compare


def test_real_pinned_archive_paired_transport():
    r=compare()
    assert r['fixture_count']==4
    assert r['identical_document_digests']==4
    assert r['causal_clock_pairs']==4
    # Do not market the existing cache's benefit as a new agent improvement.
    assert r['existing_source_reads']==r['central_source_reads']==1
    assert r['forced_429_attempts']==1
    assert r['forced_429_status']=='SOURCE_RATE_LIMITED'
    assert r['second_attempt_status']=='SOURCE_COOLDOWN'
    assert r['live_http_calls']==0
    assert not r['forecast_mae_computed']
    assert not r['production_changed']
