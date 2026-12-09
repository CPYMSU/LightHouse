from __future__ import annotations

from copy import deepcopy
import json
import os
import sqlite3
import subprocess
from threading import Event, RLock
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from lighthouse.agent_adapter import AgentRepositoryAdapter
from lighthouse.agent_store import InMemoryAgentStore
from lighthouse.models import Target, TargetKind, Workspace
from lighthouse.opencode_research import RESEARCH_MCP_ACTIONS
from lighthouse.opencode_runtime import OpenCodeAgentRuntime
from lighthouse.opencode_service import OpenCodeServiceError
from lighthouse.repository import InMemoryRepository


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
        self.permission_updates = []
        self.cancelled = []
        self.state = RLock()
        self.launch = Event()
        self.launch.set()
        self.launch_error = None
        self.prompt_error = False
        self.inbox = {}
        self.active = {}

    def client(self):
        assert self.launch.wait(3)
        if self.launch_error:
            raise self.launch_error
        return self

    def shutdown(self):
        pass

    def create_session(self, cwd, title, permissions, *, provider_id, model_id):
        assert provider_id == self.provider_id and model_id == self.model_id
        assert any(rule["action"] == "shell" and rule["effect"] == "ask" for rule in permissions)
        with self.state:
            session_id = f"ses_{len(self.sessions) + 1}"
            record = {"id": session_id, "location": {"directory": str(cwd)}, "permissions": list(permissions)}
            self.sessions[session_id] = record
            self.log[session_id] = []
            return record

    def session(self, session_id):
        return self.sessions[session_id]

    def update_session_permissions(self, session_id, permissions):
        self.permission_updates.append((session_id, permissions))
        self.sessions[session_id]["permissions"] = permissions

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
        return deepcopy(self.active)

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
    return runtime_for_repository(engine, repo)


def runtime_for_repository(engine, repo):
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


def copy_engine_state(engine, state_root):
    restarted = Engine(state_root)
    state_root.mkdir()
    with sqlite3.connect(engine.state_root / "lighthouse-sessions.sqlite3") as old:
        with sqlite3.connect(state_root / "lighthouse-sessions.sqlite3") as new:
            old.backup(new)
    restarted.sessions = deepcopy(engine.sessions)
    restarted.log = deepcopy(engine.log)
    return restarted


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


def test_distinct_workspaces_run_in_parallel_with_independent_permissions(tmp_path):
    engine = Engine(tmp_path / "state")
    repository = InMemoryRepository()
    roots = (tmp_path / "left", tmp_path / "right")
    workspaces = []
    for root in roots:
        root.mkdir()
        target = repository.create_target(name=root.name, kind=TargetKind.SYSTEM, config={
            "default_cwd": str(root), "allowed_roots": [str(root)],
        })
        workspaces.append(repository.create_workspace(
            name=root.name, data_target_id=None, system_target_id=target.id,
        ))
    runtime = runtime_for_repository(engine, repository)

    try:
        left, right = [
            runtime.start(task=workspace.name, workspace_id=workspace.id, actor="operator")
            for workspace in workspaces
        ]
        left_id, right_id = left["run"]["id"], right["run"]["id"]
        wait_status(runtime, left_id, "running")
        wait_status(runtime, right_id, "running")
        assert left["conversation"]["id"] != right["conversation"]["id"]
        sessions = {session["location"]["directory"]: session_id for session_id, session in engine.sessions.items()}
        left_session, right_session = [sessions[str(root.resolve())] for root in roots]
        assert left_session != right_session

        with pytest.raises(ValueError, match="already active in this workspace"):
            runtime.start(task="Overlapping task", workspace_id=workspaces[0].id, actor="operator")
        assert len(engine.submitted) == 2

        engine.request(left_session, "per_left", "edit", ["left.txt"])
        wait_status(runtime, left_id, "awaiting_confirmation")
        granted = runtime.reply_permission(left_id, actor="operator", request_id="per_left", decision="auto")
        assert granted["run"]["auto_scope"]["conversation_id"] == left["conversation"]["id"]
        assert runtime.snapshot(right_id)["pending_operation"] is None

        engine.request(right_session, "per_right", "edit", ["right.txt"])
        pending = wait_status(runtime, right_id, "awaiting_confirmation")
        assert not pending["run"]["auto_confirm"]
        assert pending["pending_operation"]["operation"]["id"] == "per_right"
        assert engine.responses == [(left_session, "per_left", "once")]
        runtime.reply_permission(right_id, actor="operator", request_id="per_right", decision="once")

        engine.record(left_session, *final("Left reply"))
        engine.record(right_session, *final("Right reply"))
        assert wait_status(runtime, left_id, "succeeded")["run"]["final_message"] == "Left reply"
        assert wait_status(runtime, right_id, "succeeded")["run"]["final_message"] == "Right reply"
    finally:
        runtime.shutdown()


