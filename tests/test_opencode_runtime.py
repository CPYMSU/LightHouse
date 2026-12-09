from __future__ import annotations

from copy import deepcopy
import sqlite3
from threading import Event, RLock
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from lighthouse.agent_adapter import AgentRepositoryAdapter
from lighthouse.agent_store import InMemoryAgentStore
from lighthouse.models import Target, TargetKind, Workspace
from lighthouse.opencode_runtime import OpenCodeAgentRuntime


class Engine:
    provider_id = "lighthouse"
    model_id = "fixture"
    profile_id = "fixture-model-route"

    def __init__(self, state_root):
        self.state_root = state_root
        self.sessions = {}
        self.log = {}
        self.requests = {}
        self.submitted = []
        self.responses = []
        self.cancelled = []
        self.state = RLock()
        self.launch = Event()
        self.launch.set()
        self.prompt_error = False
        self.inbox = {}

    def client(self):
        assert self.launch.wait(3)
        return self

    def shutdown(self):
        pass

    def create_session(self, cwd, title, permissions, *, provider_id, model_id):
        assert provider_id == self.provider_id and model_id == self.model_id
        assert any(rule["action"] == "shell" and rule["effect"] == "ask" for rule in permissions)
        with self.state:
            session_id = f"ses_{len(self.sessions) + 1}"
            record = {"id": session_id, "location": {"directory": str(cwd)}}
            self.sessions[session_id] = record
            self.log[session_id] = []
            return record

    def session(self, session_id):
        return self.sessions[session_id]

    def prompt(self, session_id, text, *, message_id):
        with self.state:
            self.submitted.append((session_id, message_id, text))
            if self.prompt_error:
                self.inbox[session_id] = [{"id": message_id}]
                raise RuntimeError("fixture ambiguous prompt transport")
            self.log[session_id].append({"type": "user", "id": message_id})
            return {"id": message_id}

    def messages(self, session_id):
        with self.state:
            return deepcopy(self.log[session_id])

    def queued_messages(self, session_id):
        with self.state:
            return deepcopy(self.inbox.get(session_id, []))

    def cancel_queued_message(self, session_id, message_id):
        with self.state:
            self.inbox[session_id] = [item for item in self.inbox.get(session_id, []) if item["id"] != message_id]
            self.cancelled.append(message_id)

    def active_sessions(self):
        return {}

    def permissions(self, session_id):
        with self.state:
            return deepcopy(self.requests.get(session_id, []))

    def reply_permission(self, session_id, request_id, decision):
        with self.state:
            self.responses.append((session_id, request_id, decision))
            self.requests[session_id] = [item for item in self.requests[session_id] if item["id"] != request_id]

    def abort(self, session_id):
        with self.state:
            events = self.log[session_id]
            if events and events[-1]["type"] != "idle":
                events.append({"type": "idle", "outcome": "interrupted"})
                return True
            return False

    def record(self, session_id, *events):
        with self.state:
            self.log[session_id].extend(events)

    def request(self, session_id, request_id, action, resources, *, source=None):
        with self.state:
            self.requests[session_id] = [{
                "id": request_id, "sessionID": session_id, "action": action, "resources": resources, "source": source,
            }]


def runtime_for(engine, workspace, *, workspace_id="workspace"):
    repo = SimpleNamespace(
        get_workspace=lambda _: Workspace(workspace_id, "project", None, "local"),
        get_target=lambda _: Target("local", "local", TargetKind.SYSTEM, {
            "default_cwd": str(workspace), "allowed_roots": [str(workspace)],
        }),
    )
    repository = AgentRepositoryAdapter(InMemoryAgentStore(), repo)
    native = SimpleNamespace(repository=repository, kernel=SimpleNamespace(repository=repo))
    return OpenCodeAgentRuntime(native, engine, poll_interval=0.005, timeout=2)


def eventually(check):
    deadline = monotonic() + 2
    while monotonic() < deadline:
        value = check()
        if value:
            return value
        sleep(0.005)
    raise AssertionError("Timed out waiting for the engine adapter")


def wait_status(runtime, run_id, status):
    def find():
        snapshot = runtime.snapshot(run_id)
        return snapshot if snapshot["run"]["status"] == status else None

    return eventually(find)


def start(runtime, **kwargs):
    return runtime.start(task="Fixture task", workspace_id="workspace", actor="operator", **kwargs)


