from __future__ import annotations

import time

from fastapi.testclient import TestClient

from lighthouse import bootstrap, server
from lighthouse.config import Settings
from lighthouse.provider import AgentDecision


def test_background_auto_applies_first_pending_write_and_continues_basic_run(tmp_path, monkeypatch):
    files = {
        "index.html": "<html><body>LightHouse</body></html>",
        "about.html": "<html><body>About</body></html>",
    }
    decisions = [
        AgentDecision(
            kind="tool", capability="system.file.write.v1",
            arguments={"path": path, "content": content}, reason="Write a project page",
        )
        for path, content in files.items()
    ]
    decisions.append(AgentDecision(kind="final", message="Both pages are ready.", reason="Pages written"))

    class Model:
        def decide(self, *, system_prompt, state):
            return next(script)

    script = iter(decisions)
    monkeypatch.setattr(bootstrap, "DisabledProvider", Model)
    settings = Settings(database_url="", api_key="test-control-key-for-basic-mode")
    headers = {"Authorization": f"Bearer {settings.api_key}"}

    with TestClient(server.create_instance_app(settings), headers=headers) as client:
        assert client.get("/healthz").json()["database_mode"] == "basic"
        target = client.post("/v1/targets", json={
            "name": "test-project",
            "kind": "system",
            "config": {
                "platform": "windows" if tmp_path.drive else "linux",
                "default_cwd": str(tmp_path),
                "allowed_roots": [str(tmp_path)],
            },
        }).raise_for_status().json()
        workspace = client.post("/v1/workspaces", json={
            "name": "test-workspace", "system_target_id": target["id"],
        }).raise_for_status().json()
        initial = client.post("/v1/agent/runs", json={
            "workspace_id": workspace["id"], "actor": "test-operator", "task": "Write both HTML pages",
        }).raise_for_status().json()
        assert initial["run"]["status"] == "awaiting_confirmation"
        pending = initial["pending_operation"]["operation"]
        assert pending["capability"] == "system.file.write.v1"
        assert pending["envelope"]["arguments"]["path"] == "index.html"
        assert not any((tmp_path / path).exists() for path in files)

        run_url = f"/v1/agent/runs/{initial['run']['id']}"
        authorized = client.post(f"{run_url}/auto-authorize", json={
            "actor": "test-operator", "background": True, "scope": "conversation",
        }).raise_for_status().json()
        assert authorized["auto_authorization_background"] is True

        final = authorized
        deadline = time.monotonic() + 4
        while final["run"]["status"] != "succeeded" and time.monotonic() < deadline:
            time.sleep(0.025)
            final = client.get(run_url).raise_for_status().json()

        assert final["run"]["status"] == "succeeded", [step["kind"] for step in final["steps"]]
        assert final["run"]["final_message"] == "Both pages are ready."
        assert final["pending_operation"] is None
        assert final["run"]["auto_confirm"] is False
        assert {path: (tmp_path / path).read_text(encoding="utf-8") for path in files} == files

        receipts = [
            step["payload"] for step in final["steps"]
            if step["kind"] == "observation" and step["payload"]["capability"] == "system.file.write.v1"
        ]
        assert len(receipts) == 2
        assert receipts[0]["operation_id"] == pending["id"]
        assert all(item["receipt"]["ok"] for item in receipts)


