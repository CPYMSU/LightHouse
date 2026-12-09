from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from importlib.resources import files
import os
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from .agent import AgentRuntime
from .agent_adapter import AgentRepositoryAdapter
from .agent_capabilities import AGENT_BUS_CAPABILITIES
from .agent_registry import AgentBus2Registry
from .agent_store import InMemoryAgentStore, PostgresAgentStore
from .capabilities import CapabilityRegistry, DEFAULT_CAPABILITIES
from .config import Settings
from .data_capabilities import DATA_KERNEL_CAPABILITIES
from .data_kernel import DataTargetResolver, PostgresDataCatalog
from .desktop_location import local_desktop_path
from .execution_observability import ObservableBackgroundIntelligenceWorker
from .executors import (
    DesktopExecutor,
    ElasticAgentBusExecutor,
    MassiveBuildExecutor,
    MegaProjectExecutor,
    PostgresExecutor,
    ProjectFileExecutor,
    ResearchExecutor,
    SystemExecutor,
)
from .extra_capabilities import SYSTEM_TYPED_CAPABILITIES
from .intensity_provider import IntensityAwareAgentBusProvider
from .kernel import OperationKernel
from .massive_build import PostgresMassiveBuildStore
from .massive_build_capabilities import MASSIVE_BUILD_CAPABILITIES
from .mega_brain import MegaProjectLightHouseBrain
from .mega_context import MegaProjectContextCompiler
from .mega_project_capabilities import MEGA_PROJECT_CAPABILITIES
from .mega_projects import PostgresMegaProjectStore
from .memory_search import PostgresMemoryFabric
from .model_usage import PostgresModelUsageStore
from .models import Workspace
from .neuron_adaptation import AdaptivePostgresNeuronRuntime
from .neuron_runtime import NeuronReflexWorker
from .provider import DisabledProvider
from .repository import InMemoryRepository, PostgresRepository
from .research_capabilities import RESEARCH_CAPABILITIES
from .tool_registry import PostgresToolRegistry
from .warehouse_federation import warehouse_instance_uuid
from .warehouse_federation_client import WarehouseFederationWorker
from .warehouse_federation_store import WarehouseFederationStore
from .work_intensity import WorkIntensityMixin


_BASIC_CONVERSATION_LIMIT = 128
_BASIC_PRIOR_TURNS = 6


@dataclass
class _BasicConversation:
    actor: str
    workspace_id: str
    runs: deque[str] = field(default_factory=deque)


