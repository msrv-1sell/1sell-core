import os

import pytest

from src.core.services import studio_release_secrets as credentials


SETTING = "STUDIO_RELEASE_VERIFIER_TOKEN"
TOKEN = "fixture-secret-for-studio-tests-only"


def install_file_sources(monkeypatch, directory, *names):
    for name in names:
        path = directory / name.lower()
        path.write_text(os.environ[name] + "\n", encoding="ascii")
        path.chmod(0o400)
        monkeypatch.delenv(name)
        monkeypatch.setenv(name + "_FILE", str(path))


def test_studio_one_source_preserves_env_and_accepts_a_closed_file(monkeypatch, tmp_path):
    monkeypatch.setenv(SETTING, TOKEN)
    assert credentials.bearer(SETTING) == TOKEN
    install_file_sources(monkeypatch, tmp_path, SETTING)
    assert credentials.bearer(SETTING) == TOKEN
    assert SETTING not in os.environ
    monkeypatch.setenv(SETTING, "")
    with pytest.raises(ValueError, match="exactly one source"):
        credentials.bearer(SETTING)
    monkeypatch.delenv(SETTING)
    monkeypatch.delenv(SETTING + "_FILE")
    with pytest.raises(ValueError, match="exactly one source"):
        credentials.bearer(SETTING)


@pytest.mark.parametrize("mode", [0o000, 0o440, 0o644, 0o700, 0o4600])
def test_studio_file_requires_exact_private_mode(monkeypatch, tmp_path, mode):
    path = tmp_path / "secret"
    path.write_text(TOKEN, encoding="ascii")
    path.chmod(mode)
    monkeypatch.setenv(SETTING + "_FILE", str(path))
    with pytest.raises(ValueError, match="Invalid Studio secret file"):
        credentials.bearer(SETTING)


def test_studio_secret_rejects_bad_file_paths_and_ownership(monkeypatch, tmp_path):
    path = tmp_path / "secret"
    path.write_text(TOKEN, encoding="ascii")
    path.chmod(0o600)
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    for invalid in ("secret", "", str(alias), str(tmp_path), str(tmp_path / "missing")):
        monkeypatch.setenv(SETTING + "_FILE", invalid)
        with pytest.raises(ValueError, match="Invalid Studio secret file"):
            credentials.bearer(SETTING)
    monkeypatch.setenv(SETTING + "_FILE", str(path))
    with monkeypatch.context() as change:
        uid = os.geteuid()
        change.setattr(credentials.os, "geteuid", lambda: uid + 1)
        with pytest.raises(ValueError, match="Invalid Studio secret file"):
            credentials.bearer(SETTING)
    (tmp_path / "hardlink").hardlink_to(path)
    with pytest.raises(ValueError, match="Invalid Studio secret file"):
        credentials.bearer(SETTING)


@pytest.mark.parametrize("value", [b"a" * 514, b"x\xff", b" " + TOKEN.encode(), b"token\n",
                                    TOKEN.encode() + b"\n\n", TOKEN.encode() + b"\r\n"])
def test_studio_file_never_coerces_invalid_values(monkeypatch, tmp_path, value):
    path = tmp_path / "secret"
    path.write_bytes(value)
    path.chmod(0o600)
    monkeypatch.setenv(SETTING + "_FILE", str(path))
    with pytest.raises(ValueError) as error:
        credentials.bearer(SETTING)
    assert TOKEN not in str(error.value)


def test_studio_owner_key_file_is_exact_hex(monkeypatch, tmp_path):
    name = "STUDIO_RELEASE_OWNER_REF_KEY"
    monkeypatch.setenv(name, "a0" * 32)
    install_file_sources(monkeypatch, tmp_path, name)
    assert credentials.owner_key(name) == "a0" * 32
    path = tmp_path / name.lower()
    path.chmod(0o600)
    path.write_text("A0" * 32, encoding="ascii")
    with pytest.raises(ValueError, match="Invalid Studio secret value"):
        credentials.owner_key(name)
