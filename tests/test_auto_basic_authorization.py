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
            "actor": "test-operator", "background": True,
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
