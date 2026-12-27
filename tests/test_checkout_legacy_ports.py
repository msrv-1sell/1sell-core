import json
from types import SimpleNamespace

import pytest

from src.core.services import checkout_legacy_ports as ports


def pin(**changes):
    return {
        "kind": "payment", "adapter_id": "test-pay", "persisted_id": "test-pay-v1",
        "distribution": "test-pay-bridge", "version": "1.2.3", "sha256": "a" * 64,
        "native_distribution": "test-pay-native", "native_version": "1.2.0", **changes,
    }


@pytest.fixture
def config(monkeypatch, tmp_path):
    path = tmp_path / "deployment.json"
    monkeypatch.setenv(ports.CONFIG_ENV, str(path))

    def configure(*pins):
        path.write_text(json.dumps({
            "contract": ports.CONTRACT, "ports": pins, "defaults": {"payment": "test-pay"},
        }))
        path.chmod(0o600)
        return path

    return configure


def test_ports_disabled_without_operator_manifest(monkeypatch):
    monkeypatch.delenv(ports.CONFIG_ENV, raising=False)
    assert ports.pin_for("payment") is None
    with pytest.raises(ports.LegacyPortUnavailable):
        ports.legacy_port("payment")


def test_manifest_rejects_duplicate_bindings_and_mutable_file(config):
    config(pin(), pin(adapter_id="another-pay"))
    with pytest.raises(ports.LegacyPortUnavailable):
        ports.deployment()

    path = config(pin())
    path.chmod(0o666)
    with pytest.raises(ports.LegacyPortUnavailable):
        ports.deployment()


def test_selection_checks_persisted_id_and_exact_installed_distributions(config, monkeypatch):
    config(pin())
    manifest = {
        "contract": ports.CONTRACT, "kind": "payment", "adapter_id": "test-pay",
        "adapter_version": "1.2.3", "native_distribution": "test-pay-native",
        "native_version": "1.2.0", "revision": "0.1.47",
    }
    adapter = SimpleNamespace(
        manifest=lambda: manifest,
        **{name: lambda: None for name in (*ports.COMMON_METHODS, *ports.ROLE_METHODS["payment"])},
    )
    correct = SimpleNamespace(
        dist=SimpleNamespace(version="1.2.3", metadata={"Name": "Test_Pay_Bridge"}),
        load=lambda: lambda: adapter,
    )
    unrelated = SimpleNamespace(
        dist=SimpleNamespace(version="1.2.4", metadata={"Name": "test-pay-bridge"}),
        load=lambda: pytest.fail("Loaded a different installed version"),
    )
    monkeypatch.setattr(ports, "entry_points", lambda **kwargs: [unrelated, correct])
    monkeypatch.setattr(ports, "version", lambda name: "1.2.0")
    assert ports.legacy_port("payment", "test-pay-v1", persisted=True).adapter is adapter
    with pytest.raises(ports.LegacyPortUnavailable):
        ports.legacy_port("payment", "test-pay-v1")
    with pytest.raises(ports.LegacyPortUnavailable):
        ports.legacy_port("payment", "nonexistent", persisted=True)

    config(pin(sha256="b" * 64))
    monkeypatch.setattr(ports, "version", lambda name: "1.2.1")
    with pytest.raises(ports.LegacyPortUnavailable):
        ports.legacy_port("payment")