def final(text="Answer"):
    return (
        {"type": "assistant", "id": "msg_final", "finish": "stop", "time": {"completed": 1},
         "content": [{"type": "text", "text": text}]},
        {"type": "idle", "outcome": "succeeded"},
    )


def shell(message_id, tool_id, status, *, code=None):
    tool_state = {"status": status, "input": {"command": "python -m unittest -q", "workdir": "."}}
    if status == "completed":
        tool_state.update(metadata={"exit": code}, content=[{"type": "text", "text": "fixture output"}])
    return {
        "type": "assistant", "id": message_id, "content": [{
            "type": "tool", "name": "shell", "id": tool_id, "state": tool_state,
        }],
    }


def test_start_is_async_and_retains_session_until_new_conversation(tmp_path):
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, tmp_path)
    engine.launch.clear()
    first = start(runtime, max_steps=None)
    try:
        run_id = first["run"]["id"]
        assert runtime.snapshot(run_id)["run"]["status"] == "created"
        assert not engine.submitted
        engine.launch.set()
        wait_status(runtime, run_id, "running")
        session_id, _, sent = engine.submitted[0]
        assert sent.endswith("\n\nFixture task")
        engine.record(session_id, *final("First"))
        wait_status(runtime, run_id, "succeeded")

        conversation_id = first["conversation"]["id"]
        second = start(runtime, conversation_id=conversation_id)
        wait_status(runtime, second["run"]["id"], "running")
        assert engine.submitted[-1][0] == session_id
        assert runtime.advance(second["run"]["id"])["run"]["status"] == "running"
        assert len(engine.submitted) == 2
        engine.record(session_id, *final("Second"))
        verify = wait_status(runtime, second["run"]["id"], "succeeded")
        assert verify["run"]["final_message"] == "Second"

        third = start(runtime, conversation_id=conversation_id, new_conversation=True)
        wait_status(runtime, third["run"]["id"], "running")
        assert engine.submitted[-1][0] != session_id
        assert third["conversation"]["id"] != conversation_id
    finally:
        engine.launch.set()
        runtime.shutdown()


def test_actor_file_auto_and_shell_once_are_exact(tmp_path):
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, tmp_path)
    run_id = start(runtime)["run"]["id"]
    try:
        wait_status(runtime, run_id, "running")
        session_id = engine.submitted[0][0]
        engine.request(session_id, "per_first", "edit", ["sample.txt"])
        wait_status(runtime, run_id, "awaiting_confirmation")
        with pytest.raises(PermissionError):
            runtime.reply_permission(run_id, actor="other", request_id="per_first", decision="once")
        runtime.reply_permission(run_id, actor="operator", request_id="per_first", decision="auto")
        assert engine.responses[-1] == (session_id, "per_first", "once")
        engine.request(session_id, "per_same", "edit", ["sample.txt"])
        eventually(lambda: len(engine.responses) == 2)
        assert engine.responses[-1] == (session_id, "per_same", "once")

        engine.record(session_id, shell("msg_shell", "tool_shell", "running"))
        engine.request(
            session_id, "per_shell", "shell", ["python -m unittest -q"],
            source={"type": "tool", "messageID": "msg_shell", "id": "tool_shell"},
        )
        pending = wait_status(runtime, run_id, "awaiting_confirmation")["pending_operation"]
        assert pending["auto_available"] is False
        assert pending["operation"]["envelope"]["arguments"]["command"] == "python -m unittest -q"
        with pytest.raises(ValueError, match="exact file"):
            runtime.reply_permission(run_id, actor="operator", request_id="per_shell", decision="auto")
        runtime.reply_permission(run_id, actor="operator", request_id="per_shell", decision="once")
        assert engine.responses[-1] == (session_id, "per_shell", "once")
        with pytest.raises(ValueError, match="no longer pending"):
            runtime.reply_permission(run_id, actor="operator", request_id="per_shell", decision="once")

        engine.request(session_id, "per_escape", "edit", ["../elsewhere.txt"])
        eventually(lambda: len(engine.responses) == 4)
        assert engine.responses[-1] == (session_id, "per_escape", "reject")
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("repaired", [False, True])
def test_shell_completion_uses_exit_codes_despite_model_success_claim(tmp_path, repaired):
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, tmp_path)
    run_id = start(runtime)["run"]["id"]
    try:
        wait_status(runtime, run_id, "running")
        session_id = engine.submitted[0][0]
        engine.record(session_id, shell("msg_first", "tool_first", "completed", code=1))
        if repaired:
            engine.record(session_id, shell("msg_retry", "tool_retry", "completed", code=0))
        engine.record(session_id, *final("Tests succeeded"))
        snapshot = wait_status(runtime, run_id, "succeeded" if repaired else "completed_with_warning")
        assert [item["exit_code"] for item in snapshot["engine_tools"]] == ([1, 0] if repaired else [1])
    finally:
        runtime.shutdown()


