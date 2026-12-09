"""Composition boundary shared by HTTP entry points and execution backends."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .deferred_runs import DeferredRunScheduler


class RuntimeBackend(Protocol):
    def start(self, **kwargs: Any) -> dict[str, Any]: ...
    def advance(self, run_id: str) -> dict[str, Any]: ...
    def snapshot(self, run_id: str) -> dict[str, Any]: ...
    def provide_input(self, run_id: str, *, actor: str, message: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RuntimeServices:
    memory: Any = None
    agent_bus: Any = None
    context_compiler: Any = None
    usage_store: Any = None
    neuron_runtime: Any = None
    tool_registry: Any = None
    mega_projects: Any = None
    massive_build: Any = None
    warehouse_federation: Any = None

    def bind(self, target: Any) -> None:
        for name in self.__dataclass_fields__:
            setattr(target, name, getattr(self, name))
        target.services = self


class RuntimeCoordinator:
    """Single public Run contract; optional services are capability-gated."""

    def __init__(self, backend: RuntimeBackend, *, conversations: bool = False):
        self.backend = backend
        self.memory = getattr(backend, "memory", None)
        self.scheduler = DeferredRunScheduler(backend) if self.memory is not None else None
        self.conversations = conversations or bool(getattr(backend, "supports_conversations", False))

    def start(self, **kwargs: Any) -> dict[str, Any]:
        if self.scheduler is not None:
            return self.scheduler.start(**kwargs)
        if not self.conversations:
            kwargs.pop("conversation_id", None)
            kwargs.pop("new_conversation", None)
        return self.backend.start(**kwargs)

    def snapshot(self, run_id: str) -> dict[str, Any]:
        value = self.backend.snapshot(run_id)
        if self.scheduler is not None:
            value["brain_active"] = self.scheduler.is_active(run_id)
        return value

    def advance(self, run_id: str) -> dict[str, Any]:
        return (self.scheduler or self.backend).advance(run_id)

    def provide_input(self, run_id: str, *, actor: str, message: str) -> dict[str, Any]:
        return (self.scheduler or self.backend).provide_input(run_id, actor=actor, message=message)

    def capabilities(self, settings: Any) -> dict[str, Any]:
        postgres = bool(settings.database_url and self.memory is not None)
        local = bool(settings.sqlite_path and not settings.database_url)
        engine = "native" if postgres else settings.basic_engine
        return {
            "contract_version": 1,
            "engine": engine,
            "database_mode": settings.database_mode,
            "memory_store": "postgresql" if postgres else ("sqlite" if local else ("opencode_local" if engine == "opencode" else "in_memory")),
            "durable_memory": postgres or local or engine == "opencode",
            "durable_operations": postgres or local,
            "advanced_memory_fabric": postgres,
            "local_history": local,
            "shared_memory": postgres,
            "agent_bus": getattr(self.backend, "agent_bus", None) is not None,
            "code_foundry_mode": getattr(self.backend, "code_foundry_mode", "off"),
            "code_engine_mode": getattr(self.backend, "code_engine_mode", "native"),
            "supports_interrupt": callable(getattr(self.backend, "interrupt", None)),
            "authority": "engine_adapter" if engine == "opencode" else "operation_kernel",
        }
