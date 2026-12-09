from __future__ import annotations

import hmac
from threading import Thread
import time
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .api import create_app as create_base_app
from .bootstrap import build_agent_runtime, build_kernel
from .config import Settings
from .kernel import OperationKernel


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _ActorRequest(_StrictModel):
    actor: str = Field(min_length=1, max_length=128)


class _AutoAuthorizeRequest(_ActorRequest):
    background: bool = True
    scope: Literal["conversation"] | None = None


class _EnginePermissionRequest(_ActorRequest):
    request_id: str = Field(min_length=1, max_length=256)
    decision: Literal["once", "auto", "reject"]
    scope: Literal["conversation"] | None = None


class _DirectionRequest(_ActorRequest):
    message: str = Field(min_length=1, max_length=20000)


class _IntensityRequest(_ActorRequest):
    intensity: Literal["quick", "balanced", "advanced", "extreme"]


def create_app(
    settings: Settings | None = None,
    kernel: OperationKernel | None = None,
    agent_runtime=None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    kernel = kernel or build_kernel(settings)
    agent_runtime = agent_runtime or build_agent_runtime(settings, kernel)
    app = create_base_app(settings, kernel, agent_runtime)
    agent_bus = getattr(agent_runtime, "agent_bus", None)
    usage_store = getattr(agent_runtime, "usage_store", None)
    massive_build = getattr(agent_runtime, "massive_build", None)

    def require_operator(authorization: str | None = Header(default=None)) -> None:
        expected = "Bearer " + settings.api_key
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="invalid operator credential")

    def require_agent_bus():
        if agent_bus is None:
            if not settings.database_url:
                raise HTTPException(status_code=409, detail=settings.database_status()["next_step"])
            raise HTTPException(status_code=409, detail="Agent Bus is not configured")
        return agent_bus

    def require_usage():
        if usage_store is None:
            if not settings.database_url:
                raise HTTPException(status_code=409, detail=settings.database_status()["next_step"])
            raise HTTPException(status_code=409, detail="Model usage tracking is not configured")
        return usage_store

    def require_massive_build():
        if massive_build is None:
            if not settings.database_url:
                raise HTTPException(status_code=409, detail=settings.database_status()["next_step"])
            raise HTTPException(status_code=409, detail="Massive Build is not configured")
        return massive_build

    @app.get("/v1/local/history", dependencies=[Depends(require_operator)])
    def local_history(workspace_id: str, actor: str, q: str = "", limit: int = 50) -> dict[str, Any]:
        history = getattr(agent_runtime, "local_history", None)
        if history is None:
            raise HTTPException(status_code=409, detail="Local SQLite history is not active")
        kernel.repository.get_workspace(workspace_id)
        if q.strip():
            items = history.search_history(actor=actor, workspace_id=workspace_id, query=q, limit=limit)
        else:
            items = history.list_conversations(actor=actor, workspace_id=workspace_id, limit=limit)
        return {"items": items, "count": len(items)}

    @app.get("/v1/admin/runtime", dependencies=[Depends(require_operator)])
    def runtime_contract() -> dict[str, Any]:
        return app.state.runtime_coordinator.capabilities(settings)

    @app.get("/v1/admin/engine", dependencies=[Depends(require_operator)])
    def engine_status() -> dict[str, Any]:
        return {
            "engine": settings.basic_engine if not settings.database_url else "native",
            "database_mode": settings.database_mode,
            "model_configured": bool(settings.model and settings.model_base_url and settings.model_api_key),
        }

    @app.post("/v1/admin/engine/probe", dependencies=[Depends(require_operator)])
    def probe_engine() -> dict[str, Any]:
        status = engine_status()
        if status["engine"] == "opencode":
            from .opencode_client import OpenCodeClientError
            from .opencode_service import OpenCodeServiceError

            try:
                agent_runtime.service.client().health()
            except (OpenCodeServiceError, OpenCodeClientError) as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from None
        return {**status, "ready": True}

    @app.post("/v1/agent/runs/{run_id}/permission", dependencies=[Depends(require_operator)])
    def reply_engine_permission(run_id: str, payload: _EnginePermissionRequest) -> dict[str, Any]:
        reply = getattr(agent_runtime, "reply_permission", None)
        if not callable(reply):
            raise HTTPException(status_code=409, detail="This engine uses LightHouse operation approvals")
        if payload.decision == "auto" and payload.scope != "conversation":
            raise HTTPException(status_code=409, detail="Open the updated LightHouse terminal to approve this conversation")
        return reply(run_id, actor=payload.actor, request_id=payload.request_id, decision=payload.decision)

    @app.post("/v1/agent/conversations/{conversation_id}/revoke-approval", dependencies=[Depends(require_operator)])
    def revoke_conversation_approval(conversation_id: str, payload: _ActorRequest) -> dict[str, bool]:
        revoke = getattr(agent_runtime, "revoke_conversation_approval", None)
        if not callable(revoke):
            raise HTTPException(status_code=409, detail="This engine does not use conversation approvals")
        revoke(conversation_id, actor=payload.actor)
        return {"ok": True}

    @app.post("/v1/agent/runs/{run_id}/interrupt", dependencies=[Depends(require_operator)])
    def interrupt_run(run_id: str, payload: _ActorRequest) -> dict[str, Any]:
        interrupt = getattr(agent_runtime, "interrupt", None)
        if not callable(interrupt):
            raise HTTPException(status_code=409, detail="This engine does not support interrupting an active run")
        return interrupt(run_id, actor=payload.actor)

    @app.post(
        "/v1/agent/runs/{run_id}/auto-authorize",
        dependencies=[Depends(require_operator)],
    )
    def auto_authorize_run(run_id: str, payload: _AutoAuthorizeRequest) -> dict[str, Any]:
        current = agent_runtime.snapshot(run_id)
        if current.get("engine") == "opencode":
            raise HTTPException(status_code=409, detail="Confirm the displayed request through the engine permission endpoint")
        pending = current.get("pending_operation") or {}
        if pending.get("auto_scope_kind") == "conversation" and payload.scope != "conversation":
            raise HTTPException(status_code=409, detail="Open the updated LightHouse terminal to approve this conversation")
        if not payload.background:
            return agent_runtime.authorize_auto(run_id, actor=payload.actor)

        def continue_run() -> None:
            try:
                agent_runtime.authorize_auto(run_id, actor=payload.actor)
            except Exception as exc:
                try:
                    agent_runtime.repository.append_agent_step(
                        run_id,
                        "auto_authorization_error",
                        {"error": str(exc), "error_type": type(exc).__name__},
                    )
                except Exception:
                    pass

        Thread(
            target=continue_run,
            name=f"lighthouse-auto-{run_id[:8]}",
            daemon=True,
        ).start()
        deadline = time.monotonic() + 3.0
        snapshot = agent_runtime.snapshot(run_id)
        while time.monotonic() < deadline:
            run = snapshot.get("run") if isinstance(snapshot.get("run"), dict) else {}
            steps = snapshot.get("steps") if isinstance(snapshot.get("steps"), list) else []
            scope_granted = any(step.get("kind") == "auto_scope_granted" for step in steps)
            if scope_granted or str(run.get("status") or "") != "awaiting_confirmation":
                break
            time.sleep(0.025)
            snapshot = agent_runtime.snapshot(run_id)
        snapshot["auto_authorization_background"] = True
        return snapshot

    @app.post(
        "/v1/agent/runs/{run_id}/direction",
        dependencies=[Depends(require_operator)],
    )
    def steer_run(run_id: str, payload: _DirectionRequest) -> dict[str, Any]:
        method = getattr(agent_runtime, "provide_direction", None)
        if not callable(method):
            raise HTTPException(status_code=409, detail="Cognitive Continuity is not configured")
        return method(run_id, actor=payload.actor, message=payload.message)

    @app.post(
        "/v1/agent/runs/{run_id}/intensity",
        dependencies=[Depends(require_operator)],
    )
    def change_run_intensity(run_id: str, payload: _IntensityRequest) -> dict[str, Any]:
        method = getattr(agent_runtime, "set_work_intensity", None)
        if not callable(method):
            raise HTTPException(status_code=409, detail="Work Intensity is not configured")
        return method(run_id, actor=payload.actor, intensity=payload.intensity)

    @app.get(
        "/v1/agent/runs/{run_id}/cognition",
        dependencies=[Depends(require_operator)],
    )
    def run_cognition(run_id: str) -> dict[str, Any]:
        snapshot = agent_runtime.snapshot(run_id)
        return {
            "run_id": run_id,
            "observer": snapshot.get("cognitive_observer") or {},
            "work_intensity": snapshot.get("work_intensity") or {},
            "agent_result_fusion": snapshot.get("agent_result_fusion") or {},
            "agent_execution_activity": snapshot.get("agent_execution_activity") or [],
        }

    @app.get(
        "/v1/agent/runs/{run_id}/agents",
        dependencies=[Depends(require_operator)],
    )
    def run_agents(run_id: str) -> dict[str, Any]:
        snapshot = agent_runtime.snapshot(run_id)
        return {
            "run_id": run_id,
            "observatory": snapshot.get("agent_observatory") or {},
            "coordination_advice": snapshot.get("coordination_advice") or {},
            "work_intensity": snapshot.get("work_intensity") or {},
            "result_fusion": snapshot.get("agent_result_fusion") or {},
            "execution_activity": snapshot.get("agent_execution_activity") or [],
        }

    @app.get(
        "/v1/agent/runs/{run_id}/usage",
        dependencies=[Depends(require_operator)],
    )
    def run_usage(run_id: str) -> dict[str, Any]:
        snapshot = agent_runtime.snapshot(run_id)
        return snapshot.get("token_usage") or {
            "turn": require_usage().summary(run_id=run_id),
            "conversation": require_usage().summary(run_id=run_id),
        }

    @app.get(
        "/v1/conversations/{conversation_id}/usage",
        dependencies=[Depends(require_operator)],
    )
    def conversation_usage(conversation_id: str) -> dict[str, Any]:
        return require_usage().summary(conversation_id=conversation_id)

    @app.get(
        "/v1/projects/{project_id}/usage",
        dependencies=[Depends(require_operator)],
    )
    def project_usage(project_id: str) -> dict[str, Any]:
        return require_usage().summary(project_id=project_id)

    @app.get(
        "/v1/projects/{project_id}/massive-build",
        dependencies=[Depends(require_operator)],
    )
    def project_massive_build(project_id: str) -> dict[str, Any]:
        return require_massive_build().project_brief(project_id)

    @app.get(
        "/v1/agent-bus/work-orders/{work_order_id}/events",
        dependencies=[Depends(require_operator)],
    )
    def work_order_events(work_order_id: str, after_id: int = 0) -> dict[str, Any]:
        items = require_agent_bus().work_events(work_order_id, after_id=after_id)
        return {"items": items, "count": len(items)}

    @app.get(
        "/v1/agent-bus/findings",
        dependencies=[Depends(require_operator)],
    )
    def shared_findings(
        workspace_id: str,
        run_id: str | None = None,
        limit: int = 40,
    ) -> dict[str, Any]:
        items = require_agent_bus().shared_findings(
            workspace_id=workspace_id,
            parent_run_id=run_id,
            limit=limit,
        )
        return {"items": items, "count": len(items)}

    @app.get(
        "/v1/agent-bus/conflicts",
        dependencies=[Depends(require_operator)],
    )
    def agent_conflicts(
        workspace_id: str,
        run_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        items = require_agent_bus().active_conflicts(
            workspace_id=workspace_id,
            parent_run_id=run_id,
            limit=limit,
        )
        return {"items": items, "count": len(items)}

    @app.get(
        "/v1/agent-bus/resources",
        dependencies=[Depends(require_operator)],
    )
    def agent_resources(workspace_id: str | None = None) -> dict[str, Any]:
        return require_agent_bus().resource_advice(workspace_id=workspace_id)

    @app.get(
        "/v1/agent-bus/coordination",
        dependencies=[Depends(require_operator)],
    )
    def coordination(
        workspace_id: str,
        run_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        value = require_agent_bus().coordination_advice(
            workspace_id=workspace_id,
            parent_run_id=run_id,
            project_id=project_id,
        )
        value["conflicts"] = require_agent_bus().active_conflicts(
            workspace_id=workspace_id,
            parent_run_id=run_id,
            limit=30,
        )
        return value

    return app
