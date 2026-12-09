"""Embedded control-plane storage. No external server or SQL driver required."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from .agent_store import _UNSET
from .models import (
    AgentRunStatus, AgentRunView, KernelMode, OperationStatus, OperationView,
    Target, TargetKind, Workspace, canonical_json, digest_json, utc_now,
)
from .repository import Repository, _request_hash


_SCHEMA = """
CREATE TABLE IF NOT EXISTS lh_targets (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lh_workspaces (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lh_operations (
    id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE,
    status TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lh_receipts (
    operation_id TEXT PRIMARY KEY REFERENCES lh_operations(id), payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lh_events (
    id INTEGER PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES lh_operations(id), payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lh_events_operation ON lh_events(operation_id,id);
CREATE TABLE IF NOT EXISTS lh_runs (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lh_steps (
    run_id TEXT NOT NULL REFERENCES lh_runs(id), sequence INTEGER NOT NULL,
    payload TEXT NOT NULL, PRIMARY KEY(run_id,sequence)
);
CREATE TABLE IF NOT EXISTS lh_conversations (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, workspace_id TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lh_conversation_runs (
    sequence INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE,
    conversation_id TEXT NOT NULL REFERENCES lh_conversations(id)
);
CREATE INDEX IF NOT EXISTS lh_conversation_run_order ON lh_conversation_runs(conversation_id,sequence);
CREATE INDEX IF NOT EXISTS lh_conversation_owner ON lh_conversations(actor,workspace_id);
"""


def _decode(row: sqlite3.Row | None, label: str) -> dict[str, Any]:
    if row is None:
        raise KeyError(f"{label} not found")
    return json.loads(row["payload"])


def _dated(value: dict[str, Any]) -> dict[str, Any]:
    return {**value, "created_at": datetime.fromisoformat(value["created_at"]),
            "updated_at": datetime.fromisoformat(value["updated_at"])}


def _target(value: dict[str, Any]) -> Target:
    return Target(**{**value, "kind": TargetKind(value["kind"])})


def _operation(value: dict[str, Any]) -> OperationView:
    return OperationView(**{**_dated(value), "kernel": KernelMode(value["kernel"]),
                            "status": OperationStatus(value["status"])})


def _run(value: dict[str, Any]) -> AgentRunView:
    return AgentRunView(**{**_dated(value), "mode": KernelMode(value["mode"]),
                           "status": AgentRunStatus(value["status"])})


class SQLiteDatabase:
    """Short transactions with WAL and cross-process writer serialization.

    Never hold a write transaction while invoking a model or external executor.
    An unknown external effect is not made safe to replay by a DB transaction.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Avoid creating an initially world-readable file on POSIX.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise sqlite3.DatabaseError("Local database schema is newer than this LightHouse version")
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nPRAGMA user_version=1;\nCOMMIT;")

    @contextmanager
    def connect(self, *, write: bool = False):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def backup(self, destination: str | Path) -> Path:
        """Consistent online backup; never overwrite an existing file."""
        target = Path(destination).expanduser().resolve()
        if target == self.path:
            raise ValueError("backup must be a separate file")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with self.connect() as source:
                dest = sqlite3.connect(target)
                try:
                    source.backup(dest)
                finally:
                    dest.close()
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        return target


class SQLiteRepository(Repository):
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    def create_target(self, *, name, kind, config):
        target = Target(id=str(uuid4()), name=name, kind=TargetKind(kind), config=dict(config))
        with self.database.connect(write=True) as conn:
            try:
                conn.execute("INSERT INTO lh_targets VALUES (?,?,?)", (target.id, name, canonical_json(asdict(target))))
            except sqlite3.IntegrityError as exc:
                raise ValueError("target name already exists") from exc
        return target

    def list_targets(self):
        with self.database.connect() as conn:
            return [_target(_decode(row, "target")) for row in conn.execute("SELECT payload FROM lh_targets ORDER BY name")]

    def get_target(self, target_id):
        with self.database.connect() as conn:
            return self._get_target(conn, target_id)

    @staticmethod
    def _get_target(conn, target_id):
        return _target(_decode(conn.execute("SELECT payload FROM lh_targets WHERE id=?", (target_id,)).fetchone(), "target"))

    def create_workspace(self, *, name, data_target_id=None, system_target_id=None, desktop_target_id=None):
        with self.database.connect(write=True) as conn:
            for target_id, kind in ((data_target_id, TargetKind.DATA), (system_target_id, TargetKind.SYSTEM),
                                    (desktop_target_id, TargetKind.DESKTOP)):
                if target_id is not None and self._get_target(conn, target_id).kind != kind:
                    raise ValueError(f"workspace {kind.value} target has the wrong kind")
            ws = Workspace(id=str(uuid4()), name=name, data_target_id=data_target_id,
                           system_target_id=system_target_id, desktop_target_id=desktop_target_id)
            try:
                conn.execute("INSERT INTO lh_workspaces VALUES (?,?,?)", (ws.id, name, canonical_json(asdict(ws))))
            except sqlite3.IntegrityError as exc:
                raise ValueError("workspace name already exists") from exc
            return ws

    def list_workspaces(self):
        with self.database.connect() as conn:
            return [Workspace(**_decode(row, "workspace")) for row in conn.execute("SELECT payload FROM lh_workspaces ORDER BY name")]

    def get_workspace(self, workspace_id):
        with self.database.connect() as conn:
            return Workspace(**_decode(conn.execute("SELECT payload FROM lh_workspaces WHERE id=?", (workspace_id,)).fetchone(), "workspace"))

    @staticmethod
    def _get_operation(conn, operation_id):
        return _operation(_decode(conn.execute("SELECT payload FROM lh_operations WHERE id=?", (operation_id,)).fetchone(), "operation"))

    @staticmethod
    def _put_operation(conn, operation):
        conn.execute("UPDATE lh_operations SET status=?,payload=? WHERE id=?",
                     (operation.status.value, canonical_json(operation.public_dict()), operation.id))

    def create_operation(self, *, operation_id, workspace_id, target_id, capability, kernel, actor, envelope, idempotency_key):
        request_hash = _request_hash(envelope)
        with self.database.connect(write=True) as conn:
            row = conn.execute("SELECT payload FROM lh_operations WHERE id=? OR (idempotency_key=? AND idempotency_key IS NOT NULL)",
                               (operation_id, idempotency_key)).fetchone()
            if row:
                existing = _operation(_decode(row, "operation"))
                if existing.request_hash != request_hash:
                    raise ValueError("idempotency key is already bound to another request")
                return existing
            now = utc_now()
            operation = OperationView(id=operation_id, status=OperationStatus.CREATED, capability=capability,
                kernel=kernel, target_id=target_id, workspace_id=workspace_id, actor=actor, envelope=envelope,
                envelope_hash=digest_json(envelope), request_hash=request_hash, created_at=now, updated_at=now)
            conn.execute("INSERT INTO lh_operations VALUES (?,?,?,?)",
                         (operation.id, idempotency_key, operation.status.value, canonical_json(operation.public_dict())))
            return operation

    def get_operation(self, operation_id):
        with self.database.connect() as conn:
            return self._get_operation(conn, operation_id)

    def set_operation_status(self, operation_id, status):
        with self.database.connect(write=True) as conn:
            updated = replace(self._get_operation(conn, operation_id), status=OperationStatus(status), updated_at=utc_now())
            self._put_operation(conn, updated)
            return updated

    def claim_operation(self, operation_id, expected):
        with self.database.connect(write=True) as conn:
            op = self._get_operation(conn, operation_id)
            if op.status != expected:
                return None
            updated = replace(op, status=OperationStatus.RUNNING, updated_at=utc_now())
            self._put_operation(conn, updated)
            return updated

    @staticmethod
    def _event(conn, operation_id, event_type, payload):
        event = {"event_type": event_type, "payload": payload, "created_at": utc_now().isoformat()}
        cursor = conn.execute("INSERT INTO lh_events(operation_id,payload) VALUES (?,?)", (operation_id, canonical_json(event)))
        return {"id": cursor.lastrowid, **event}

    def append_event(self, operation_id, event_type, payload):
        with self.database.connect(write=True) as conn:
            self._get_operation(conn, operation_id)
            return self._event(conn, operation_id, event_type, payload)

    def list_events(self, operation_id):
        with self.database.connect() as conn:
            self._get_operation(conn, operation_id)
            return [{"id": row["id"], **_decode(row, "event")} for row in conn.execute(
                "SELECT id,payload FROM lh_events WHERE operation_id=? ORDER BY id", (operation_id,))]

    @staticmethod
    def _receipt(conn, operation_id):
        row = conn.execute("SELECT payload FROM lh_receipts WHERE operation_id=?", (operation_id,)).fetchone()
        return _decode(row, "receipt") if row else None

    def _save_receipt(self, conn, operation_id, ok, result):
        receipt = self._receipt(conn, operation_id)
        result_hash = digest_json(result)
        if receipt:
            if receipt["result_hash"] != result_hash or receipt["ok"] != bool(ok):
                raise ValueError("operation receipt is immutable")
            return receipt
        receipt = {"operation_id": operation_id, "ok": bool(ok), "result": result,
                   "result_hash": result_hash, "created_at": utc_now().isoformat()}
        conn.execute("INSERT INTO lh_receipts VALUES (?,?)", (operation_id, canonical_json(receipt)))
        return receipt

    def save_receipt(self, operation_id, *, ok, result):
        with self.database.connect(write=True) as conn:
            self._get_operation(conn, operation_id)
            return self._save_receipt(conn, operation_id, ok, result)

    def get_receipt(self, operation_id):
        with self.database.connect() as conn:
            self._get_operation(conn, operation_id)
            return self._receipt(conn, operation_id)

    def finalize_operation(self, operation_id, *, ok, result, exit_code=None):
        with self.database.connect(write=True) as conn:
            op = self._get_operation(conn, operation_id)
            existing = self._receipt(conn, operation_id)
            if op.status != OperationStatus.RUNNING:
                if existing and existing["ok"] == bool(ok) and existing["result_hash"] == digest_json(result):
                    return
                raise ValueError("only a claimed operation may be finalized")
            receipt = self._save_receipt(conn, operation_id, ok, result)
            self._put_operation(conn, replace(op, status=OperationStatus.SUCCEEDED if ok else OperationStatus.FAILED, updated_at=utc_now()))
            self._event(conn, operation_id, "execution_succeeded" if ok else "execution_failed",
                        {"result_hash": receipt["result_hash"], "exit_code": exit_code})


class SQLiteAgentStore:
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    @staticmethod
    def _get_run(conn, run_id):
        return _run(_decode(conn.execute("SELECT payload FROM lh_runs WHERE id=?", (run_id,)).fetchone(), "agent run"))

    def create_run(self, *, run_id, task, workspace_id, actor, mode, max_steps, auto_confirm):
        with self.database.connect(write=True) as conn:
            row = conn.execute("SELECT payload FROM lh_runs WHERE id=?", (run_id,)).fetchone()
            if row:
                current = _run(_decode(row, "agent run"))
                if (current.actor, current.workspace_id, current.task, current.mode) != (actor, workspace_id, task, mode):
                    raise PermissionError("run belongs to a different request")
                return current
            now = utc_now()
            run = AgentRunView(id=run_id, task=task, workspace_id=workspace_id, actor=actor,
                mode=mode, status=AgentRunStatus.CREATED, max_steps=max_steps, current_step=0,
                auto_confirm=bool(auto_confirm), pending_operation_id=None, final_message=None,
                created_at=now, updated_at=now)
            conn.execute("INSERT INTO lh_runs VALUES (?,?)", (run_id, canonical_json(run.public_dict())))
            return run

    def get_run(self, run_id):
        with self.database.connect() as conn:
            return self._get_run(conn, run_id)

    def update_run(self, run_id, *, status=None, current_step=None, auto_confirm=None, auto_scope=_UNSET,
                   pending_operation_id=_UNSET, final_message=_UNSET, execution_status=None,
                   response_status=None, goal_status=None, warning=_UNSET):
        with self.database.connect(write=True) as conn:
            current = self._get_run(conn, run_id)
            updated = replace(current,
                status=AgentRunStatus(status) if status else current.status,
                current_step=current.current_step if current_step is None else current_step,
                auto_confirm=current.auto_confirm if auto_confirm is None else bool(auto_confirm),
                auto_scope=current.auto_scope if auto_scope is _UNSET else dict(auto_scope or {}),
                pending_operation_id=current.pending_operation_id if pending_operation_id is _UNSET else pending_operation_id,
                final_message=current.final_message if final_message is _UNSET else final_message,
                execution_status=execution_status or current.execution_status,
                response_status=response_status or current.response_status,
                goal_status=goal_status or current.goal_status,
                warning=current.warning if warning is _UNSET else warning, updated_at=utc_now())
            conn.execute("UPDATE lh_runs SET payload=? WHERE id=?", (canonical_json(updated.public_dict()), run_id))
            return updated

    def append_step(self, run_id, kind, payload):
        with self.database.connect(write=True) as conn:
            self._get_run(conn, run_id)
            seq = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM lh_steps WHERE run_id=?", (run_id,)).fetchone()[0]
            step = {"sequence": seq, "kind": kind, "payload": payload, "created_at": utc_now().isoformat()}
            conn.execute("INSERT INTO lh_steps VALUES (?,?,?)", (run_id, seq, canonical_json(step)))
            return step

    def list_steps(self, run_id):
        with self.database.connect() as conn:
            self._get_run(conn, run_id)
            return [_decode(row, "step") for row in conn.execute("SELECT payload FROM lh_steps WHERE run_id=? ORDER BY sequence", (run_id,))]

    def bind_conversation(self, *, run_id, actor, workspace_id, conversation_id=None, new=False):
        with self.database.connect(write=True) as conn:
            linked = conn.execute("SELECT c.* FROM lh_conversations c JOIN lh_conversation_runs r ON c.id=r.conversation_id WHERE r.run_id=?", (run_id,)).fetchone()
            if linked:
                if (linked["actor"], linked["workspace_id"]) != (actor, workspace_id):
                    raise PermissionError("run belongs to a different conversation")
                return linked["id"]
            row = None if new or not conversation_id else conn.execute(
                "SELECT * FROM lh_conversations WHERE id=?", (conversation_id,)).fetchone()
            if row and (row["actor"], row["workspace_id"]) != (actor, workspace_id):
                raise PermissionError("conversation belongs to a different actor or workspace")
            if row is None:
                conversation_id = str(uuid4())
                conn.execute("INSERT INTO lh_conversations VALUES (?,?,?,?)",
                             (conversation_id, actor, workspace_id, utc_now().isoformat()))
            conn.execute("INSERT INTO lh_conversation_runs(run_id,conversation_id) VALUES (?,?)", (run_id, conversation_id))
            return conversation_id

    def bind_external_conversation(self, *, run_id, actor, workspace_id, conversation_id):
        # External engines own the session ID; keep an indexed binding to the same Run.
        with self.database.connect(write=True) as conn:
            row = conn.execute("SELECT * FROM lh_conversations WHERE id=?", (conversation_id,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO lh_conversations VALUES (?,?,?,?)",
                             (conversation_id, actor, workspace_id, utc_now().isoformat()))
            elif (row["actor"], row["workspace_id"]) != (actor, workspace_id):
                raise PermissionError("conversation belongs to a different actor or workspace")
            link = conn.execute("SELECT conversation_id FROM lh_conversation_runs WHERE run_id=?", (run_id,)).fetchone()
            if link and link["conversation_id"] != conversation_id:
                raise PermissionError("run belongs to a different conversation")
            if link is None:
                conn.execute("INSERT INTO lh_conversation_runs(run_id,conversation_id) VALUES (?,?)", (run_id, conversation_id))

    def conversation_for_run(self, run_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT c.* FROM lh_conversations c JOIN lh_conversation_runs r ON c.id=r.conversation_id WHERE r.run_id=?", (run_id,)).fetchone()
            return dict(row) if row else None

    def conversation_runs(self, conversation_id, *, before_run=None, limit=9):
        limit = max(1, min(1000, int(limit)))
        with self.database.connect() as conn:
            if before_run:
                rows = conn.execute(
                    "SELECT run_id FROM lh_conversation_runs WHERE conversation_id=? AND sequence < (SELECT sequence FROM lh_conversation_runs WHERE run_id=?) ORDER BY sequence DESC LIMIT ?",
                    (conversation_id, before_run, limit)).fetchall()
            else:
                rows = conn.execute("SELECT run_id FROM lh_conversation_runs WHERE conversation_id=? ORDER BY sequence DESC LIMIT ?",
                                    (conversation_id, limit)).fetchall()
            return [row["run_id"] for row in reversed(rows)]

    def list_conversations(self, *, actor, workspace_id, limit=50):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT c.*, MAX(r.sequence) AS last_sequence, COUNT(r.run_id) AS run_count,                 (SELECT cr.run_id FROM lh_conversation_runs cr WHERE cr.conversation_id=c.id ORDER BY cr.sequence DESC LIMIT 1) AS last_run_id,                 (SELECT json_extract(lr.payload,'$.task') FROM lh_runs lr JOIN lh_conversation_runs cr ON lr.id=cr.run_id WHERE cr.conversation_id=c.id ORDER BY cr.sequence DESC LIMIT 1) AS last_task                 FROM lh_conversations c JOIN lh_conversation_runs r ON c.id=r.conversation_id                 WHERE c.actor=? AND c.workspace_id=? GROUP BY c.id ORDER BY last_sequence DESC LIMIT ?",
                (actor, workspace_id, max(1,min(200,int(limit))))).fetchall()
            return [dict(row) for row in rows]

    def search_history(self, *, actor, workspace_id, query, limit=20):
        """Search only the requested actor/workspace. Plain literal substring."""
        query = str(query).strip()
        if not query:
            return []
        with self.database.connect() as conn:
            rows = conn.execute(
                """SELECT c.id AS conversation_id, r.payload FROM lh_conversations c
                   JOIN lh_conversation_runs cr ON c.id=cr.conversation_id
                   JOIN lh_runs r ON r.id=cr.run_id
                   WHERE c.actor=? AND c.workspace_id=?
                   AND (instr(lower(json_extract(r.payload,'$.task')),lower(?))>0
                     OR instr(lower(coalesce(json_extract(r.payload,'$.final_message'),'')),lower(?))>0)
                   ORDER BY cr.sequence DESC LIMIT ?""",
                (actor, workspace_id, query, query, max(1,min(100,int(limit))))).fetchall()
            return [{"conversation_id": row["conversation_id"], "run": _decode(row, "run")} for row in rows]