def test_full_access_stays_with_actor_and_revalidates_each_file_and_shell(tmp_path):
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, tmp_path)
    run_id = start(runtime)["run"]["id"]
    try:
        wait_status(runtime, run_id, "running")
        session_id = engine.submitted[0][0]
        engine.request(session_id, "per_first", "edit", ["sample.txt"])
        pending = wait_status(runtime, run_id, "awaiting_confirmation")["pending_operation"]
        assert pending["auto_scope_kind"] == "conversation"
        assert str(tmp_path) in pending["auto_summary"]
        with pytest.raises(PermissionError):
            runtime.reply_permission(run_id, actor="other", request_id="per_first", decision="once")
        runtime.reply_permission(run_id, actor="operator", request_id="per_first", decision="auto")
        assert engine.responses[-1] == (session_id, "per_first", "once")
        engine.request(session_id, "per_second", "edit", ["docs/other.txt", "third.txt"])
        eventually(lambda: len(engine.responses) == 2)
        assert engine.responses[-1] == (session_id, "per_second", "once")

        engine.record(session_id, shell("msg_shell", "tool_shell", "running"))
        engine.request(
            session_id, "per_shell", "shell", ["python -m unittest -q"],
            source={"type": "tool", "messageID": "msg_shell", "id": "tool_shell"},
        )
        eventually(lambda: len(engine.responses) == 3)
        assert engine.responses[-1] == (session_id, "per_shell", "once")
        with pytest.raises(ValueError, match="no longer pending"):
            runtime.reply_permission(run_id, actor="operator", request_id="per_shell", decision="once")

        for count, resources in enumerate([["../elsewhere.txt"], ["notes/*.txt"], ["valid.txt", "../escape.txt"]], 4):
            request_id = f"per_escape_{count}"
            engine.request(session_id, request_id, "edit", resources)
            eventually(lambda: len(engine.responses) == count)
            assert engine.responses[-1] == (session_id, request_id, "reject")
        engine.request(session_id, "per_safe_again", "edit", ["safe.txt"])
        eventually(lambda: len(engine.responses) == 7)
        assert engine.responses[-1] == (session_id, "per_safe_again", "once")
    finally:
        runtime.shutdown()


