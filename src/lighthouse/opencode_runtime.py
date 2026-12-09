from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from threading import Event, RLock, Thread
from time import monotonic, time_ns
from typing import Any
from uuid import uuid4

from .desktop_location import local_desktop_path
from .models import AgentRunStatus, KernelMode, TargetKind
from .work_intensity import resolve_intensity


_LIVE = {AgentRunStatus.CREATED, AgentRunStatus.RUNNING, AgentRunStatus.AWAITING_CONFIRMATION}
_FILE_ACTIONS = {"edit", "read"}
_TOOL_LIMIT = 256
_SESSION_PERMISSIONS = [
    {"action": "*", "resource": "*", "effect": "deny"},
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "grep", "resource": "*", "effect": "allow"},
    {"action": "glob", "resource": "*", "effect": "allow"},
    {"action": "edit", "resource": "*", "effect": "ask"},
    {"action": "shell", "resource": "*", "effect": "ask"},
]


@dataclass
class _Turn:
    run_id: str
    conversation_id: str
    actor: str
    workspace_key: str
    cwd: Path
    target_id: str
    profile_id: str
    wire_lock: RLock = field(default_factory=RLock)
    stop: Event = field(default_factory=Event)
    wake: Event = field(default_factory=Event)
    client: Any = None
    session_id: str = ""
    message_id: str = ""
    pending: dict[str, Any] | None = None
    scope: tuple[str, tuple[str, ...]] | None = None
    handled_permissions: set[str] = field(default_factory=set)
    pending_projection: tuple[str, float] | None = None
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    omitted_tools: bool = False
    thread: Thread | None = None


