from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import Mock
import zipfile

import httpx
import pytest

from lighthouse import opencode_install


@pytest.fixture
def windows_config(tmp_path, monkeypatch):
    home = tmp_path / "LightHouse Setup"
    home.mkdir()
    path = home / "config.json"
    monkeypatch.setenv("LIGHTHOUSE_HOME", str(home))
    monkeypatch.setenv("LIGHTHOUSE_CONFIG", str(path))
    for name in ("LIGHTHOUSE_BASIC_ENGINE", "LIGHTHOUSE_OPENCODE_BINARY", "LIGHTHOUSE_API_KEY", "LIGHTHOUSE_MODEL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(opencode_install.sys, "platform", "win32")
    monkeypatch.setattr(opencode_install.platform, "machine", lambda: "AMD64")
    path.write_text(json.dumps({"database_enabled": False, "actor": "本機"}), encoding="utf-8")
    return path


@pytest.fixture
def release(monkeypatch):
    binary = b"official fixture executable"
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("opencode.exe", binary)
    payload = archive.getvalue()
    expected = sha256(payload).hexdigest()
    monkeypatch.setitem(opencode_install._ASSETS, ("win32", "x64"), ("fixture.zip", expected))
    monkeypatch.setitem(opencode_install._WINDOWS_EXECUTABLE_HASHES, expected, sha256(binary).hexdigest())
    requests = []

    def get(request):
        requests.append(request)
        return httpx.Response(200, content=payload)

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        monkeypatch.setattr(opencode_install.httpx, "stream", client.stream)
        yield binary, requests


def test_fresh_windows_setup_downloads_only_pin_without_model_or_control_key(windows_config, release, capsys):
    binary, requests = release
    assert opencode_install.main(["--prepare-windows"]) == 0
    config = json.loads(windows_config.read_bytes())
    managed = opencode_install.managed_opencode_path()
    assert config == {
        "actor": "本機", "database_enabled": False, "basic_engine": "opencode",
        "opencode_binary": str(managed),
    }
    assert managed.read_bytes() == binary
    assert [(request.method, str(request.url)) for request in requests] == [
        ("GET", f"https://github.com/anomalyco/opencode/releases/download/v{opencode_install.OPENCODE_VERSION}/fixture.zip"),
    ]
    assert "authorization" not in requests[0].headers
    assert "verified and selected" in capsys.readouterr().out


def test_already_installed_uses_verified_binary_and_keeps_config_bytes(windows_config, release, monkeypatch):
    assert opencode_install.main(["--prepare-windows"]) == 0
    before = windows_config.read_bytes()
    blocked = Mock(side_effect=AssertionError("no download is needed for the verified binary"))
    monkeypatch.setattr(opencode_install.httpx, "stream", blocked)
    assert opencode_install.main(["--prepare-windows"]) == 0
    assert windows_config.read_bytes() == before
    blocked.assert_not_called()


@pytest.mark.parametrize(("settings", "override"), [
    ({"basic_engine": "native"}, {}),
    ({"basic_engine": "opencode", "opencode_binary": "custom-opencode.exe"}, {}),
    ({}, {"LIGHTHOUSE_BASIC_ENGINE": "native"}),
    ({}, {"LIGHTHOUSE_OPENCODE_BINARY": "custom-opencode.exe"}),
])
def test_existing_explicit_engine_choices_are_kept(windows_config, settings, override, monkeypatch, capsys):
    for key, value in override.items():
        monkeypatch.setenv(key, value)
    before = json.dumps({"keep-me": 17, **settings}, indent=4).encode("utf-8")
    windows_config.write_bytes(before)
    blocked = Mock(side_effect=AssertionError("existing setting must be respected before any download"))
    monkeypatch.setattr(opencode_install, "install_opencode", blocked)
    assert opencode_install.main(["--prepare-windows"]) == 0
    assert windows_config.read_bytes() == before
    assert "Keeping the existing" in capsys.readouterr().out
    blocked.assert_not_called()


def test_upgrades_old_managed_version_and_keeps_other_fields(windows_config, release):
    old_binary = opencode_install.managed_opencode_path().parent.parent / "2.4.0" / "opencode.exe"
    old_binary.parent.mkdir(parents=True)
    old_binary.write_bytes(b"previous installed executable")
    windows_config.write_text(json.dumps({
        "basic_engine": "opencode", "opencode_binary": str(old_binary), "database_url": "postgresql://saved",
        "model_key_source": "saved",
    }), encoding="utf-8")
    assert opencode_install.main(["--prepare-windows"]) == 0
    updated = json.loads(windows_config.read_bytes())
    assert updated["opencode_binary"] == str(opencode_install.managed_opencode_path())
    assert updated["database_url"] == "postgresql://saved"
    assert updated["model_key_source"] == "saved"
    assert old_binary.read_bytes() == b"previous installed executable"


@pytest.mark.parametrize("failure", ["network", "archive hash"])
def test_download_failure_preserves_config_and_existing_binary(windows_config, release, failure, monkeypatch, capsys):
    _, requests = release
    managed = opencode_install.managed_opencode_path()
    managed.parent.mkdir(parents=True)
    managed.write_bytes(b"unverified existing file")
    before = json.dumps({
        "database_url": "postgresql://keep-secret", "basic_engine": "opencode", "opencode_binary": str(managed),
    }, indent=4).encode("utf-8")
    windows_config.write_bytes(before)
    if failure == "network":
        monkeypatch.setattr(opencode_install.httpx, "stream", Mock(side_effect=httpx.ConnectError("keep-secret")))
    else:
        monkeypatch.setitem(opencode_install._ASSETS, ("win32", "x64"), ("fixture.zip", "0" * 64))
    assert opencode_install.main(["--prepare-windows"]) == 1
    assert windows_config.read_bytes() == before
    assert managed.read_bytes() == b"unverified existing file"
    output = capsys.readouterr()
    assert "OpenCode setup could not finish" in output.out
    assert "keep-secret" not in output.out + output.err
    assert len(requests) == (failure == "archive hash")


def test_installer_fallback_config_remains_native_if_download_fails(windows_config, monkeypatch):
    untouched = windows_config.read_bytes()
    monkeypatch.setattr(opencode_install.httpx, "stream", Mock(side_effect=httpx.ConnectError("unavailable")))
    assert opencode_install.main(["--prepare-windows"]) == 1
    assert windows_config.read_bytes() == untouched
    assert not opencode_install.managed_opencode_path().exists()


def test_rechecks_explicit_selection_changed_during_download(windows_config, monkeypatch):
    new_config = b'{"basic_engine":"native","changed_during_install":true}'

    def install() -> Path:
        windows_config.write_bytes(new_config)
        return opencode_install.managed_opencode_path()

    monkeypatch.setattr(opencode_install, "install_opencode", install)
    assert opencode_install.main(["--prepare-windows"]) == 0
    assert windows_config.read_bytes() == new_config