def test_ambiguous_prompt_is_cancelled_in_inbox_and_never_resent(tmp_path):
    engine = Engine(tmp_path / "state")
    engine.prompt_error = True
    runtime = runtime_for(engine, tmp_path)
    try:
        run_id = start(runtime)["run"]["id"]
        wait_status(runtime, run_id, "failed")
        assert len(engine.submitted) == 1
        assert engine.cancelled == [engine.submitted[0][1]]
        assert runtime.advance(run_id)["run"]["status"] == "failed"
        assert len(engine.submitted) == 1
    finally:
        runtime.shutdown()


def test_interrupt_during_engine_startup_prevents_submission(tmp_path):
    engine = Engine(tmp_path / "state")
    engine.launch.clear()
    runtime = runtime_for(engine, tmp_path)
    run_id = start(runtime)["run"]["id"]
    try:
        runtime.interrupt(run_id, actor="operator")
        engine.launch.set()
        wait_status(runtime, run_id, "cancelled")
        assert not engine.submitted
    finally:
        engine.launch.set()
        runtime.shutdown()


def test_completed_snapshots_and_conversation_survive_runtime_replacement(tmp_path):
    engine = Engine(tmp_path / "state")
    original = runtime_for(engine, tmp_path)
    first = start(original)
    run_id = first["run"]["id"]
    wait_status(original, run_id, "running")
    session_id = engine.submitted[0][0]
    engine.record(session_id, *final("Durable answer"))
    wait_status(original, run_id, "succeeded")
    original.shutdown()

    new = runtime_for(engine, tmp_path, workspace_id="replacement")
    try:
        assert new.snapshot(run_id)["run"]["final_message"] == "Durable answer"
        assert len(engine.submitted) == 1
        with pytest.raises(PermissionError):
            new.start(task="Other", workspace_id="replacement", actor="other", conversation_id=first["conversation"]["id"])
        second = new.start(
            task="Next", workspace_id="replacement", actor="operator", conversation_id=first["conversation"]["id"],
        )
        wait_status(new, second["run"]["id"], "running")
        assert engine.submitted[-1][0] == session_id
    finally:
        new.shutdown()


def test_profile_change_starts_fresh_session_without_reusing_dialog(tmp_path):
    engine = Engine(tmp_path / "state")
    original = runtime_for(engine, tmp_path)
    first = start(original)
    run_id = first["run"]["id"]
    wait_status(original, run_id, "running")
    session_id = engine.submitted[0][0]
    engine.record(session_id, *final())
    wait_status(original, run_id, "succeeded")
    original.shutdown()

    engine.profile_id = "another-endpoint-same-model"
    new = runtime_for(engine, tmp_path)
    try:
        follow = start(new, conversation_id=first["conversation"]["id"])
        wait_status(new, follow["run"]["id"], "running")
        assert follow["conversation"]["id"] != first["conversation"]["id"]
        assert engine.submitted[-1][0] != session_id
    finally:
        new.shutdown()


def test_restart_recovers_a_journaled_turn_without_prompt_replay(tmp_path):
    engine = Engine(tmp_path / "state")
    original = runtime_for(engine, tmp_path)
    first = start(original)
    run_id = first["run"]["id"]
    wait_status(original, run_id, "running")
    session_id = engine.submitted[0][0]
    restored_engine = Engine(tmp_path / "new-state")
    restored_engine.state_root.mkdir()
    with sqlite3.connect(engine.state_root / "lighthouse-sessions.sqlite3") as old:
        with sqlite3.connect(restored_engine.state_root / "lighthouse-sessions.sqlite3") as new:
            old.backup(new)
    restored_engine.sessions = deepcopy(engine.sessions)
    restored_engine.log = deepcopy(engine.log)
    original.shutdown()

    restored = runtime_for(restored_engine, tmp_path)
    try:
        assert restored.snapshot(run_id)["run"]["status"] == "running"
        restored_engine.record(session_id, *final("Recovered"))
        snapshot = wait_status(restored, run_id, "succeeded")
        assert snapshot["run"]["final_message"] == "Recovered"
        assert not restored_engine.submitted
    finally:
        restored.shutdown()
