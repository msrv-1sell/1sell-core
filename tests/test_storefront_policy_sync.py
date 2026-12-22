import json
from hashlib import sha256

import pytest

from scripts import sync_storefront_policies as sync


def test_bundled_storefront_policy_files_match_the_source_pin():
    sync.synchronize(None, sync.PIN, sync.DATA)


def test_policy_sync_uses_pinned_objects_and_checks_both_before_writing(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    pin = tmp_path / "pin.json"
    revision = "a" * 40
    snapshot, schema = sync.FILES
    blobs = {snapshot: b"snapshot", schema: b"schema"}
    pin.write_text(json.dumps({
        "revision": revision,
        "sha256": {name: sha256(blob).hexdigest() for name, blob in blobs.items()},
    }))
    originals = {name: tmp_path / name for name in sync.FILES}
    for path in originals.values():
        path.write_bytes(b"old")

    def show(command, *, stderr):
        assert command[:4] == ["git", "-C", str(registry), "show"]
        commit, name = command[4].split(":")
        assert commit == revision
        return blobs[name]

    monkeypatch.setattr(sync.subprocess, "check_output", show)
    blobs[schema] = b"invalid"
    with pytest.raises(sync.SnapshotError, match="storefront-policies.schema.json"):
        sync.synchronize(registry, pin, tmp_path)
    assert all(path.read_bytes() == b"old" for path in originals.values())

    blobs[schema] = b"schema"
    assert sync.synchronize(registry, pin, tmp_path) == revision
    assert {name: path.read_bytes() for name, path in originals.items()} == blobs
    sync.synchronize(None, pin, tmp_path)
    originals[snapshot].write_bytes(b"tampered")
    with pytest.raises(sync.SnapshotError, match="storefront-policies.json"):
        sync.synchronize(None, pin, tmp_path)