def test_shell_can_grant_conversation_access_and_owner_can_revoke_it(tmp_path):
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, tmp_path)
    first = start(runtime)
    run_id = first["run"]["id"]
    conversation_id = first["conversation"]["id"]
    try:
        wait_status(runtime, run_id, "running")
        session_id = engine.submitted[0][0]
        engine.record(session_id, shell("msg_shell", "tool_shell", "running"))
        engine.request(
            session_id, "per_shell", "shell", ["python -m unittest -q"],
            source={"type": "tool", "messageID": "msg_shell", "id": "tool_shell"},
        )
        pending = wait_status(runtime, run_id, "awaiting_confirmation")["pending_operation"]
        assert pending["auto_available"] is True
        assert pending["auto_scope_kind"] == "conversation"
        assert "operating-system account" in pending["auto_summary"]
        assert pending["operation"]["envelope"]["arguments"]["command"] == "python -m unittest -q"
        approved = runtime.reply_permission(run_id, actor="operator", request_id="per_shell", decision="auto")
        assert approved["run"]["auto_scope"]["kind"] == "conversation"
        assert engine.responses == [(session_id, "per_shell", "once")]

        with pytest.raises(PermissionError):
            runtime.revoke_conversation_approval(conversation_id, actor="other")
        assert runtime.revoke_conversation_approval(conversation_id, actor="operator")["revoked"] is True
        assert runtime.snapshot(run_id)["run"]["auto_scope"] == {}
        engine.request(session_id, "per_edit", "edit", ["one.txt"])
        pending = wait_status(runtime, run_id, "awaiting_confirmation")["pending_operation"]
        assert pending["operation"]["id"] == "per_edit"
        assert engine.responses == [(session_id, "per_shell", "once")]
    finally:
        runtime.shutdown()


def test_revoke_delegates_a_native_conversation_and_allows_absent_grants(tmp_path):
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, tmp_path)
    delegated = []

    def revoke(conversation_id, *, actor):
        if conversation_id == "missing":
            raise KeyError(conversation_id)
        delegated.append((conversation_id, actor))

    runtime.native.revoke_conversation_approval = revoke
    try:
        runtime.revoke_conversation_approval("native", actor="operator")
        assert delegated == [("native", "operator")]
        assert runtime.revoke_conversation_approval("missing", actor="operator")["revoked"] is False
    finally:
        runtime.shutdown()


def test_full_access_rejects_a_redirect_even_when_its_target_is_in_the_workspace(tmp_path):
    workspace = tmp_path.resolve() / "project"
    real = workspace / "real"
    real.mkdir(parents=True)
    alias = workspace / "alias"
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(real)], check=True, capture_output=True,
        )
    else:
        alias.symlink_to(real, target_is_directory=True)
    engine = Engine(tmp_path / "state")
    runtime = runtime_for(engine, workspace)
    run_id = start(runtime)["run"]["id"]
    try:
        wait_status(runtime, run_id, "running")
        session_id = engine.submitted[0][0]
        engine.request(session_id, "per_real", "edit", ["real/first.txt"])
        wait_status(runtime, run_id, "awaiting_confirmation")
        runtime.reply_permission(run_id, actor="operator", request_id="per_real", decision="auto")
        engine.request(session_id, "per_redirect", "edit", ["alias/redirected.txt"])
        eventually(lambda: len(engine.responses) == 2)
        assert engine.responses[-1] == (session_id, "per_redirect", "reject")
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


@pytest.mark.parametrize(("error_text", "code", "stage", "reason", "message"), [
    (
        "The private OpenCode API or its configured model did not become ready.",
        "startup_timeout", "readiness", "startup_timeout", "did not become ready in time",
    ),
    (
        "The model service returned credential: fixture-secret",
        "startup_os_error", "process", "startup_os_error", "could not launch",
    ),
    (
        "local engine error at a private path: fixture-secret",
        "unknown-private-code", "service", "service_unavailable", "could not start",
    ),
])
def test_startup_failure_has_safe_persisted_stage(tmp_path, error_text, code, stage, reason, message):
    engine = Engine(tmp_path / "state")
    engine.launch_error = OpenCodeServiceError(error_text, code=code, stage="fixture-secret-stage")
    runtime = runtime_for(engine, tmp_path)
    run_id = start(runtime)["run"]["id"]
    try:
        snapshot = wait_status(runtime, run_id, "failed")
        assert message in snapshot["run"]["final_message"]
        assert "lh engine probe" in snapshot["run"]["final_message"]
        events = [item["payload"] for item in snapshot["steps"] if item["kind"] == "engine_startup"]
        assert events == [
            {"stage": "service", "status": "starting"},
            {"stage": stage, "status": "failed", "reason": reason, "message": snapshot["run"]["final_message"]},
        ]
        assert not engine.sessions
        assert not engine.submitted
        assert "fixture-secret" not in json.dumps(snapshot)
        assert "unknown-private-code" not in json.dumps(snapshot)
    finally:
        runtime.shutdown()

    restarted = runtime_for(engine, tmp_path)
    try:
        restored = restarted.snapshot(run_id)
        assert restored["run"]["final_message"] == snapshot["run"]["final_message"]
        assert [item["payload"] for item in restored["steps"] if item["kind"] == "engine_startup"] == events
    finally:
        restarted.shutdown()


