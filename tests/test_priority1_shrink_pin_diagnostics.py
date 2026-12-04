"""One changed-scope regression: fixed experiment refusal diagnostics only."""
import pytest

from hybrid_engine import v3_shrink_experiment as experiment
from hybrid_engine import v3_rate_cap_experiment as rate_cap


@pytest.mark.parametrize("changes,reason", [
    ({"policy": {"different": True}}, "POLICY"),
    ({"source_pins": {"different": True}}, "SOURCE"),
    ({"registered_at_utc": 0}, "CLOCK"),
    ({"registered_at_utc": 101}, "CLOCK"),
    ({"policy": {}, "source_pins": {}, "registered_at_utc": 101}, "POLICY"),
    ({"source_pins": {}, "registered_at_utc": 101}, "SOURCE"),
])
def test_fixed_protocol_refuses_before_reading_records(tmp_path, monkeypatch, changes, reason):
    payload = dict(policy=experiment.CURRENT_POLICY, source_pins={"pin": "same"},
                   registered_at_utc=100)
    payload.update(changes)
    monkeypatch.setattr(experiment, "current_pins", lambda: {"pin": "same"})
    monkeypatch.setattr(experiment, "read_wrapper", lambda path: {"payload": payload})
    def forbidden(*args, **kwargs):
        pytest.fail("refused protocol must not access records or ledger")
    monkeypatch.setattr(experiment, "ReadOnlyAssessments", forbidden)
    monkeypatch.setattr(experiment, "RuntimeLedgerReports", forbidden)
    with pytest.raises(ValueError, match="^SHRINK_ACTIVE_PROTOCOL_PIN_" + reason + "$"):
        experiment._experiment_with_inputs(tmp_path, tmp_path / "ledger", asof=100)


def test_valid_boundary_reaches_existing_record_reader(tmp_path, monkeypatch):
    payload = dict(policy=experiment.CURRENT_POLICY, source_pins={"pin": "same"},
                   registered_at_utc=100)
    monkeypatch.setattr(experiment, "current_pins", lambda: {"pin": "same"})
    monkeypatch.setattr(experiment, "read_wrapper", lambda path: {"payload": payload})
    def stop(path):
        assert path == tmp_path / "records"
        raise ValueError("EXISTING_READER_REACHED")
    monkeypatch.setattr(experiment, "ReadOnlyAssessments", stop)
    with pytest.raises(ValueError, match="^EXISTING_READER_REACHED$"):
        experiment._experiment_with_inputs(tmp_path, tmp_path / "ledger", asof=100)


def test_rate_cap_propagates_precise_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(experiment, "read_wrapper", lambda path: {"payload": {
        "policy": experiment.CURRENT_POLICY, "source_pins": {"pin": "wrong"},
        "registered_at_utc": 1}})
    monkeypatch.setattr(experiment, "current_pins", lambda: {"pin": "same"})
    with pytest.raises(ValueError, match="^SHRINK_ACTIVE_PROTOCOL_PIN_SOURCE$"):
        rate_cap.evaluate(tmp_path, tmp_path / "ledger")
