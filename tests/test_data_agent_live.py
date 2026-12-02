from hybrid_engine.data_agent_live import LiveDataAgent,allowed,PER_CYCLE


def test_live_agent_bounded_native_failure_and_no_paid_access(tmp_path):
    calls=[]
    def denied(provider,url):
        calls.append((provider,url))
        return dict(provider=provider,source_url=url,status='SOURCE_RATE_LIMITED',http_status=429,retry_after_seconds=600)
    a=LiveDataAgent(tmp_path/'agent',fetcher=denied)
    a.step()
    assert a.status['status']=='LIVE_SHADOW_NO_SOURCE'
    assert 0<len(calls)<=PER_CYCLE
    assert a.status['paid_requests']==0
    assert not a.status['production_changed']
    assert not list(a.raw.glob('*.json'))
    assert all(allowed(p,u) for p,u in calls)
    assert not allowed('THE_ODDS_API','https://api.the-odds-api.com/v4/sports')
    assert not allowed('ESPN','https://site.api.espn.com.evil.test/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261202&limit=1000')