def test_basic_conversation_approval_covers_later_commands_until_revoked(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()

    def tool(capability, **arguments):
        return AgentDecision(kind="tool", capability=f"system.{capability}.v1", arguments=arguments, reason="fixture")

    done = AgentDecision(kind="final", message="Done.", reason="fixture")
    decisions = iter([
        tool("directory.create", path="pages"),
        tool("file.write", path="pages/index.html", content="<p>First turn</p>"),
        tool("shell.exec", command="echo first-turn"),
        done,
        tool("shell.exec", command="echo different-actor"),
        tool("shell.exec", command="echo second-turn"),
        tool("test.run", command="echo test-turn"),
        done,
        tool("shell.exec", command="echo outside-project", cwd=str(sibling)),
        tool("shell.exec", command="echo new-conversation"),
        tool("shell.exec", command="echo after-revoke"),
    ])

    class Model:
        def decide(self, *, system_prompt, state):
            return next(decisions)

    monkeypatch.setattr(bootstrap, "DisabledProvider", Model)
    settings = Settings(database_url="", api_key="test-conversation-permission")
    headers = {"Authorization": f"Bearer {settings.api_key}"}

    with TestClient(server.create_instance_app(settings), headers=headers) as client:
        target = client.post("/v1/targets", json={
            "name": "local-project",
            "kind": "system",
            "config": {
                "platform": "windows" if tmp_path.drive else "linux",
                "default_cwd": str(project),
                "allowed_roots": [str(tmp_path)],
            },
        }).raise_for_status().json()
        workspace = client.post("/v1/workspaces", json={
            "name": "project", "system_target_id": target["id"],
        }).raise_for_status().json()

        def start(**changed):
            return client.post("/v1/agent/runs", json={
                "workspace_id": workspace["id"], "actor": "operator", "task": "Test the project", **changed,
            })

        first = start(auto_confirm=True).raise_for_status().json()
        assert first["run"]["status"] == "awaiting_confirmation"
        pending = first["pending_operation"]
        assert pending["auto_available"] is True
        assert pending["auto_scope_kind"] == "conversation"
        assert pending["auto_summary"].endswith(str(project))
        conversation_id = first["conversation"]["id"]
        run_id = first["run"]["id"]

        approval_url = f"/v1/agent/runs/{run_id}/auto-authorize"
        stale = client.post(approval_url, json={"actor": "operator", "background": False})
        assert stale.status_code == 409
        assert not (project / "pages").exists()
        approved = client.post(approval_url, json={
            "actor": "operator", "background": False, "scope": "conversation",
        }).raise_for_status().json()
        assert approved["run"]["status"] == "succeeded"
        assert approved["conversation"]["approval_active"] is True
        assert (project / "pages" / "index.html").read_text(encoding="utf-8") == "<p>First turn</p>"
        assert len([step for step in approved["steps"] if step["kind"] == "auto_confirmation"]) == 3

        other = start(conversation_id=conversation_id, actor="other").raise_for_status().json()
        assert other["conversation"]["id"] != conversation_id
        assert other["run"]["status"] == "awaiting_confirmation"
        second = start(conversation_id=conversation_id).raise_for_status().json()
        assert second["run"]["status"] == "succeeded"
        receipts = [step["payload"] for step in second["steps"] if step["kind"] == "observation"]
        assert [entry["capability"] for entry in receipts] == ["system.shell.exec.v1", "system.test.run.v1"]
        assert all(entry["receipt"]["ok"] is True for entry in receipts)
        assert "second-turn" in receipts[0]["receipt"]["result"]["stdout"]

        outside = start(conversation_id=conversation_id).raise_for_status().json()
        assert outside["run"]["status"] == "awaiting_confirmation"
        assert outside["pending_operation"]["auto_available"] is False
        assert outside["pending_operation"]["receipt"] is None

        new = start(conversation_id=conversation_id, new_conversation=True).raise_for_status().json()
        assert new["conversation"]["id"] != conversation_id
        assert new["run"]["status"] == "awaiting_confirmation"

        revoke_url = f"/v1/agent/conversations/{conversation_id}/revoke-approval"
        assert client.post(revoke_url, json={"actor": "other"}).status_code == 403
        client.post(revoke_url, json={"actor": "operator"}).raise_for_status()
        revoked = start(conversation_id=conversation_id).raise_for_status().json()
        assert revoked["conversation"]["approval_active"] is False
        assert revoked["run"]["status"] == "awaiting_confirmation"
        assert revoked["pending_operation"]["receipt"] is None
