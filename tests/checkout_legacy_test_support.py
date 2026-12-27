"""Native test imports stay outside the Core runtime."""

import json
from pathlib import Path

import pytest

from src.core.services.checkout_legacy_ports import CONFIG_ENV

try:
    from onesell_connector_yookassa.yookassa import YooKassaError, YooKassaTestConnector
except ImportError:
    class YooKassaError(ValueError):
        pass

    class _RequiresNative(type):
        def __getattr__(cls, _name):
            pytest.skip("Pinned native payment package is required")

        def __call__(cls, *args, **kwargs):
            pytest.skip("Pinned native payment package is required")

    class YooKassaTestConnector(metaclass=_RequiresNative):
        pass


def rotate_defaults(monkeypatch, tmp_path, *kinds):
    import os

    existing = os.getenv(CONFIG_ENV)
    if not existing:
        pytest.skip("Pinned legacy port deployment is required")
    deployment = json.loads(Path(existing).read_bytes())
    for kind in kinds:
        previous = next(pin for pin in deployment["ports"] if
                        pin["kind"] == kind and pin["adapter_id"] == deployment["defaults"][kind])
        alternative = f"other-{kind}"
        deployment["ports"].append({**previous, "adapter_id": alternative, "persisted_id": alternative,
                                    "distribution": f"synthetic-{kind}-not-installed"})
        deployment["defaults"][kind] = alternative
    target = tmp_path / "rotated-deployment.json"
    target.write_text(json.dumps(deployment))
    target.chmod(0o600)
    monkeypatch.setenv(CONFIG_ENV, str(target))
