from __future__ import annotations

import pytest

from lighthouse.agent import AgentRuntime
from lighthouse.agent_adapter import AgentRepositoryAdapter
from lighthouse.agent_store import InMemoryAgentStore
from lighthouse.capabilities import DEFAULT_CAPABILITIES, CapabilityRegistry
from lighthouse.executors.project_file import ProjectFileExecutor
from lighthouse.extra_capabilities import SYSTEM_TYPED_CAPABILITIES
from lighthouse.kernel import OperationKernel
from lighthouse.models import (
    AgentRunStatus,
    ExecutionResult,
    KernelMode,
    OperationStatus,
    TargetKind,
)
from lighthouse.provider import AgentDecision
from lighthouse.repository import InMemoryRepository


class SequenceProvider:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.states = []

    def decide(self, *, system_prompt, state):
        self.states.append((system_prompt, state))
        value = self.decisions.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class FakeExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, capability, target, arguments):
        self.calls.append((capability.tool_name, arguments))
        if capability.tool_name == "system.project.context.v1":
            return ExecutionResult(
                ok=True,
                result={
                    "cwd": "/project",
                    "files": ["AGENTS.md", "app.py"],
                    "instructions": [
                        {"path": "AGENTS.md", "content": "Run tests.", "truncated": False}
                    ],
                },
            )
        return ExecutionResult(
            ok=True,
            result={"tool": capability.tool_name, "arguments": arguments},
        )


def runtime(decisions, *, cwd="/project"):
    repository = InMemoryRepository()
    system_target = repository.create_target(
        name="server",
        kind=TargetKind.SYSTEM,
        config={"transport": "local", "default_cwd": str(cwd), "allowed_roots": [str(cwd)]},
    )
    workspace = repository.create_workspace(
        name="project",
        data_target_id=None,
        system_target_id=system_target.id,
    )
    executor = FakeExecutor()
    kernel = OperationKernel(
        repository,
        CapabilityRegistry((*DEFAULT_CAPABILITIES, *SYSTEM_TYPED_CAPABILITIES)),
        {"system": executor, "postgres": executor, "project_file": ProjectFileExecutor()},
    )
    provider = SequenceProvider(decisions)
    return (
        AgentRuntime(
            AgentRepositoryAdapter(InMemoryAgentStore(), repository),
            kernel,
            provider,
        ),
        kernel,
        repository,
        workspace,
        executor,
        provider,
    )


def test_agent_observes_tool_receipt_then_finishes():
    agent, _kernel, _repository, workspace, executor, provider = runtime(
        [
            AgentDecision(
                kind="tool",
                capability="system.git.status.v1",
                arguments={},
                reason="inspect",
            ),
            AgentDecision(kind="final", message="Repository is clean.", reason="verified"),
        ]
    )
    result = agent.start(
        task="Inspect the repository",
        workspace_id=workspace.id,
        actor="adsin",
        mode=KernelMode.AUTO,
    )
    assert result["run"]["status"] == AgentRunStatus.SUCCEEDED.value
    assert result["run"]["final_message"] == "Repository is clean."
    assert [name for name, _args in executor.calls] == [
        "system.project.context.v1",
        "system.git.status.v1",
    ]
    assert any(step["kind"] == "observation" for step in result["steps"])
    assert "system.git.status.v1" in provider.states[-1][0]


def test_agent_pauses_for_confirmation_and_resumes():
    agent, kernel, _repository, workspace, executor, _provider = runtime(
        [
            AgentDecision(
                kind="tool",
                capability="system.shell.exec.v1",
                arguments={"command": "echo fixed"},
                reason="apply",
            ),
            AgentDecision(kind="final", message="Fixed and verified.", reason="done"),
        ]
    )
    pending = agent.start(
        task="Fix it",
        workspace_id=workspace.id,
        actor="adsin",
        auto_confirm=False,
    )
    assert pending["run"]["status"] == AgentRunStatus.AWAITING_CONFIRMATION.value
    operation_id = pending["run"]["pending_operation_id"]
    assert pending["pending_operation"]["operation"]["status"] == OperationStatus.AWAITING_CONFIRMATION.value
    assert "system.shell.exec.v1" not in [name for name, _args in executor.calls]

    kernel.confirm(operation_id, actor="adsin")
    done = agent.advance(pending["run"]["id"])
    assert done["run"]["status"] == AgentRunStatus.SUCCEEDED.value
    assert "system.shell.exec.v1" in [name for name, _args in executor.calls]