class BasicAgentRuntime(WorkIntensityMixin, AgentRuntime):
    memory_prompt = ""

    def __init__(self, repository, kernel, provider, settings: Settings):
        super().__init__(repository, kernel, provider)
        self.settings = settings
        self._conversations: OrderedDict[str, _BasicConversation] = OrderedDict()
        self._conversation_for_run: dict[str, str] = {}
        self._conversation_lock = RLock()
        self._desktop_path = local_desktop_path()

    def start(
        self,
        *,
        task: str,
        workspace_id: str,
        actor: str,
        run_id: str | None = None,
        conversation_id: str | None = None,
        new_conversation: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        task = str(task or "").strip()
        actor = str(actor or "").strip()
        if not task or not actor:
            raise ValueError("agent task and actor are required")
        self.repository.get_workspace(workspace_id)
        if run_id:
            try:
                previous_run = self.repository.get_agent_run(run_id)
            except KeyError:
                pass
            else:
                if previous_run.actor != actor or previous_run.workspace_id != workspace_id:
                    raise PermissionError("run belongs to a different conversation")
        run_id = run_id or str(uuid4())
        with self._conversation_lock:
            linked = self._conversation_for_run.get(run_id)
            conversation_id = linked or (None if new_conversation else conversation_id)
            conversation = self._conversations.get(conversation_id) if conversation_id else None
            if conversation is not None and (conversation.actor != actor or conversation.workspace_id != workspace_id):
                if linked:
                    raise PermissionError("run belongs to a different conversation")
                conversation = None
            if conversation is None:
                conversation_id = str(uuid4())
                conversation = _BasicConversation(actor=actor, workspace_id=workspace_id)
                self._conversations[conversation_id] = conversation
            assert conversation_id is not None
            if not linked:
                conversation.runs.append(run_id)
                self._conversation_for_run[run_id] = conversation_id
                if len(conversation.runs) > _BASIC_PRIOR_TURNS + 1:
                    self._conversation_for_run.pop(conversation.runs.popleft(), None)
            self._conversations.move_to_end(conversation_id)
            if len(self._conversations) > _BASIC_CONVERSATION_LIMIT:
                _, oldest = self._conversations.popitem(last=False)
                for removed_run in oldest.runs:
                    self._conversation_for_run.pop(removed_run, None)
        return super().start(task=task, actor=actor, workspace_id=workspace_id, run_id=run_id, **kwargs)

    def snapshot(self, run_id: str) -> dict[str, Any]:
        snapshot = super().snapshot(run_id)
        with self._conversation_lock:
            conversation_id = self._conversation_for_run.get(run_id)
        if conversation_id:
            snapshot["conversation"] = {"id": conversation_id}
        return snapshot

    def _conversation_history(self, run_id: str, actor: str, workspace_id: str) -> list[str]:
        with self._conversation_lock:
            conversation_id = self._conversation_for_run.get(run_id)
            conversation = self._conversations.get(conversation_id) if conversation_id else None
            if conversation is None or conversation.actor != actor or conversation.workspace_id != workspace_id:
                return []
            runs = list(conversation.runs)
            return runs[:runs.index(run_id)]

    def _prior_turn(self, run_id: str) -> dict[str, Any] | None:
        try:
            run = self.repository.get_agent_run(run_id)
        except KeyError:
            return None  # Another request may still be creating its run.
        artifacts = deque(maxlen=3)
        for observation in self._successful_observations(run_id):
            result = observation["receipt"].get("result")
            if not isinstance(result, dict):
                continue
            locations = {
                name: result[name]
                for name in ("path", "relative_path")
                if isinstance(result.get(name), str) and 0 < len(result[name]) <= 2048
            }
            if locations:
                artifacts.append({"capability": observation["capability"], **locations})
        follow_ups = deque(maxlen=2)
        for step in self.repository.list_agent_steps(run_id):
            if step.get("kind") == "user_input":
                follow_ups.append(str(step["payload"].get("message") or "")[:1000])
        return {
            "task": run.task[:1200],
            "reply": (run.final_message or "")[:1600],
            "status": run.status.value,
            "verified_artifacts": list(artifacts),
            "user_follow_ups": list(follow_ups),
        }

    def _desktop_context(self, workspace: Workspace) -> dict[str, Any] | None:
        desktop = self._desktop_path
        if desktop is None:
            return None
        result: dict[str, Any] = {}
        for name, target_id in (("system", workspace.system_target_id), ("desktop", workspace.desktop_target_id)):
            if target_id is None:
                continue
            target = self.kernel.repository.get_target(target_id)
            if target.config.get("transport", "local") != "local":
                continue
            cwd = target.config.get("default_cwd")
            roots = target.config.get("allowed_roots") or [cwd]
            result[f"within_{name}_roots"] = any(
                self._relative_desktop(root) is not None for root in roots
            )
            if name == "system":
                relative = self._relative_desktop(cwd)
                if relative is not None:
                    result["relative_to_system_cwd"] = relative
        return {"path": str(desktop), **result} if result else None

    def _relative_desktop(self, base: Any) -> str | None:
        if not base or self._desktop_path is None:
            return None
        try:
            return self._desktop_path.relative_to(Path(base).expanduser().resolve()).as_posix()
        except (OSError, RuntimeError, ValueError):
            return None

    def _model_state(self, run_id: str) -> dict[str, Any]:
        state = super()._model_state(run_id)
        run = self.repository.get_agent_run(run_id)
        workspace = self.repository.get_workspace(run.workspace_id)
        state["workspace"]["desktop_target_id"] = workspace.desktop_target_id
        desktop = self._desktop_context(workspace)
        if desktop is not None:
            state["workspace"]["local_desktop"] = desktop
        history = self._conversation_history(run_id, run.actor, run.workspace_id)
        if history:
            turns = [turn for prior in history if (turn := self._prior_turn(prior)) is not None]
            state["conversation"] = {"recent_turns": turns}
        return state

    def _system_prompt(self, run) -> str:
        setup = self.settings.database_status()
        return (
            "LightHouse is in basic mode. Run state is temporary and PostgreSQL features "
            "such as durable memory and the Agent Bus are unavailable. Help the operator "
            "understand how to enable PostgreSQL when they ask. Installation is a separate "
            "command for the operator to run locally. The current conversation includes "
            "recent requests, replies, and paths from successful tool receipts. Use those "
            "paths to resolve references to files and continue the user's current task. "
            "A prior receipt provides evidence, and current operations require their own authority. "
            f"{setup['next_step']}\n"
            + super()._system_prompt(run)
        )


class _WorkerGroup:
    """Expose one lifecycle handle for all invisible intelligence workers."""

    def __init__(self, *workers: Any):
        self.workers = workers

    def stop(self, timeout: float = 2.0) -> None:
        for worker in self.workers:
            worker.stop(timeout=timeout)


def migration_sql() -> str:
    root = files("lighthouse.sql")
    migration_names = (
        "0001_core.sql",
        "0002_memory_runtime.sql",
        "0003_context_intelligence.sql",
        "0004_emergent_neurons.sql",
        "0005_neuron_trigger_hardening.sql",
        "0006_tool_registry_mega_projects.sql",
        "0007_agent_observatory_massive_build.sql",
        "0008_operation_event_sequence.sql",
        "0009_persistent_emergent_personality.sql",
        "0010_memory_resolution_layers.sql",
        "0011_warehouse_federation.sql",
    )
    statements = []
    for name in migration_names:
        sql = root.joinpath(name).read_text(encoding="utf-8").strip()
        # Keep the transaction and its advisory lock open across all packaged scripts.
        statements.append(sql.removeprefix("BEGIN;\n").removesuffix("\nCOMMIT;"))
    return "\n".join(statements)


def build_kernel(settings: Settings, *, migrate: bool = True) -> OperationKernel:
    local_executors = {
        "system": SystemExecutor(rust_kernel_binary=settings.rust_kernel_binary or None),
        "project_file": ProjectFileExecutor(),
        "desktop": DesktopExecutor(),
        "research": ResearchExecutor(),
    }
    if not settings.database_url:
        capabilities = (*DEFAULT_CAPABILITIES, *SYSTEM_TYPED_CAPABILITIES, *RESEARCH_CAPABILITIES)
        return OperationKernel(
            InMemoryRepository(),
            CapabilityRegistry(cap for cap in capabilities if cap.executor in local_executors),
            local_executors,
        )
    repository = PostgresRepository(settings.database_url)
    if migrate:
        repository.migrate(migration_sql())
    catalog = PostgresDataCatalog(settings.database_url)
    memory = PostgresMemoryFabric(settings.database_url)
    agent_bus = AgentBus2Registry(settings.database_url)
    neuron_runtime = AdaptivePostgresNeuronRuntime(settings.database_url)
    tool_registry = PostgresToolRegistry(settings.database_url)
    project_store = PostgresMegaProjectStore(settings.database_url)
    massive_build = PostgresMassiveBuildStore(settings.database_url)
    usage_store = PostgresModelUsageStore(settings.database_url)
    warehouse_federation = WarehouseFederationStore(settings.database_url)
    agent_bus.register_builtin_agents()
    memory.bind_agent_bus(agent_bus)
    context_compiler = MegaProjectContextCompiler(
        memory,
        agent_bus,
        neuron_runtime,
        tool_registry,
        project_store,
        massive_build,
    )
    registry = CapabilityRegistry(
        (
            *DEFAULT_CAPABILITIES,
            *SYSTEM_TYPED_CAPABILITIES,
            *DATA_KERNEL_CAPABILITIES,
            *AGENT_BUS_CAPABILITIES,
            *MEGA_PROJECT_CAPABILITIES,
            *MASSIVE_BUILD_CAPABILITIES,
            *RESEARCH_CAPABILITIES,
        )
    )
    tool_registry.sync_capabilities(registry.list())
    agent_bus_executor = ElasticAgentBusExecutor(
        agent_bus=agent_bus,
        context_compiler=context_compiler,
        repository=repository,
        registry=registry,
    )
    kernel = OperationKernel(
        repository,
        registry,
        {
            "postgres": PostgresExecutor(catalog),
            **local_executors,
            "agent_bus": agent_bus_executor,
            "mega_project": MegaProjectExecutor(
                tool_registry=tool_registry,
                project_store=project_store,
            ),
            "massive_build": MassiveBuildExecutor(store=massive_build),
        },
        target_resolver=DataTargetResolver(catalog),
        data_catalog=catalog,
        run_policy_resolver=warehouse_federation.policy_for_local_run,
    )
    kernel.memory = memory
    kernel.agent_bus = agent_bus
    kernel.context_compiler = context_compiler
    kernel.neuron_runtime = neuron_runtime
    kernel.tool_registry = tool_registry
    kernel.mega_projects = project_store
    kernel.massive_build = massive_build
    kernel.usage_store = usage_store
    kernel.warehouse_federation = warehouse_federation
    return kernel


def build_brain(settings: Settings, kernel: OperationKernel) -> AgentRuntime:
    usage_store = getattr(kernel, "usage_store", None)
    if settings.model and settings.model_base_url and settings.model_api_key:
        provider = IntensityAwareAgentBusProvider(
            base_url=settings.model_base_url,
            api_key=settings.model_api_key,
            model=settings.model,
            timeout=settings.model_timeout,
            json_mode=settings.model_json_mode,
            max_state_chars=settings.model_max_state_chars,
            usage_recorder=usage_store.record if usage_store is not None else None,
            transport_retries=2,
        )
    else:
        provider = DisabledProvider()
    if not settings.database_url:
        native_runtime = BasicAgentRuntime(
            AgentRepositoryAdapter(InMemoryAgentStore(), kernel.repository), kernel, provider, settings
        )
        if settings.basic_engine == "opencode":
            from .opencode_runtime import OpenCodeAgentRuntime
            from .opencode_service import OpenCodeService

            return OpenCodeAgentRuntime(native_runtime, OpenCodeService(settings))
        return native_runtime
    state_repository = AgentRepositoryAdapter(
        PostgresAgentStore(settings.database_url),
        kernel.repository,
    )
    memory = getattr(kernel, "memory", None) or PostgresMemoryFabric(
        settings.database_url
    )
    agent_bus = getattr(kernel, "agent_bus", None) or AgentBus2Registry(
        settings.database_url
    )
    neuron_runtime = getattr(
        kernel, "neuron_runtime", None
    ) or AdaptivePostgresNeuronRuntime(settings.database_url)
    tool_registry = getattr(kernel, "tool_registry", None) or PostgresToolRegistry(
        settings.database_url
    )
    project_store = getattr(kernel, "mega_projects", None) or PostgresMegaProjectStore(
        settings.database_url
    )
    massive_build = getattr(
        kernel, "massive_build", None
    ) or PostgresMassiveBuildStore(settings.database_url)
    warehouse_federation = getattr(
        kernel, "warehouse_federation", None
    ) or WarehouseFederationStore(settings.database_url)
    agent_bus.register_builtin_agents()
    memory.bind_agent_bus(agent_bus)
    context_compiler = getattr(
        kernel, "context_compiler", None
    ) or MegaProjectContextCompiler(
        memory,
        agent_bus,
        neuron_runtime,
        tool_registry,
        project_store,
        massive_build,
    )
    brain = MegaProjectLightHouseBrain(
        state_repository,
        kernel,
        provider,
        memory=memory,
        agent_bus=agent_bus,
        context_compiler=context_compiler,
    )
    brain.usage_store = usage_store
    brain.mega_projects = project_store
    brain.massive_build = massive_build
    brain.code_foundry_mode = settings.code_foundry_mode
    brain.code_engine_mode = settings.code_engine_mode
    brain.codex_binary = settings.codex_binary
    brain.codex_model = settings.codex_model
    brain.codex_network_access = settings.codex_network_access
    brain.rust_kernel_binary = settings.rust_kernel_binary

    try:
        requested_workers = int(os.getenv("LIGHTHOUSE_AGENT_WORKERS", "8"))
    except ValueError:
        requested_workers = 8
    worker_count = max(1, min(requested_workers, 64))
    workers = [
        ObservableBackgroundIntelligenceWorker(
            agent_bus=agent_bus,
            memory=memory,
            context_compiler=context_compiler,
            provider=provider,
            repository=kernel.repository,
            kernel=kernel,
            run_repository=state_repository,
            project_store=project_store,
            massive_build=massive_build,
        )
        for _ in range(worker_count)
    ]
    neuron_worker = NeuronReflexWorker(neuron_runtime)
    warehouse_worker = WarehouseFederationWorker(
        runtime=brain,
        repository=kernel.repository,
        store=warehouse_federation,
        instance_id=warehouse_instance_uuid(settings.instance_id),
        instance_name=settings.instance_name,
    )
    for worker in workers:
        worker.start()
    neuron_worker.start()
    warehouse_worker.start()
    brain.background_worker = _WorkerGroup(*workers, neuron_worker, warehouse_worker)
    brain.memory_worker = workers[0]
    brain.agent_workers = workers
    brain.neuron_runtime = neuron_runtime
    brain.neuron_worker = neuron_worker
    brain.tool_registry = tool_registry
    brain.warehouse_federation = warehouse_federation
    brain.warehouse_federation_worker = warehouse_worker
    return brain


build_agent_runtime = build_brain