@pytest.mark.parametrize(("code", "stage", "diagnostic"), [
    ("startup_os_error", "create_process", "Windows denied permission to start the OpenCode executable"),
    ("job_assignment_failed", "job_assign", "assigning Windows process supervision"),
])
def test_windows_startup_failure_identifies_step_and_safe_error_number(tmp_path, code, stage, diagnostic):
    engine = Engine(tmp_path / "state")
    engine.launch_error = OpenCodeServiceError(
        "private process path and token: fixture-secret",
        code=code, stage=stage, os_error=5, os_error_kind="WinError",
    )
    runtime = runtime_for(engine, tmp_path)
    try:
        snapshot = wait_status(runtime, start(runtime)["run"]["id"], "failed")
        failure = snapshot["steps"][-1]["payload"]
        assert failure["stage"] == stage
        assert failure["os_error"] == 5
        assert failure["os_error_kind"] == "WinError"
        assert f"{diagnostic} (WinError 5)" in snapshot["run"]["final_message"]
        assert "fixture-secret" not in json.dumps(snapshot)
    finally:
        runtime.shutdown()


def test_completed_snapshots_and_conversation_survive_runtime_replacement(tmp_path):
    engine = Engine(tmp_path / "state")
    original = runtime_for(engine, tmp_path)
    first = start(original)
    run_id = first["run"]["id"]
    wait_status(original, run_id, "running")
    session_id = engine.submitted[0][0]
    engine.request(session_id, "per_before_restart", "edit", ["before.txt"])
    wait_status(original, run_id, "awaiting_confirmation")
    original.reply_permission(run_id, actor="operator", request_id="per_before_restart", decision="auto")
    engine.record(session_id, *final("Durable answer"))
    wait_status(original, run_id, "succeeded")
    original.shutdown()
    # Existing sessions from earlier releases have no search actions.
    old_rules = [rule for rule in engine.sessions[session_id]["permissions"]
                 if rule["action"] not in RESEARCH_MCP_ACTIONS]
    engine.sessions[session_id]["permissions"] = old_rules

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
        assert engine.permission_updates == [(session_id, old_rules + [
            {"action": action, "resource": "*", "effect": "allow"} for action in RESEARCH_MCP_ACTIONS
        ])]
        engine.request(session_id, "per_after_restart", "edit", ["after.txt"])
        eventually(lambda: len(engine.responses) == 2)
        assert engine.responses[-1] == (session_id, "per_after_restart", "once")
        engine.record(session_id, *final("Continued"))
        wait_status(new, second["run"]["id"], "succeeded")
        third = new.start(
            task="New", workspace_id="replacement", actor="operator", conversation_id=first["conversation"]["id"],
            new_conversation=True,
        )
        third_id = third["run"]["id"]
        wait_status(new, third_id, "running")
        new_session = engine.submitted[-1][0]
        assert new_session != session_id
        engine.request(new_session, "per_new_conversation", "edit", ["before.txt"])
        wait_status(new, third_id, "awaiting_confirmation")
        assert len(engine.responses) == 2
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