def test_auto_is_granted_at_first_permission_and_reused_for_compatible_operation():
    agent, _kernel, _repository, workspace, executor, _provider = runtime(
        [
            AgentDecision(
                kind="tool",
                capability="system.test.run.v1",
                arguments={"command": "pytest -q tests/one"},
                reason="verify first batch",
            ),
            AgentDecision(
                kind="tool",
                capability="system.test.run.v1",
                arguments={"command": "pytest -q tests/two"},
                reason="verify second batch",
            ),
            AgentDecision(kind="final", message="Tests passed.", reason="receipts"),
        ]
    )
    pending = agent.start(
        task="Run tests",
        workspace_id=workspace.id,
        actor="adsin",
        auto_confirm=False,
    )
    assert pending["run"]["status"] == AgentRunStatus.AWAITING_CONFIRMATION.value
    done = agent.authorize_auto(pending["run"]["id"], actor="adsin")
    assert done["run"]["status"] == AgentRunStatus.SUCCEEDED.value
    assert [name for name, _args in executor.calls].count("system.test.run.v1") == 2
    confirmations = [step["payload"] for step in done["steps"] if step["kind"] == "auto_confirmation"]
    assert len(confirmations) == 2
    assert confirmations[0]["operation_id"] == pending["run"]["pending_operation_id"]
    assert confirmations[0]["scope"]["allowed_capabilities"] == ["system.test.run.v1"]


@pytest.mark.parametrize(("capability", "arguments"), [
    ("system.project.context.v1", {}),
    ("system.file.read.v1", {"path": "AGENTS.md"}),
    ("system.file.patch.v1", {"patch": "test dry run", "check": True}),
])
def test_provider_failure_after_inspection_does_not_report_file_creation(tmp_path, capability, arguments):
    provider_error = ConnectionError("SSL UNEXPECTED_EOF_WHILE_READING")
    agent, kernel, _repository, workspace, _executor, _provider = runtime(
        [
            AgentDecision(kind="tool", capability=capability, arguments=arguments, reason="inspect"),
            provider_error,
        ],
        cwd=tmp_path,
    )
    result = agent.start(task="Create report.html", workspace_id=workspace.id, actor="adsin")
    if capability == "system.file.patch.v1":
        assert result["run"]["status"] == AgentRunStatus.AWAITING_CONFIRMATION.value
        kernel.confirm(result["run"]["pending_operation_id"], actor="adsin")
        result = agent.advance(result["run"]["id"])

    assert result["run"]["status"] == AgentRunStatus.FAILED.value
    assert result["run"]["execution_status"] == "not_completed"
    assert result["run"]["response_status"] == "provider_failed"
    assert result["run"]["goal_status"] == "not_completed"
    assert result["run"]["final_message"] == f"Model provider failed: {provider_error}"
    receipt = next(step["payload"] for step in result["steps"] if step["kind"] == "observation")
    assert receipt["capability"] == capability and receipt["receipt"]["ok"] is True
    assert not (tmp_path / "report.html").exists()


def test_provider_failure_after_a_verified_write_reports_only_partial_completion(tmp_path):
    output = tmp_path / "report.html"
    content = "<p>Report</p>"
    provider_error = ConnectionError("Server disconnected without sending a response.")
    agent, kernel, _repository, workspace, _executor, _provider = runtime(
        [
            AgentDecision(kind="tool", capability="system.file.write.v1", arguments={
                "path": output.name, "content": content,
            }, reason="create requested file"),
            AgentDecision(kind="tool", capability="system.project.context.v1", arguments={}, reason="inspect"),
            provider_error,
        ],
        cwd=tmp_path,
    )
    pending = agent.start(
        task="Create report.html and then publish it",
        workspace_id=workspace.id,
        actor="adsin",
    )
    assert pending["run"]["status"] == AgentRunStatus.AWAITING_CONFIRMATION.value
    assert not output.exists()
    kernel.confirm(pending["run"]["pending_operation_id"], actor="adsin")
    result = agent.advance(pending["run"]["id"])

    assert output.read_text(encoding="utf-8") == content
    assert result["run"]["status"] == AgentRunStatus.PARTIALLY_COMPLETED.value
    assert result["run"]["execution_status"] == "succeeded"
    assert result["run"]["response_status"] == "provider_failed"
    assert result["run"]["goal_status"] == "partially_completed"
    assert result["run"]["final_message"] == (
        f"Model provider failed before confirming the full task: {provider_error} "
        f"The last verified operation was {output}."
    )


def test_agent_can_request_and_receive_user_input():
    agent, _kernel, _repository, workspace, _executor, _provider = runtime(
        [
            AgentDecision(kind="ask", message="Which service?", reason="ambiguous"),
            AgentDecision(kind="final", message="Using warehouse-api.", reason="answered"),
        ]
    )
    waiting = agent.start(
        task="Restart the service",
        workspace_id=workspace.id,
        actor="adsin",
    )
    assert waiting["run"]["status"] == AgentRunStatus.WAITING_INPUT.value
    done = agent.provide_input(
        waiting["run"]["id"],
        actor="adsin",
        message="warehouse-api",
    )
    assert done["run"]["status"] == AgentRunStatus.SUCCEEDED.value