class OpenCodeAgentRuntime:
    """Run adapter for the supervised local OpenCode service."""

    supports_conversations = True

    def __init__(self, native_runtime, service, *, poll_interval: float = 0.25, timeout: float = 1800):
        self.native = native_runtime
        self.repository = native_runtime.repository
        self.kernel = native_runtime.kernel
        self.service = service
        self.poll_interval = poll_interval
        self.timeout = timeout
        self._lock = RLock()
        self._turns: dict[str, _Turn] = {}
        self._active: dict[Path, str] = {}
        self._stopping = False

    def _database(self) -> sqlite3.Connection:
        root = self.service.state_root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        connection = sqlite3.connect(root / "lighthouse-sessions.sqlite3")
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, "
                "actor TEXT NOT NULL, workspace TEXT NOT NULL, session TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS inflight (cwd TEXT PRIMARY KEY, "
                "run_id TEXT NOT NULL, session TEXT NOT NULL, message TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, "
                "cwd TEXT NOT NULL, workspace TEXT NOT NULL, target TEXT NOT NULL, session TEXT NOT NULL, message TEXT NOT NULL)"
            )
        except Exception:
            connection.close()
            raise
        return connection

    def _workspace(self, workspace_id: str) -> tuple[Path, str, str]:
        workspace = self.repository.get_workspace(workspace_id)
        if not workspace.system_target_id:
            raise ValueError("OpenCode requires a local System workspace.")
        target = self.kernel.repository.get_target(workspace.system_target_id)
        if not target.active or target.kind != TargetKind.SYSTEM or target.config.get("transport", "local") != "local":
            raise ValueError("OpenCode requires an active local System workspace.")
        default_cwd = target.config.get("default_cwd")
        try:
            cwd = Path(default_cwd).resolve(strict=True)
            roots = [Path(item).resolve(strict=True) for item in target.config.get("allowed_roots") or [default_cwd]]
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            raise ValueError("OpenCode workspace could not be resolved.") from exc
        if not cwd.is_dir() or not any(cwd.is_relative_to(root) for root in roots):
            raise ValueError("OpenCode workspace is outside the target's allowed roots.")
        workspace_key = "\n".join((workspace.name, target.name, os.path.normcase(str(cwd))))
        return cwd, workspace_key, target.id

    def _profile(self) -> str:
        # The supervisor identity excludes the provider key and changes with the route.
        return getattr(self.service, "profile_id", f"{self.service.provider_id}/{self.service.model_id}")

    def start(
        self,
        *,
        task: str,
        workspace_id: str,
        actor: str,
        mode: KernelMode = KernelMode.AUTO,
        max_steps: int | None = None,
        auto_confirm: bool = False,
        run_id: str | None = None,
        conversation_id: str | None = None,
        new_conversation: bool = False,
        work_intensity: str = "balanced",
    ) -> dict[str, Any]:
        mode = KernelMode(mode)
        if mode in {KernelMode.DATA, KernelMode.DESKTOP}:
            return self.native.start(
                task=task, workspace_id=workspace_id, actor=actor, mode=mode, max_steps=max_steps,
                auto_confirm=auto_confirm, run_id=run_id, conversation_id=conversation_id,
                new_conversation=new_conversation, work_intensity=work_intensity,
            )
        task = str(task or "").strip()
        actor = str(actor or "").strip()
        if not task or not actor:
            raise ValueError("agent task and actor are required")
        policy = resolve_intensity(work_intensity)
        if max_steps is None:
            max_steps = min(64, policy.initial_main_steps)
        if not 1 <= max_steps <= 64:
            raise ValueError("max_steps must be between 1 and 64")
        cwd, workspace_key, target_id = self._workspace(workspace_id)
        try:
            profile = self._profile()
        except RuntimeError:
            raise ValueError("Run lh login to configure the OpenCode model.") from None
        with self._lock:
            if self._stopping:
                raise ValueError("OpenCode is stopping.")
            if run_id:
                self._restore(run_id, expected_actor=actor)
                try:
                    previous = self.repository.get_agent_run(run_id)
                except KeyError:
                    pass
                else:
                    if previous.actor != actor or previous.workspace_id != workspace_id or previous.task != task:
                        raise PermissionError("run belongs to a different request")
                    return self.snapshot(run_id)
            if cwd in self._active:
                raise ValueError("An OpenCode run is already active in this workspace. Resume or interrupt that run.")
            selected_id = None if new_conversation else conversation_id
            with closing(self._database()) as connection:
                binding = connection.execute(
                    "SELECT actor, workspace, session FROM conversations WHERE id = ?", (selected_id,)
                ).fetchone()
            if selected_id and not binding:
                # The first prompt can be in flight before its session exists.
                for current in self._turns.values():
                    if current.conversation_id == selected_id and (
                        current.actor != actor or current.workspace_key != workspace_key
                    ):
                        raise PermissionError("conversation belongs to a different actor or workspace")
            if binding:
                bound_workspace, bound_profile = _unpack_binding(binding[1])
                if binding[0] != actor or bound_workspace != workspace_key:
                    raise PermissionError("conversation belongs to a different actor or workspace")
                if bound_profile != profile:
                    binding = None
            turn = _Turn(
                run_id or str(uuid4()), selected_id if binding else str(uuid4()),
                actor, workspace_key, cwd, target_id, profile,
                session_id=binding[2] if binding else "",
            )
            self.repository.create_agent_run(
                run_id=turn.run_id, task=task, workspace_id=workspace_id, actor=actor,
                mode=mode, max_steps=max_steps, auto_confirm=False,
            )
            self.repository.append_agent_step(turn.run_id, "run_created", {"engine": "opencode"})
            if policy.name != "balanced":
                self.repository.append_agent_step(
                    turn.run_id, "intensity_changed", {"from": "balanced", "to": policy.name},
                )
            self._turns[turn.run_id] = turn
            self._active[cwd] = turn.run_id
            turn.thread = Thread(target=self._run, args=(turn, task), name="lighthouse-opencode-turn", daemon=True)
            snapshot = self._checkpoint(turn)
            turn.thread.start()
            return snapshot

    def snapshot(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            turn = self._turns.get(run_id) or self._restore(run_id)
            if turn:
                return self._snapshot(turn)
        return self.native.snapshot(run_id)

    def _snapshot(self, turn: _Turn) -> dict[str, Any]:
        return {
            "run": self.repository.get_agent_run(turn.run_id).public_dict(),
            "steps": self.repository.list_agent_steps(turn.run_id),
            "pending_operation": turn.pending,
            "conversation": {"id": turn.conversation_id},
            "engine": "opencode",
            "engine_tools": list(turn.tools.values()),
            "engine_tools_truncated": turn.omitted_tools,
        }

    def _checkpoint(self, turn: _Turn) -> dict[str, Any]:
        snapshot = self._snapshot(turn)
        with closing(self._database()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (turn.run_id, json.dumps(snapshot), str(turn.cwd), _pack_binding(turn),
                 turn.target_id, turn.session_id, turn.message_id),
            )
        return snapshot

    def _restore(self, run_id: str, *, expected_actor: str | None = None) -> _Turn | None:
        if run_id in self._turns:
            return self._turns[run_id]
        with closing(self._database()) as connection:
            stored = connection.execute(
                "SELECT snapshot, cwd, workspace, target, session, message FROM runs WHERE id = ?", (run_id,),
            ).fetchone()
        if not stored:
            return None
        snapshot = json.loads(stored[0])
        saved = snapshot["run"]
        if expected_actor is not None and saved["actor"] != expected_actor:
            raise PermissionError("only the run actor may control this OpenCode run")
        workspace_key, profile = _unpack_binding(stored[2])
        turn = _Turn(
            run_id, snapshot["conversation"]["id"], saved["actor"], workspace_key,
            Path(stored[1]), stored[3], profile, session_id=stored[4], message_id=stored[5],
        )
        turn.tools = {item["id"]: item for item in snapshot["engine_tools"]}
        turn.omitted_tools = snapshot.get("engine_tools_truncated", False)
        # Approvals and Auto grants always require the current engine generation.
        status = AgentRunStatus(saved["status"])
        needs_recovery = status in _LIVE
        same_profile = self._same_profile(turn.profile_id)
        if needs_recovery and same_profile:
            status = AgentRunStatus.RUNNING if turn.message_id else AgentRunStatus.CANCELLED
        self.repository.create_agent_run(
            run_id=run_id, task=saved["task"], workspace_id=saved["workspace_id"], actor=saved["actor"],
            mode=KernelMode(saved["mode"]), max_steps=saved["max_steps"], auto_confirm=False,
        )
        self.repository.update_agent_run(
            run_id, status=status, final_message=saved["final_message"], execution_status=saved["execution_status"],
            response_status=saved["response_status"], goal_status=saved["goal_status"], warning=saved["warning"],
        )
        for step in snapshot["steps"]:
            self.repository.append_agent_step(run_id, step["kind"], step["payload"])
        self._turns[run_id] = turn
        if needs_recovery and not same_profile:
            self.repository.update_agent_run(
                run_id, status=AgentRunStatus.FAILED, response_status="completed",
                final_message="This run belongs to an earlier model profile. Select it to check the unfinished turn.",
            )
        elif needs_recovery and not turn.message_id:
            self.repository.update_agent_run(
                run_id, final_message="OpenCode stopped before this turn was submitted.", response_status="completed",
            )
            self._checkpoint(turn)
        elif needs_recovery and not self._stopping and turn.cwd not in self._active:
            self._active[turn.cwd] = run_id
            turn.thread = Thread(target=self._run, args=(turn, None), name="lighthouse-opencode-recovery", daemon=True)
            turn.thread.start()
        return turn

    def advance(self, run_id: str) -> dict[str, Any]:
        snapshot = self.snapshot(run_id)
        return snapshot if snapshot.get("engine") == "opencode" else self.native.advance(run_id)

    def provide_input(self, run_id: str, *, actor: str, message: str) -> dict[str, Any]:
        if self.snapshot(run_id).get("engine") != "opencode":
            return self.native.provide_input(run_id, actor=actor, message=message)
        self._owned_turn(run_id, actor)
        raise ValueError("Send your follow-up as a new turn in the current conversation.")

    def _owned_turn(self, run_id: str, actor: str) -> _Turn:
        with self._lock:
            turn = self._turns.get(run_id) or self._restore(run_id, expected_actor=actor)
            if turn is None:
                raise KeyError("OpenCode run not found")
            if turn.actor != actor:
                raise PermissionError("only the run actor may control this OpenCode run")
            return turn

    def _journal(self, turn: _Turn) -> None:
        with closing(self._database()) as connection, connection:
            connection.execute(
                "INSERT INTO inflight VALUES (?, ?, ?, ?)",
                (os.path.normcase(str(turn.cwd)), turn.run_id, turn.session_id, turn.message_id),
            )
            connection.execute(
                "UPDATE runs SET session = ?, message = ? WHERE id = ?",
                (turn.session_id, turn.message_id, turn.run_id),
            )

    def _clear_journal(self, cwd: Path, run_id: str) -> None:
        with closing(self._database()) as connection, connection:
            connection.execute(
                "DELETE FROM inflight WHERE cwd = ? AND run_id = ?", (os.path.normcase(str(cwd)), run_id),
            )

    def _settle_old_turn(self, turn: _Turn) -> bool:
        with closing(self._database()) as connection:
            old = connection.execute(
                "SELECT inflight.run_id, inflight.session, inflight.message, runs.workspace FROM inflight "
                "LEFT JOIN runs ON runs.id = inflight.run_id WHERE inflight.cwd = ?",
                (os.path.normcase(str(turn.cwd)),),
            ).fetchone()
        if not old:
            return True
        if _unpack_binding(old[3])[1] != turn.profile_id:
            return False
        previous = _turn_messages(turn.client.messages(old[1]), old[2])
        if previous and previous[-1].get("type") == "idle":
            self._clear_journal(turn.cwd, old[0])
            return True
        return False

    def _bind_session(self, turn: _Turn) -> None:
        session = turn.client.session(turn.session_id) if turn.session_id else turn.client.create_session(
            turn.cwd, "LightHouse", _SESSION_PERMISSIONS,
            provider_id=self.service.provider_id, model_id=self.service.model_id,
        )
        directory = (session.get("location") or {}).get("directory")
        session_id = session.get("id")
        if not isinstance(session_id, str) or not session_id or not isinstance(directory, str):
            raise ValueError("invalid OpenCode session")
        if turn.session_id and turn.session_id != session_id:
            raise ValueError("OpenCode session identity changed")
        if Path(directory).resolve(strict=True) != turn.cwd:
            raise ValueError("OpenCode session directory differs from the assigned workspace")
        if not turn.session_id:
            with closing(self._database()) as connection, connection:
                connection.execute(
                    "INSERT INTO conversations VALUES (?, ?, ?, ?)",
                    (turn.conversation_id, turn.actor, _pack_binding(turn), session_id),
                )
            turn.session_id = session_id

    def _run(self, turn: _Turn, task: str | None) -> None:
        journaled = task is None
        try:
            with turn.wire_lock:
                if turn.stop.is_set():
                    if not turn.message_id:
                        self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted.")
                    else:
                        turn.client = self.service.client()
                        self._abort(turn)
                        self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted. Check any actions that already started.")
                    return
                turn.client = self.service.client()
                if turn.stop.is_set() and task is not None:
                    self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted before submission.")
                    return
                if task is not None and not self._settle_old_turn(turn):
                    self._finish(
                        turn, AgentRunStatus.FAILED,
                        "An earlier OpenCode action in this workspace is unresolved. Check its outcome before starting another run.",
                    )
                    return
                self._bind_session(turn)
                if task is not None:
                    if turn.stop.is_set():
                        self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted before submission.")
                        return
                    # Match the upstream ascending timestamp prefix used by message listing.
                    timestamp = ((time_ns() // 1_000_000) << 12) & ((1 << 48) - 1)
                    turn.message_id = f"msg_{timestamp:012x}{uuid4().hex[:14]}"
                    self._journal(turn)
                    journaled = True
                    if turn.stop.is_set():
                        self._clear_journal(turn.cwd, turn.run_id)
                        self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted before submission.")
                        return
                    submitted = turn.client.prompt(
                        turn.session_id, _prompt_for(turn.cwd, task), message_id=turn.message_id,
                    )
                    if submitted.get("id") != turn.message_id:
                        raise ValueError("OpenCode did not acknowledge the submitted message identity")
                with self._lock:
                    self.repository.update_agent_run(turn.run_id, status=AgentRunStatus.RUNNING)
                    self._checkpoint(turn)
            deadline = monotonic() + self.timeout
            while not turn.stop.is_set() and monotonic() < deadline:
                try:
                    if self._poll(turn):
                        return
                except (ValueError, OSError):
                    raise
                except Exception:
                    # Read-only polls may recover from transient HTTP trouble.
                    turn.wake.wait(self.poll_interval)
                turn.wake.wait(self.poll_interval)
                turn.wake.clear()
            with turn.wire_lock:
                if self.repository.get_agent_run(turn.run_id).status not in _LIVE:
                    return
                self._abort(turn)
            if turn.stop.is_set():
                self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted. Check any actions that already started.")
            else:
                self._finish(turn, AgentRunStatus.FAILED, "OpenCode did not finish in time. Check any actions that already started.")
        except Exception:
            if journaled:
                self._abort(turn)
                self._finish(
                    turn, AgentRunStatus.FAILED,
                    "OpenCode could not verify the submitted turn. Check the workspace before retrying.",
                )
            else:
                self._finish(
                    turn, AgentRunStatus.FAILED,
                    "OpenCode could not start this run. Check the engine, model settings and workspace.",
                )
        finally:
            with self._lock:
                self._release(turn)

    def _release(self, turn: _Turn) -> None:
        if self._active.get(turn.cwd) == turn.run_id:
            self._active.pop(turn.cwd)

    def _poll(self, turn: _Turn) -> bool:
        pending = turn.client.permissions(turn.session_id)
        messages = _turn_messages(turn.client.messages(turn.session_id), turn.message_id)
        with self._lock:
            if self.repository.get_agent_run(turn.run_id).status not in _LIVE:
                return True
            if turn.stop.is_set():
                return False
            self._project_tools(turn, messages)
            if messages and messages[-1].get("type") == "idle":
                self._clear_journal(turn.cwd, turn.run_id)
                self._finish_from_messages(turn, messages)
                return True
        if messages:
            self._sync_permission(turn, pending, messages)
        return False

    def _sync_permission(
        self, turn: _Turn, pending: list[dict[str, Any]], messages: list[dict[str, Any]],
    ) -> None:
        with turn.wire_lock, self._lock:
            if turn.stop.is_set():
                return
            request = next((item for item in pending if item.get("id") not in turn.handled_permissions), None)
            if request is None:
                turn.pending_projection = None
                if turn.pending:
                    turn.pending = None
                    self.repository.update_agent_run(
                        turn.run_id, status=AgentRunStatus.RUNNING, pending_operation_id=None,
                    )
                    self._checkpoint(turn)
                return
            permission_id = request.get("id")
            action = request.get("action")
            resources = request.get("resources")
            if not isinstance(permission_id, str) or not permission_id or not isinstance(action, str):
                raise ValueError("malformed OpenCode permission")
            if request.get("sessionID", turn.session_id) != turn.session_id:
                raise ValueError("OpenCode permission is for another session")
            scope = _file_scope(turn.cwd, action, resources)
            shell = _shell_request(turn.cwd, request, messages)
            if action == "shell" and shell is None and _has_tool_source(request):
                part = _tool_source(request, messages)
                if part is None or (part.get("state") or {}).get("status") == "streaming":
                    # The request may arrive just before its tool invocation is projected.
                    if not turn.pending_projection or turn.pending_projection[0] != permission_id:
                        turn.pending_projection = (permission_id, monotonic())
                    if monotonic() - turn.pending_projection[1] < 3:
                        return
            if scope is None and shell is None:
                decision = "reject"
            elif scope is not None and turn.scope == scope:
                decision = "once"
            else:
                if turn.scope is not None:
                    turn.scope = None
                    self.repository.update_agent_run(turn.run_id, auto_confirm=False, auto_scope={})
                turn.pending = {
                    "engine": "opencode",
                    "auto_available": scope is not None,
                    "operation": {
                        "id": permission_id, "capability": f"opencode.{action}", "kernel": "system",
                        "target_id": turn.target_id, "status": "awaiting_confirmation",
                        "envelope": {"arguments": {
                            "action": action, "resources": list(resources),
                            **(shell or {}),
                        }},
                    },
                }
                self.repository.update_agent_run(
                    turn.run_id, status=AgentRunStatus.AWAITING_CONFIRMATION, pending_operation_id=permission_id,
                )
                self._checkpoint(turn)
                return
        self._reply(turn, permission_id, decision, None, automatic=True)

    def authorize_auto(self, run_id: str, *, actor: str) -> dict[str, Any]:
        if self.snapshot(run_id).get("engine") != "opencode":
            return self.native.authorize_auto(run_id, actor=actor)
        turn = self._owned_turn(run_id, actor)
        with self._lock:
            request_id = (turn.pending or {}).get("operation", {}).get("id")
        if not request_id:
            raise ValueError("OpenCode run has no pending permission")
        return self.reply_permission(run_id, actor=actor, request_id=request_id, decision="auto")

    def reply_permission(self, run_id: str, *, actor: str, request_id: str, decision: str) -> dict[str, Any]:
        turn = self._owned_turn(run_id, actor)
        if decision not in {"once", "auto", "reject"}:
            raise ValueError("Choose once, auto or reject.")
        with turn.wire_lock:
            with self._lock:
                current = (turn.pending or {}).get("operation", {})
                if turn.stop.is_set() or current.get("id") != request_id or request_id in turn.handled_permissions:
                    raise ValueError("This OpenCode permission is no longer pending.")
                arguments = current["envelope"]["arguments"]
                scope = _file_scope(turn.cwd, arguments["action"], arguments["resources"])
                if decision == "auto" and scope is None:
                    raise ValueError("Auto requires an exact file action within the workspace.")
                if scope is None and decision != "reject" and "command" not in arguments:
                    raise ValueError("This action is outside the authorized workspace.")
            # Explicit approval is for exactly the request displayed in the terminal.
            live = next((item for item in turn.client.permissions(turn.session_id) if item.get("id") == request_id), None)
            if not live or live.get("action") != arguments["action"] or live.get("resources") != arguments["resources"]:
                raise ValueError("This OpenCode permission has changed or is no longer pending.")
            if "command" in arguments:
                messages = _turn_messages(turn.client.messages(turn.session_id), turn.message_id)
                shell = _shell_request(turn.cwd, live, messages)
                if shell is None or any(arguments[key] != value for key, value in shell.items()):
                    raise ValueError("This OpenCode command has changed or is no longer pending.")
            self._reply(turn, request_id, decision, scope)
        return self.snapshot(run_id)

    def _reply(
        self, turn: _Turn, permission_id: str, decision: str,
        scope: tuple[str, tuple[str, ...]] | None, *, automatic: bool = False,
    ) -> None:
        with turn.wire_lock:
            if turn.stop.is_set() or permission_id in turn.handled_permissions:
                return
            turn.handled_permissions.add(permission_id)
            try:
                turn.client.reply_permission(
                    turn.session_id, permission_id, "reject" if decision == "reject" else "once",
                )
            except Exception:
                turn.stop.set()
                self._abort(turn)
                self._finish(
                    turn, AgentRunStatus.FAILED,
                    "OpenCode could not verify the permission reply. Check the workspace before retrying.",
                )
                return
            with self._lock:
                turn.pending = None
                if decision == "auto":
                    turn.scope = scope
                if decision == "reject":
                    turn.scope = None
                self.repository.update_agent_run(
                    turn.run_id, status=AgentRunStatus.RUNNING, pending_operation_id=None,
                    auto_confirm=bool(turn.scope),
                    auto_scope={"action": turn.scope[0], "resources": list(turn.scope[1])} if turn.scope else {},
                )
                self.repository.append_agent_step(
                    turn.run_id, "engine_permission",
                    {"request_id": permission_id, "decision": decision, "automatic": automatic},
                )
                self._checkpoint(turn)
                turn.wake.set()

    def interrupt(self, run_id: str, *, actor: str) -> dict[str, Any]:
        turn = self._owned_turn(run_id, actor)
        if not self._same_profile(turn.profile_id):
            raise ValueError("Select this run's previous model profile to interrupt it.")
        with self._lock:
            if self.repository.get_agent_run(run_id).status in _LIVE:
                turn.stop.set()
                turn.wake.set()
            elif turn.message_id and turn.cwd not in self._active:
                with closing(self._database()) as connection:
                    fenced = connection.execute(
                        "SELECT 1 FROM inflight WHERE run_id = ?", (run_id,),
                    ).fetchone()
                if fenced:
                    self._active[turn.cwd] = run_id
                    turn.thread = Thread(target=self._reconcile_interrupt, args=(turn,), daemon=True)
                    turn.thread.start()
        return self.snapshot(run_id)

    def _reconcile_interrupt(self, turn: _Turn) -> None:
        try:
            turn.client = self.service.client()
            if self._abort(turn):
                with self._lock:
                    self.repository.append_agent_step(
                        turn.run_id, "engine_reconciled", {"interruption_verified": True},
                    )
                    self._checkpoint(turn)
        except Exception:
            # The original outcome stays visible and the unresolved workspace remains fenced.
            pass
        finally:
            with self._lock:
                self._release(turn)

    def _same_profile(self, expected: str) -> bool:
        try:
            return self._profile() == expected
        except RuntimeError:
            return False

    def _abort(self, turn: _Turn) -> bool:
        with turn.wire_lock:
            if not turn.client or not turn.message_id:
                return False
            try:
                inbox = turn.client.queued_messages(turn.session_id)
                queued = any(item.get("id") == turn.message_id for item in inbox)
                if queued:
                    turn.client.cancel_queued_message(turn.session_id, turn.message_id)
                turn.client.abort(turn.session_id)
                messages = _turn_messages(turn.client.messages(turn.session_id), turn.message_id)
                settled = bool(messages and messages[-1].get("type") == "idle")
                if queued and not messages:
                    inbox = turn.client.queued_messages(turn.session_id)
                    settled = (
                        not any(item.get("id") == turn.message_id for item in inbox)
                        and turn.session_id not in turn.client.active_sessions()
                    )
                if settled:
                    self._clear_journal(turn.cwd, turn.run_id)
                return settled
            except Exception:
                # Only an explicit terminal record permits another run in this workspace.
                return False

    def shutdown(self) -> None:
        with self._lock:
            self._stopping = True
            threads = []
            for turn in self._turns.values():
                if turn.thread and turn.thread.is_alive():
                    turn.stop.set()
                    turn.wake.set()
                    threads.append(turn.thread)
        deadline = monotonic() + 3.0
        for thread in threads:
            thread.join(max(0.0, deadline - monotonic()))
        self.service.shutdown()

    def _project_tools(self, turn: _Turn, messages: list[dict[str, Any]]) -> None:
        for message in messages:
            if message.get("type") != "assistant":
                continue
            for item in message.get("content", ()):
                if item.get("type") != "tool" or not item.get("id"):
                    continue
                state = item.get("state") or {}
                status = state.get("status")
                evidence: dict[str, Any] = {"id": item["id"], "tool": item.get("name"), "status": status}
                arguments = state.get("input")
                if not isinstance(arguments, Mapping):
                    arguments = {}
                if item.get("name") == "shell" and isinstance(arguments.get("command"), str):
                    workdir = _shell_directory(turn.cwd, arguments.get("workdir"))
                    if workdir is not None:
                        identity = json.dumps([arguments["command"], os.path.normcase(str(workdir))], ensure_ascii=False)
                        evidence["execution_group"] = sha256(identity.encode("utf-8")).hexdigest()
                    metadata = state.get("metadata") or {}
                    if status == "completed":
                        code = metadata.get("exit")
                        evidence["exit_code"] = code if type(code) is int else None
                        if metadata.get("status") == "running":
                            evidence["status"] = "running"
                if status == "completed" and state.get("content"):
                    # Preserve the tool outcome without redistributing arbitrary file contents.
                    evidence["output_types"] = [part.get("type") for part in state["content"][:10]]
                    path = arguments.get("path") or arguments.get("filePath")
                    scope = _file_scope(turn.cwd, "read", [path])
                    if scope:
                        evidence["path"] = scope[1][0]
                if item["id"] not in turn.tools and len(turn.tools) >= _TOOL_LIMIT:
                    turn.omitted_tools = True
                    continue
                if turn.tools.get(item["id"]) != evidence:
                    turn.tools[item["id"]] = evidence
                    self.repository.append_agent_step(turn.run_id, "engine_tool", evidence)

    def _finish_from_messages(self, turn: _Turn, messages: list[dict[str, Any]]) -> None:
        outcome = messages[-1].get("outcome")
        if outcome == "interrupted":
            self._finish(turn, AgentRunStatus.CANCELLED, "OpenCode run interrupted.")
            return
        if outcome != "succeeded":
            self._finish(turn, AgentRunStatus.FAILED, "OpenCode reported that the turn failed.")
            return
        assistants = [item for item in messages if item.get("type") == "assistant"]
        final = assistants[-1] if assistants else {}
        reply = "\n\n".join(
            item["text"].strip() for item in final.get("content", ())
            if item.get("type") == "text" and isinstance(item.get("text"), str) and item["text"].strip()
        )[:32000]
        complete = bool(
            reply and final.get("finish") == "stop" and not final.get("error")
            and (final.get("time") or {}).get("completed")
        )
        tool_results = list(turn.tools.values())
        latest = {tool.get("execution_group", tool["id"]): tool for tool in tool_results}
        verified = all(
            tool.get("status") == "completed" and tool.get("output_types")
            and (tool.get("tool") != "shell" or tool.get("exit_code") == 0)
            for tool in latest.values()
        )
        if not complete or not verified or turn.omitted_tools:
            self._finish(
                turn, AgentRunStatus.COMPLETED_WITH_WARNING, reply or "OpenCode stopped without a verified final answer.",
                warning="OpenCode did not verify every tool outcome or the final answer.",
            )
        else:
            self._finish(
                turn, AgentRunStatus.SUCCEEDED, reply,
                execution_status="succeeded" if tool_results else "not_needed", goal_status="completed",
            )

    def _finish(
        self, turn: _Turn, status: AgentRunStatus, message: str, *, execution_status: str = "unknown",
        goal_status: str = "unknown", warning: str | None = None,
    ) -> None:
        with self._lock:
            if self.repository.get_agent_run(turn.run_id).status not in _LIVE:
                return
            turn.pending = None
            turn.scope = None
            self.repository.update_agent_run(
                turn.run_id, status=status, pending_operation_id=None, final_message=message,
                execution_status=execution_status, response_status="completed", goal_status=goal_status,
                warning=warning, auto_confirm=False, auto_scope={},
            )
            self._checkpoint(turn)
            self._release(turn)


def _turn_messages(messages: list[dict[str, Any]], message_id: str) -> list[dict[str, Any]]:
    current: list[dict[str, Any]] = []
    seen = False
    for item in messages:
        if item.get("type") == "user":
            if seen:
                break
            seen = item.get("id") == message_id
            if seen:
                current.append(item)
        elif seen:
            current.append(item)
            if item.get("type") == "idle":
                break
    return current


def _pack_binding(turn: _Turn) -> str:
    return json.dumps([turn.workspace_key, turn.profile_id], ensure_ascii=False)


def _unpack_binding(binding: str | None) -> tuple[str, str]:
    if not binding:
        return "", ""
    try:
        workspace, profile = json.loads(binding)
    except ValueError:
        return binding, ""
    return workspace, profile


def _shell_request(cwd: Path, request: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, str] | None:
    resources = request.get("resources")
    if request.get("action") != "shell" or not isinstance(resources, list) or not 1 <= len(resources) <= 16:
        return None
    if not all(_visible_command(item) for item in resources):
        return None
    part = _tool_source(request, messages)
    if not part or part.get("name") != "shell":
        return None
    arguments = (part.get("state") or {}).get("input")
    if not isinstance(arguments, Mapping) or arguments.get("background"):
        return None
    command = arguments.get("command")
    if not _visible_command(command):
        return None
    workdir = _shell_directory(cwd, arguments.get("workdir"))
    if workdir is None:
        return None
    return {"command": command, "workdir": str(workdir)}


def _shell_directory(cwd: Path, requested: object) -> Path | None:
    if requested is not None and not isinstance(requested, str):
        return None
    try:
        workdir = (cwd / (requested or ".")).resolve(strict=True)
    except (TypeError, OSError, RuntimeError, ValueError):
        return None
    if not workdir.is_dir() or not workdir.is_relative_to(cwd):
        return None
    return workdir


def _tool_source(request: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not _has_tool_source(request):
        return None
    source = request["source"]
    for message in messages:
        if message.get("type") != "assistant" or message.get("id") != source["messageID"]:
            continue
        for part in message.get("content", ()):
            if part.get("type") == "tool" and part.get("id") == source["id"]:
                return part
    return None


def _has_tool_source(request: dict[str, Any]) -> bool:
    source = request.get("source")
    return (
        isinstance(source, Mapping) and source.get("type") == "tool"
        and bool(source.get("id")) and bool(source.get("messageID"))
    )


def _visible_command(command: object) -> bool:
    return isinstance(command, str) and 0 < len(command) <= 2048 and command.isprintable() and bool(command.strip())


def _prompt_for(cwd: Path, task: str) -> str:
    context = (
        "Work in the current LightHouse workspace. For code changes, inspect relevant files, run focused checks "
        "when practical, and fix and rerun a failing check when the failure is within scope. "
        "Use a foreground shell with a short timeout. Report the checks you ran and their observed outcomes. "
        "When you need an answer from the user, ask in your final reply so the next turn can continue."
    )
    desktop = local_desktop_path()
    if desktop is not None:
        if desktop.is_relative_to(cwd):
            relative = desktop.relative_to(cwd).as_posix()
            context += f" The current user's verified Desktop is at workspace-relative path {json.dumps(relative, ensure_ascii=False)}."
        else:
            context += " If the user wants to work on the Desktop, ask them to switch to it with /init desktop."
    return f"<lighthouse-runtime>\n{context}\n</lighthouse-runtime>\n\n{task}"


def _file_scope(cwd: Path, action: str, resources: object) -> tuple[str, tuple[str, ...]] | None:
    if action not in _FILE_ACTIONS or not isinstance(resources, list) or not 1 <= len(resources) <= 64:
        return None
    paths = []
    for resource in resources:
        if (
            not isinstance(resource, str) or not resource.strip() or len(resource) > 2048
            or not resource.isprintable() or any(char in resource for char in "*?[]")
        ):
            return None
        try:
            path = Path(resource)
            if ":" in str(path.relative_to(path.anchor) if path.anchor else path):
                return None
            destination = (cwd / path).resolve()
            if destination == cwd or not destination.is_relative_to(cwd) or destination.is_dir():
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        paths.append(destination.relative_to(cwd).as_posix())
    return action, tuple(sorted(set(paths)))
