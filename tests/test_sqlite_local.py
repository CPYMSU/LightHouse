from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
import sqlite3

from fastapi.testclient import TestClient
import psycopg
import pytest

from lighthouse import bootstrap, config, server
from lighthouse.capabilities import CapabilityRegistry
from lighthouse.config import Settings
from lighthouse.kernel import OperationKernel
from lighthouse.models import ExecutionResult, OperationRequest, OperationStatus, TargetKind
from lighthouse.provider import AgentDecision
from lighthouse.sqlite_storage import SQLiteAgentStore, SQLiteDatabase, SQLiteRepository

HEADERS = {"Authorization": "Bearer " + "x" * 32}


def test_sqlite_is_default_on_macos_and_windows_and_keeps_explicit_postgres(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "control_api_key", lambda: "x" * 32)
    monkeypatch.setattr(config, "model_api_key", lambda: "")
    monkeypatch.setenv("LIGHTHOUSE_HOME", str(tmp_path))
    for key in ("LIGHTHOUSE_STORAGE", "LIGHTHOUSE_DATABASE_URL", "LIGHTHOUSE_SQLITE_PATH", "LIGHTHOUSE_INSTANCE_ID"):
        monkeypatch.delenv(key, raising=False)
    local = {}
    monkeypatch.setattr(config, "local_config", lambda: local)
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="darwin"))
    settings = Settings.from_env()
    assert settings.database_mode == "sqlite"
    assert settings.sqlite_path == str(tmp_path / "data" / "lighthouse.sqlite3")
    local["database_url"] = "postgresql://preserved"
    assert Settings.from_env().database_mode == "postgres"
    monkeypatch.setenv("LIGHTHOUSE_STORAGE", "sqlite")
    assert Settings.from_env().database_mode == "sqlite"
    monkeypatch.setenv("LIGHTHOUSE_STORAGE", "temporary")
    assert Settings.from_env().database_mode == "basic"
    monkeypatch.delenv("LIGHTHOUSE_STORAGE")
    monkeypatch.setattr(config, "sys", SimpleNamespace(platform="win32"))
    local.update(platform="windows", database_enabled=False)
    assert Settings.from_env().database_mode == "sqlite"
    local["database_enabled"] = True
    assert Settings.from_env().database_mode == "postgres"


def test_native_conversation_and_receipt_survive_server_replacement(tmp_path, monkeypatch):
    settings = Settings(database_url="", api_key="x" * 32, sqlite_path=str(tmp_path / "state.sqlite3"))

    class Model:
        def decide(self, *, system_prompt, state):
            task = state["run"]["task"]
            if task == "remember unicode 雪":
                return AgentDecision(kind="final", message="Saved 雪")
            if task == "what did I say":
                assert state["conversation"]["recent_turns"][-1]["reply"] == "Saved 雪"
            else:
                assert not state.get("conversation", {}).get("recent_turns")
            return AgentDecision(kind="final", message="OK")

    original = bootstrap.BasicAgentRuntime.__init__
    def use_model(self, repository, kernel, provider, settings):
        original(self, repository, kernel, Model(), settings)
    monkeypatch.setattr(bootstrap.BasicAgentRuntime, "__init__", use_model)

    def post(client, path, payload):
        return client.post(path, headers=HEADERS, json=payload).raise_for_status().json()

    (tmp_path / "example.txt").write_text("雪", encoding="utf-8")
    with TestClient(server.create_instance_app(settings)) as client:
        assert client.get("/healthz").json()["database_mode"] == "sqlite"
        target = post(client, "/v1/targets", {"name": "local", "kind": "system", "config": {
            "platform": "windows" if tmp_path.drive else "linux",
            "default_cwd": str(tmp_path)}})
        workspace = post(client, "/v1/workspaces", {"name": "test", "system_target_id": target["id"]})
        wid = workspace["id"]
        operation = post(client, "/v1/operations", {"workspace_id": wid, "actor": "operator",
            "capability": "system.file.read.v1", "arguments": {"path": "example.txt"}})
        assert operation["receipt"]["ok"]
        first = post(client, "/v1/agent/runs", {"workspace_id": wid, "actor": "operator", "task": "remember unicode 雪"})
        assert first["run"]["status"] == "succeeded"
        cid = first["conversation"]["id"]
        rid = first["run"]["id"]

    with TestClient(server.create_instance_app(settings)) as client:
        restored = client.get(f"/v1/agent/runs/{rid}", headers=HEADERS).raise_for_status().json()
        assert restored["conversation"]["id"] == cid
        assert not restored["conversation"]["approval_active"]
        assert restored["run"]["final_message"] == "Saved 雪"
        op_id = operation["operation"]["id"]
        assert client.get(f"/v1/operations/{op_id}/receipt", headers=HEADERS).raise_for_status().json()["ok"]
        second = post(client, "/v1/agent/runs", {"workspace_id": wid, "actor": "operator",
            "task": "what did I say", "conversation_id": cid})
        assert second["conversation"]["id"] == cid
        assert second["run"]["status"] == "succeeded"
        isolated = post(client, "/v1/agent/runs", {"workspace_id": wid, "actor": "operator",
            "task": "new task", "conversation_id": cid, "new_conversation": True})
        assert isolated["conversation"]["id"] != cid
        assert isolated["run"]["status"] == "succeeded"
        result = client.get("/v1/local/history", headers=HEADERS, params={"actor": "operator", "workspace_id": wid, "q": "雪"}).raise_for_status().json()
        assert result["items"][0]["run"]["id"] == rid
        assert not client.get("/v1/local/history", headers=HEADERS, params={"actor": "other", "workspace_id": wid, "q": "雪"}).raise_for_status().json()["items"]
        metadata = client.get("/v1/admin/runtime", headers=HEADERS).raise_for_status().json()
        assert metadata["durable_operations"] and metadata["local_history"]
        assert not metadata["advanced_memory_fabric"]


