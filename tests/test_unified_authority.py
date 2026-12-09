from types import SimpleNamespace
from lighthouse.authority import live_target_allows
from lighthouse.repository import InMemoryRepository
from lighthouse.capabilities import CapabilityRegistry
from lighthouse.kernel import OperationKernel
from lighthouse.models import TargetKind, ExecutionResult, OperationRequest
from lighthouse.code_foundry import CodeAction, CodeActionKind, KernelCodeActionExecutor
import asyncio


def setup_kernel():
    repo = InMemoryRepository()
    target = repo.create_target(name="system", kind=TargetKind.SYSTEM, config={"transport": "local", "allowed_roots": ["/project"]})
    ws = repo.create_workspace(name="ws", data_target_id=None, system_target_id=target.id)
    class Executor:
        def __init__(self):
            self.calls = 0
        def execute(self, capability, target, arguments):
            self.calls += 1
            return ExecutionResult(ok=True, result={"value": self.calls})
    executor = Executor()
    kernel = OperationKernel(repo, CapabilityRegistry(), {"system": executor})
    return repo, target, ws, kernel, executor


def test_code_actions_are_run_scoped_and_receipts_are_not_reexecuted():
    repo, target, ws, kernel, executor = setup_kernel()
    action = CodeAction(id="read-1", kind=CodeActionKind.READ, arguments={"path": "a.py"})
    async def exercise():
        first = KernelCodeActionExecutor(kernel, workspace_id=ws.id, actor="operator", run_id="run-1")
        second = KernelCodeActionExecutor(kernel, workspace_id=ws.id, actor="operator", run_id="run-2")
        a = await first.execute(action)
        b = await second.execute(action)
        c = await first.execute(action)
        assert a.ok and b.ok and c.ok
        assert a.id != b.id and a.id == c.id
        assert executor.calls == 2
    asyncio.run(exercise())


def test_finalization_commits_receipt_and_terminal_event_once():
    repo, target, ws, kernel, executor = setup_kernel()
    done = kernel.submit(OperationRequest(capability="system.git.status.v1", arguments={}, actor="operator", workspace_id=ws.id))
    op = done["operation"]["id"]
    repo.finalize_operation(op, ok=True, result={"value": 1})
    assert done["receipt"]["ok"] and not done["outcome_uncertain"]
    assert len([e for e in repo.list_events(op) if e["event_type"] == "execution_succeeded"]) == 1


def test_scope_cannot_cross_run_or_expand_roots():
    repo, target, ws, kernel, executor = setup_kernel()
    op = kernel.submit(OperationRequest(capability="system.file.patch.v1", arguments={"patch": "x"}, actor="operator", workspace_id=ws.id, idempotency_key="agent:run-1:1:patch"))
    scope = {"workspace_id": ws.id, "target_id": target.id, "kernel": "system",
             "allowed_capabilities": ["system.file.patch.v1"], "allowed_roots": ["/project"]}
    run = SimpleNamespace(id="run-1", actor="operator", workspace_id=ws.id, auto_confirm=True, auto_scope=scope)
    assert live_target_allows(kernel, run, op)
    run.id = "run-2"
    assert not live_target_allows(kernel, run, op)
    run.id = "run-1"
    target.config["allowed_roots"].append("/outside")
    assert not live_target_allows(kernel, run, op)
