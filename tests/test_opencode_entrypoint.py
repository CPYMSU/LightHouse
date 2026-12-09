from hashlib import sha256
from io import BytesIO
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from lighthouse import instance_entry, opencode_install, server
from lighthouse.config import Settings
from lighthouse.terminal_v2 import _drive_run


def test_engine_status_on_regular_basic_installation():
    settings = Settings(database_url="", api_key="test-control-key-for-basic-mode")
    with TestClient(server.create_instance_app(settings)) as client:
        assert client.get("/v1/admin/engine").status_code == 401
        client.headers["Authorization"] = f"Bearer {settings.api_key}"
        status = client.get("/v1/admin/engine").raise_for_status().json()
        assert status == {"engine": "native", "database_mode": "basic", "model_configured": False}
        assert client.post("/v1/admin/engine/probe").raise_for_status().json()["ready"]
        response = client.post(
            "/v1/agent/runs/example/permission",
            json={"actor": "test", "request_id": "permission-id", "decision": "once"},
        )
        assert response.status_code == 409


def test_engine_permission_uses_request_id_and_separate_route():
    operation_id = "per_test"
    engine_run = {
        "run": {"id": "run-abc", "status": "awaiting_confirmation"},
        "pending_operation": {"engine": "opencode", "auto_available": False, "operation": {"id": operation_id}},
    }
    final = {"run": {"id": "run-abc", "status": "cancelled"}}

    class Client:
        def request(self, method, path, payload):
            assert (method, path) == ("POST", "/v1/agent/runs/run-abc/permission")
            assert payload == {"actor": "operator", "request_id": operation_id, "decision": "reject"}
            return final

    class UI:
        def render_run(self, snapshot, *, seen):
            return seen

        def confirmation(self, pending):
            assert pending == engine_run["pending_operation"]

        def permission_choice(self, *, auto_available):
            assert not auto_available
            return "deny"

        def final(self, snapshot):
            assert snapshot == final

    assert _drive_run(Client(), engine_run, actor="operator", ui=UI(), auto_mode_available=True) == final


def test_installer_verifies_archive_before_replacing_binary(tmp_path, monkeypatch):
    destination = tmp_path / "opencode.exe"
    destination.write_bytes(b"existing installation")
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(destination.name, b"pinned executable")
    payload = archive.getvalue()
    asset_key = (opencode_install.sys.platform, "x64")
    monkeypatch.setattr(opencode_install.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(opencode_install, "managed_opencode_path", lambda: destination)
    monkeypatch.setitem(opencode_install._ASSETS, asset_key, ("fixture.zip", "0" * 64))
    real_client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=payload)))
    with real_client:
        monkeypatch.setattr(opencode_install.httpx, "stream", real_client.stream)
        with pytest.raises(opencode_install.OpenCodeInstallError, match="SHA-256"):
            opencode_install.install_opencode()
        assert destination.read_bytes() == b"existing installation"
        monkeypatch.setitem(opencode_install._ASSETS, asset_key, ("fixture.zip", sha256(payload).hexdigest()))
        assert opencode_install.install_opencode() == destination
        assert destination.read_bytes() == b"pinned executable"


def test_enabling_engine_restores_previous_config_when_probe_fails(tmp_path, monkeypatch):
    base = instance_entry.base_terminal
    config_path = tmp_path / "config.json"
    config = {"model": "fixture", "basic_engine": "native"}
    base.legacy.save_config(config_path, config)
    monkeypatch.setattr(instance_entry.sys, "platform", "win32")
    monkeypatch.setattr(base, "_config", lambda: (config_path, base.legacy.load_config(config_path)))
    monkeypatch.setattr(base, "_require_default_model_installation", lambda *_: None)
    monkeypatch.setattr(instance_entry.shutil, "which", lambda selected: selected)
    restarts = []
    monkeypatch.setattr(base, "_restart_background_service", lambda: restarts.append(base.legacy.load_config(config_path)))

    class Client:
        def request(self, method, path, payload=None):
            if method == "GET":
                return {"engine": "native", "database_mode": "basic", "model_configured": True}
            raise instance_entry.CLIError("OpenCode startup failed")

    monkeypatch.setattr(base, "_client", lambda _: Client())
    with pytest.raises(instance_entry.CLIError, match="Engine setup reverted"):
        instance_entry._engine(["enable", "--binary", str(tmp_path / "opencode.exe")])
    assert restarts[0]["basic_engine"] == "opencode"
    assert restarts[1] == config
    assert base.legacy.load_config(config_path) == config