def test_restart_recovers_a_journaled_turn_without_replaying_approved_requests(tmp_path):
    engine = Engine(tmp_path / "state")
    original = runtime_for(engine, tmp_path)
    first = start(original)
    run_id = first["run"]["id"]
    wait_status(original, run_id, "running")
    session_id = engine.submitted[0][0]
    engine.request(session_id, "per_before_crash", "edit", ["before.txt"])
    wait_status(original, run_id, "awaiting_confirmation")
    original.reply_permission(run_id, actor="operator", request_id="per_before_crash", decision="auto")
    restored_engine = copy_engine_state(engine, tmp_path / "new-state")
    restored_engine.requests[session_id] = [
        {"id": "per_before_crash", "sessionID": session_id, "action": "edit", "resources": ["before.txt"]},
        {"id": "per_after_crash", "sessionID": session_id, "action": "edit", "resources": ["after.txt"]},
    ]
    original.shutdown()

    restored = runtime_for(restored_engine, tmp_path)
    try:
        assert restored.snapshot(run_id)["run"]["status"] == "running"
        eventually(lambda: len(restored_engine.responses) == 1)
        assert restored_engine.responses == [(session_id, "per_after_crash", "once")]
        restored_engine.record(session_id, *final("Recovered"))
        snapshot = wait_status(restored, run_id, "succeeded")
        assert snapshot["run"]["final_message"] == "Recovered"
        assert not restored_engine.submitted
    finally:
        restored.shutdown()


@pytest.fixture
def orphaned_turn(tmp_path):
    engine = Engine(tmp_path / "before-restart")
    original = runtime_for(engine, tmp_path)
    try:
        first = start(original)
        run_id = first["run"]["id"]
        wait_status(original, run_id, "running")
        session_id, message_id, _ = engine.submitted[0]
        engine.request(session_id, "per_before_restart", "edit", ["before.txt"])
        wait_status(original, run_id, "awaiting_confirmation")
        original.reply_permission(run_id, actor="operator", request_id="per_before_restart", decision="auto")
        engine.record(session_id, {"type": "assistant", "content": [{"type": "text", "text": "Partial reply"}]})
        reopened = copy_engine_state(engine, tmp_path / "after-restart")
    finally:
        original.shutdown()
    return reopened, run_id, first["conversation"]["id"], session_id, message_id


def test_inactive_prior_turn_releases_workspace_and_keeps_history_without_replay(tmp_path, orphaned_turn):
    engine, run_id, conversation_id, session_id, message_id = orphaned_turn
    runtime = runtime_for(engine, tmp_path, workspace_id="replacement")
    try:
        follow = runtime.start(
            task="New task", workspace_id="replacement", actor="operator", conversation_id=conversation_id,
        )
        next_id = follow["run"]["id"]
        next_run = wait_status(runtime, next_id, "running")
        assert next_run["conversation"]["id"] != conversation_id
        assert not next_run["run"]["auto_confirm"]
        assert not next_run["run"]["auto_scope"]
        recovered = next(step for step in next_run["steps"] if step["kind"] == "engine_reconciled")
        assert recovered["payload"] == {"previous_run_id": run_id, "new_conversation": True}
        old = runtime.snapshot(run_id)
        assert old["conversation"]["id"] == conversation_id
        assert old["run"]["status"] == "cancelled"
        assert old["run"]["execution_status"] == "unknown"
        assert engine.log[session_id][0]["id"] == message_id
        assert engine.log[session_id][-1]["content"][0]["text"] == "Partial reply"
        assert engine.responses == []

        [(fresh, submitted_id, text)] = engine.submitted
        assert fresh != session_id
        assert submitted_id != message_id
        assert text.endswith("\n\nNew task")
        engine.record(fresh, *final("New reply"))
        assert wait_status(runtime, next_id, "succeeded")["run"]["final_message"] == "New reply"

        repeated = runtime.start(
            task="Use old conversation", workspace_id="replacement", actor="operator", conversation_id=conversation_id,
        )
        wait_status(runtime, repeated["run"]["id"], "running")
        assert engine.submitted[-1][0] != session_id
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("unresolved", ["active", "inbox", "permission", "tool", "model", "other actor"])
def test_unresolved_prior_turn_preserves_workspace_guard(tmp_path, orphaned_turn, unresolved):
    engine, run_id, conversation_id, session_id, message_id = orphaned_turn
    if unresolved == "active":
        engine.active = {session_id: {"type": "busy"}}
    elif unresolved == "inbox":
        engine.inbox[session_id] = [{"id": "msg_queued"}]
    elif unresolved == "permission":
        engine.request(session_id, "per_waiting", "edit", ["later.txt"])
    elif unresolved == "tool":
        engine.record(session_id, shell("msg_tool", "tool_running", "running"))
    elif unresolved == "model":
        engine.profile_id = "another-route"

    runtime = runtime_for(engine, tmp_path)
    try:
        actor = "other" if unresolved == "other actor" else "operator"
        blocked = runtime.start(task="Next task", workspace_id="workspace", actor=actor)
        finished = wait_status(runtime, blocked["run"]["id"], "failed")
        diagnostic = finished["run"]["final_message"]
        assert "unresolved" in diagnostic
        assert bool(run_id in diagnostic) == (actor == "operator")
        if unresolved == "model":
            assert "previous model profile" in diagnostic
        assert not engine.submitted
        assert not engine.responses
        with sqlite3.connect(engine.state_root / "lighthouse-sessions.sqlite3") as state:
            assert state.execute("SELECT run_id, session, message FROM inflight").fetchone() == (
                run_id, session_id, message_id,
            )
    finally:
        runtime.shutdown()


