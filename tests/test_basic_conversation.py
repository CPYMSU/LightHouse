from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path, PurePosixPath

from fastapi.testclient import TestClient
import httpx

from lighthouse import bootstrap, server
from lighthouse.config import Settings
from lighthouse.models import ExecutionResult
from lighthouse.provider import AgentDecision


HEADERS = {"Authorization": "Bearer " + "x" * 32}
SETTINGS = Settings(database_url="", api_key="x" * 32)


def _post(client, route, payload):
    response = client.post(route, json=payload, headers=HEADERS)
    response.raise_for_status()
    return response.json()


def _workspace(client, root, *, name="project", desktop=False):
    platform = "windows" if root.drive else "linux"
    system = _post(client, "/v1/targets", {
        "name": name + "-system",
        "kind": "system",
        "config": {"platform": platform, "default_cwd": str(root)},
    })
    request = {"name": name, "system_target_id": system["id"]}
    if desktop:
        target = _post(client, "/v1/targets", {
            "name": name + "-desktop",
            "kind": "desktop",
            "config": {"platform": "windows" if root.drive else "macos", "default_cwd": str(root)},
        })
        request["desktop_target_id"] = target["id"]
    return _post(client, "/v1/workspaces", request)


def _use_model(monkeypatch, model):
    original = bootstrap.BasicAgentRuntime.__init__

    def use_model(self, repository, kernel, provider, settings):
        original(self, repository, kernel, model, settings)

    monkeypatch.setattr(bootstrap.BasicAgentRuntime, "__init__", use_model)


def test_basic_today_news_retrieves_and_cites_public_sources_without_confirmation(tmp_path, monkeypatch):
    source = "https://news.google.com/rss/articles/today-fixture"
    publication_time = format_datetime(datetime.now(timezone.utc), usegmt=True)

    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "news.google.com"
        assert request.url.params["hl"] == "zh-TW"
        return httpx.Response(200, text=(
            "<rss><channel><item><title>今日報導</title>"
            f"<link>{source}</link><pubDate>{publication_time}</pubDate>"
            "<source>測試新聞社</source></item></channel></rss>"
        ))

    class Model:
        def decide(self, *, system_prompt, state):
            assert "For today's news" in system_prompt
            observations = [step for step in state["steps"] if step["kind"] == "observation"]
            if not observations:
                return AgentDecision(
                    kind="tool", capability="research.news.search.v1", arguments={"edition": "zh-TW"},
                    reason="current public news",
                )
            receipt = observations[0]["payload"]["receipt"]
            assert receipt["ok"]
            [article] = receipt["result"]["results"]
            assert article["publisher"] == "測試新聞社"
            assert article["published_at"]
            return AgentDecision(kind="final", message=f"[今日報導]({article['url']})", reason="verified source")

    executor = bootstrap.ResearchExecutor
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(bootstrap, "ResearchExecutor", lambda: executor(http))
        _use_model(monkeypatch, Model())
        with TestClient(server.create_instance_app(SETTINGS)) as client:
            workspace = _workspace(client, tmp_path)
            result = _post(client, "/v1/agent/runs", {
                "workspace_id": workspace["id"], "actor": "operator", "task": "你可以幫我查一下今天的新聞嗎",
            })
    assert result["run"]["status"] == "succeeded", result["run"]["final_message"]
    assert result["pending_operation"] is None
    assert source in result["run"]["final_message"]


