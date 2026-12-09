import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import psycopg

from lighthouse import config, server, terminal
from lighthouse.bootstrap import BasicAgentRuntime
from lighthouse.config import Settings
from lighthouse.provider import AgentDecision


HEADERS = {"Authorization": "Bearer " + "x" * 32}


def test_windows_uses_saved_database_only_after_explicit_activation(monkeypatch):
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(config, "control_api_key", lambda: "x" * 32)
    monkeypatch.setattr(config, "model_api_key", lambda: "")
    monkeypatch.delenv("LIGHTHOUSE_DATABASE_URL", raising=False)
    local = {"platform": "windows"}
    monkeypatch.setattr(config, "local_config", lambda: local)

    assert Settings.from_env().database_mode == "sqlite"
    monkeypatch.setenv("LIGHTHOUSE_DATABASE_URL", "postgresql://another")
    assert Settings.from_env().database_mode == "sqlite"
    local.update(database_url="postgresql://private", database_managed=True)
    legacy = Settings.from_env()
    assert legacy.database_mode == "sqlite"
    assert not legacy.database_managed
    assert legacy.database_status()["configured"]
    assert "--existing" in legacy.database_status()["next_step"]
    local["database_enabled"] = False
    assert Settings.from_env().database_mode == "sqlite"

    local["database_enabled"] = True
    settings = Settings.from_env()
    assert settings.database_url == "postgresql://private"
    assert settings.database_managed


def test_basic_api_runs_without_postgres_and_guides_optional_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="win32"))

    class Model:
        def decide(self, *, system_prompt, state):
            assert "lh database install" in system_prompt
            return AgentDecision(kind="final", message="Basic run completed", reason="test")

    original = BasicAgentRuntime.__init__

    def use_test_model(self, repository, kernel, provider, settings):
        original(self, repository, kernel, Model(), settings)

    monkeypatch.setattr(BasicAgentRuntime, "__init__", use_test_model)
    settings = Settings(database_url="", api_key="x" * 32)
    (tmp_path / "example.txt").write_text("hello", encoding="utf-8")
    with TestClient(server.create_instance_app(settings)) as client:
        health = client.get("/healthz").json()
        assert health["database_mode"] == "basic"
        assert health["runtime_id"]
        assert client.get("/v1/admin/database").status_code == 401
        database = client.get("/v1/admin/database", headers=HEADERS).json()
        assert database["state"] == "disabled"
        assert database["setup_supported"]
        assert "lh database install" in database["next_step"]
        assert client.post("/v1/admin/migrate", headers=HEADERS).status_code == 409
        assert client.get("/v1/capabilities?kernel=data", headers=HEADERS).json()["items"] == []

        target = client.post(
            "/v1/targets",
            headers=HEADERS,
            json={"kind": "system", "name": "local", "config": {
                "platform": "windows" if tmp_path.drive else "linux",
                "default_cwd": str(tmp_path),
            }},
        )
        target.raise_for_status()
        workspace = client.post(
            "/v1/workspaces",
            headers=HEADERS,
            json={"name": "workspace", "system_target_id": target.json()["id"]},
        )
        workspace.raise_for_status()
        workspace_id = workspace.json()["id"]

        operation = client.post("/v1/operations", headers=HEADERS, json={
            "workspace_id": workspace_id, "actor": "operator", "capability": "system.file.read.v1",
            "arguments": {"path": "example.txt"},
        })
        operation.raise_for_status()
        assert operation.json()["operation"]["status"] == "succeeded"
        run = client.post("/v1/agent/runs", headers=HEADERS, json={
            "workspace_id": workspace_id, "actor": "operator", "task": "Check setup",
        })
        run.raise_for_status()
        assert run.json()["run"]["status"] == "succeeded"


def test_windows_startup_database_failure_keeps_api_available(monkeypatch, caplog):
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="win32"))
    actual_create_app = server.create_app

    def create_app(settings):
        if settings.database_url:
            raise psycopg.OperationalError("sensitive-connection-detail")
        return actual_create_app(settings)

    monkeypatch.setattr(server, "create_app", create_app)
    settings = Settings(database_url="postgresql://sensitive-connection-detail", api_key="x" * 32)
    with TestClient(server.create_instance_app(settings)) as client:
        assert client.get("/healthz").json()["database_mode"] == "basic"
        database = client.get("/v1/admin/database", headers=HEADERS).json()
        assert database["state"] == "unavailable"
        assert database["configured"]
        assert "sensitive-connection-detail" not in str(database)
    assert "sensitive-connection-detail" not in caplog.text


def test_open_terminal_preserves_database_activated_in_another_shell(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setenv("LIGHTHOUSE_CONFIG", str(path))
    terminal.legacy.save_config(path, {
        "database_url": "postgresql://active", "database_enabled": True, "database_managed": True,
    })

    terminal._save({"workspace": "open-project", "active_database_mode": "basic"})

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "workspace": "open-project",
        "database_url": "postgresql://active",
        "database_enabled": True,
        "database_managed": True,
    }