def test_verified_prior_idle_releases_workspace_for_another_actor(tmp_path, orphaned_turn):
    engine, _, _, session_id, _ = orphaned_turn
    engine.record(session_id, *final("Prior reply"))
    runtime = runtime_for(engine, tmp_path)
    try:
        follow = runtime.start(task="Next task", workspace_id="workspace", actor="other")
        wait_status(runtime, follow["run"]["id"], "running")
        [(new_session, _, _)] = engine.submitted
        assert new_session != session_id
    finally:
        runtime.shutdown()


def test_restart_releases_guard_written_before_a_first_submission(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "before-restart")
    original = runtime_for(engine, tmp_path)
    entered = Event()
    release = Event()

    def unsubmitted_prompt(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        raise RuntimeError("fixture stopped before sending to the engine")

    monkeypatch.setattr(engine, "prompt", unsubmitted_prompt)
    try:
        old = start(original)
        assert entered.wait(2)
        reopened = copy_engine_state(engine, tmp_path / "after-restart")
    finally:
        release.set()
        original.shutdown()
    runtime = runtime_for(reopened, tmp_path)
    try:
        follow = start(runtime, conversation_id=old["conversation"]["id"])
        wait_status(runtime, follow["run"]["id"], "running")
        prior = runtime.snapshot(old["run"]["id"])["run"]
        assert prior["status"] == "cancelled"
        assert prior["execution_status"] == "not_started"
        assert len(reopened.submitted) == 1
    finally:
        runtime.shutdown()


def test_inactive_prior_turn_in_current_runtime_stays_guarded(tmp_path, monkeypatch):
    engine = Engine(tmp_path / "state")
    monkeypatch.setattr(engine, "abort", lambda _: False)
    runtime = runtime_for(engine, tmp_path)
    runtime.timeout = 0.05
    try:
        old = start(runtime)
        old_id = old["run"]["id"]
        wait_status(runtime, old_id, "failed")
        blocked = start(runtime, conversation_id=old["conversation"]["id"])
        failure = wait_status(runtime, blocked["run"]["id"], "failed")["run"]["final_message"]
        assert f"/interrupt {old_id}" in failure
        assert len(engine.submitted) == 1
    finally:
        runtime.shutdown()
