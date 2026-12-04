from hybrid_engine.provider_access import credentials, ProviderAccess


def test_explicit_quota_hold_never_loads_keys(monkeypatch,tmp_path):
    monkeypatch.setenv("ZEYNAL_TEST_PROVIDER_QUOTA_HOLD","1")
    path=tmp_path/"providers.env"
    path.write_text("invalid private file: must not be opened")
    keys=credentials({"ODDS_API_KEY":"test-key"},path=path)
    assert keys=={}
    access=ProviderAccess(keys,getter=lambda *a,**k: (_ for _ in ()).throw(AssertionError("provider called")))
    assert access.get("THE_ODDS_API","/v4/sports/")["status"]=="KEY_NOT_AVAILABLE_IN_TEST_PROCESS"
    monkeypatch.delenv("ZEYNAL_TEST_PROVIDER_QUOTA_HOLD")
    assert credentials({"ODDS_API_KEY":"test-key"},path=tmp_path/"absent")=={"THE_ODDS_API":"test-key"}