def test_parallel_claims_and_online_backup(tmp_path):
    db = SQLiteDatabase(tmp_path / "local.sqlite3")
    repo = SQLiteRepository(db)
    target = repo.create_target(name="local", kind=TargetKind.SYSTEM, config={"transport": "local"})
    workspace = repo.create_workspace(name="project", system_target_id=target.id)
    class Executor:
        def execute(self, capability, target, arguments):
            return ExecutionResult(ok=True, result={"ok": True})
    kernel = OperationKernel(repo, CapabilityRegistry(), {"system": Executor()})
    snapshot = kernel.submit(OperationRequest(capability="system.service.restart.v1", arguments={"service": "fixture"},
        workspace_id=workspace.id, actor="operator", idempotency_key="one-operation"))
    op_id = snapshot["operation"]["id"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed = list(pool.map(lambda _: SQLiteRepository(db).claim_operation(op_id, OperationStatus.AWAITING_CONFIRMATION), range(16)))
    assert sum(item is not None for item in claimed) == 1
    repo.finalize_operation(op_id, ok=True, result={"ok": True})
    repo.finalize_operation(op_id, ok=True, result={"ok": True})
    assert len([e for e in repo.list_events(op_id) if e["event_type"] == "execution_succeeded"]) == 1
    with pytest.raises(ValueError, match="immutable"):
        repo.save_receipt(op_id, ok=False, result={"ok": True})
    copy = db.backup(tmp_path / "backup.sqlite3")
    assert SQLiteRepository(SQLiteDatabase(copy)).get_receipt(op_id)["ok"]
    with pytest.raises(FileExistsError):
        db.backup(copy)


def test_postgres_failure_falls_back_without_touching_saved_data(tmp_path, monkeypatch):
    actual = server.create_app
    def create(settings):
        if settings.database_url:
            raise psycopg.OperationalError("private detail")
        return actual(settings)
    monkeypatch.setattr(server, "create_app", create)
    settings = Settings(database_url="postgresql://private", api_key="x" * 32, sqlite_path=str(tmp_path / "fallback.sqlite3"))
    with TestClient(server.create_instance_app(settings)) as client:
        assert client.get("/healthz").json()["database_mode"] == "sqlite"
        state = client.get("/v1/admin/database", headers=HEADERS).raise_for_status().json()
        assert state["state"] == "degraded" and state["durable"]
        assert "private detail" not in str(state)
    assert settings.database_url == "postgresql://private"


def test_unreadable_sqlite_does_not_erase_file(tmp_path):
    path = tmp_path / "bad.sqlite3"
    original = b"invalid database file"
    path.write_bytes(original)
    settings = Settings(database_url="", api_key="x" * 32, sqlite_path=str(path))
    with TestClient(server.create_instance_app(settings)) as client:
        assert client.get("/healthz").json()["database_mode"] == "basic"
        state = client.get("/v1/admin/database", headers=HEADERS).raise_for_status().json()
        assert state["sqlite_unavailable"] and not state["durable"]
    assert path.read_bytes() == original