def test_basic_next_prompt_opens_the_file_from_its_once_approved_write(tmp_path, monkeypatch):
    desktop = tmp_path / "Redirected Desktop"
    desktop.mkdir()
    poem = desktop / "一首小詩.txt"
    opened = []
    monkeypatch.setattr(bootstrap, "local_desktop_path", lambda: desktop)

    class Desktop:
        def execute(self, capability, target, arguments):
            assert capability.tool_name == "desktop.file.open.v1"
            subject = Path(arguments["path"])
            assert subject.is_file()
            opened.append(subject)
            return ExecutionResult(ok=True, result={"subject": str(subject)})

    class Model:
        def decide(self, *, system_prompt, state):
            task = state["run"]["task"]
            if any(step["kind"] == "observation" for step in state["steps"]):
                return AgentDecision(kind="final", message="已完成。", reason="receipt")
            if task == "在桌面寫一首小詩":
                location = state["workspace"]["local_desktop"]
                assert location == {
                    "path": str(desktop), "within_system_roots": True, "within_desktop_roots": True,
                    "relative_to_system_cwd": desktop.name,
                }
                assert state["workspace"]["desktop_target_id"]
                return AgentDecision(
                    kind="tool", capability="system.file.write.v1",
                    arguments={
                        "path": (PurePosixPath(location["relative_to_system_cwd"]) / poem.name).as_posix(),
                        "content": "月落無聲。",
                    },
                    reason="requested file",
                )
            assert task == "打開一下這個文件"
            assert state["run"]["auto_confirm"] is False
            assert not state["run"]["auto_scope"]
            [earlier] = state["conversation"]["recent_turns"]
            assert earlier["task"] == "在桌面寫一首小詩"
            assert earlier["reply"] == "已完成。"
            [artifact] = earlier["verified_artifacts"]
            assert artifact["path"] == str(poem)
            return AgentDecision(
                kind="tool", capability="desktop.file.open.v1",
                arguments={"path": artifact["path"]}, reason="verified prior file path",
            )

    monkeypatch.setattr(bootstrap, "DesktopExecutor", Desktop)
    _use_model(monkeypatch, Model())
    with TestClient(server.create_instance_app(SETTINGS)) as client:
        workspace = _workspace(client, tmp_path, desktop=True)
        active = {"workspace_id": workspace["id"], "actor": "operator"}
        initial = _post(client, "/v1/agent/runs", {**active, "task": "在桌面寫一首小詩"})
        assert initial["run"]["status"] == "awaiting_confirmation"
        operation_id = initial["pending_operation"]["operation"]["id"]
        _post(client, f"/v1/operations/{operation_id}/confirm", {"actor": "operator"})
        turn = _post(client, f"/v1/agent/runs/{initial['run']['id']}/advance", {})
        assert turn["run"]["status"] == "succeeded"
        assert poem.read_text(encoding="utf-8") == "月落無聲。"
        result = _post(client, "/v1/agent/runs", {
            **active, "task": "打開一下這個文件", "conversation_id": turn["conversation"]["id"],
        })
        assert result["run"]["status"] == "succeeded"
        assert result["conversation"] == turn["conversation"]
        assert opened == [poem]


def test_basic_conversation_history_is_bounded_and_scoped(tmp_path, monkeypatch):
    states = []

    class Model:
        def decide(self, *, system_prompt, state):
            states.append(state)
            return AgentDecision(kind="final", message="Done", reason="test")

    _use_model(monkeypatch, Model())
    with TestClient(server.create_instance_app(SETTINGS)) as client:
        workspace = _post(client, "/v1/workspaces", {"name": "project"})
        active = {"workspace_id": workspace["id"], "actor": "operator"}
        first = _post(client, "/v1/agent/runs", {**active, "task": "first"})
        conversation_id = first["conversation"]["id"]
        request = {**active, "conversation_id": conversation_id}
        for index in range(1, 9):
            _post(client, "/v1/agent/runs", {**request, "task": f"Turn {index}"})
        turns = states[-1]["conversation"]["recent_turns"]
        assert [turn["task"] for turn in turns] == [f"Turn {index}" for index in range(2, 8)]

        other_workspace = _post(client, "/v1/workspaces", {"name": "other"})
        for changed in (
            {"actor": "different operator"},
            {"workspace_id": other_workspace["id"]},
            {"new_conversation": True},
        ):
            separate = _post(client, "/v1/agent/runs", {**request, **changed, "task": "separate"})
            assert separate["conversation"]["id"] != conversation_id
            assert "conversation" not in states[-1]

    with TestClient(server.create_instance_app(SETTINGS)) as restarted_client:
        restarted = _post(restarted_client, "/v1/workspaces", {"name": "project"})
        result = _post(restarted_client, "/v1/agent/runs", {
            **request, "workspace_id": restarted["id"], "task": "after restart",
        })
        assert result["conversation"]["id"] != conversation_id
        assert "conversation" not in states[-1]
