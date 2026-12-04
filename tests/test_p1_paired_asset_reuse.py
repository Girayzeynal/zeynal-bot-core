"""Changed-scope regression: read-only paired asset cache never crosses a pin or file change."""
import json
import pytest

from core.team_identity import digest
from hybrid_engine.paired_archive_audit import ReadOnlyRegistry, ReadOnlyAssessments


@pytest.mark.parametrize("reader", [ReadOnlyRegistry, ReadOnlyAssessments])
def test_paired_asset_reuse_and_revalidation(tmp_path, reader, monkeypatch):
    root = tmp_path.resolve()
    payload = {"value": 1}
    path = root / "asset.json"
    path.write_text(json.dumps(payload))
    ref = {"file": path.name, "sha256": digest(payload)}
    registry = reader(root)
    calls = []
    original = type(path).open

    def counted(self, *args, **kwargs):
        if self == path:
            calls.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", counted)
    assert registry.read_asset(ref) == payload
    assert registry.read_asset(ref) == payload
    assert len(calls) == 1
    with pytest.raises(ValueError, match="FORWARD_ASSET_PIN"):
        registry.read_asset(dict(ref, sha256="0" * 64))
    path.write_text(json.dumps({"value": 222}))
    with pytest.raises(ValueError, match="FORWARD_ASSET_PIN"):
        registry.read_asset(ref)
    with pytest.raises(ValueError, match="FORWARD_ASSET_PATH"):
        registry.read_asset(dict(ref, file="../asset.json"))


def test_paired_publication_cache_rejects_changed_pin(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    payload = {"forecast": {"sha256": "abc"}}
    path = root / "first-test.json"
    path.write_text(json.dumps({"payload": payload, "sha256": digest(payload)}))
    registry = ReadOnlyRegistry(root)
    original = type(path).open
    reads = []
    def counted(self, *args, **kwargs):
        if self == path:
            reads.append(self)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(type(path), "open", counted)
    assert registry.publication(path) == payload
    assert registry.publication(path) == payload
    assert len(reads) == 1
    path.write_text(json.dumps({"payload": {"forecast": {}}, "sha256": "bad"}))
    with pytest.raises(ValueError, match="FORWARD_PUBLICATION_PIN"):
        registry.publication(path)
