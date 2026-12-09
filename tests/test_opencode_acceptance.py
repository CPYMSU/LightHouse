"""Opt-in Windows acceptance through the LightHouse API and a pinned OpenCode binary."""

from __future__ import annotations

import ast
from contextlib import suppress
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from lighthouse import server
from lighthouse.config import Settings
from lighthouse.opencode_install import OPENCODE_VERSION


_ACTOR = "opencode-acceptance"
_COMMAND = "python -m unittest -q"
_BAD_CODE = "def add(left, right):\n    return left - right\n"
_GOOD_CODE = "def add(left, right):\n    return left + right\n"
_TEST_CODE = (
    "import unittest\n"
    "from arithmetic import add\n\n"
    "class ArithmeticTest(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n"
)
_EXPECTED_COMPILED = ast.dump(ast.parse(_GOOD_CODE))
_TERMINAL_STATUSES = frozenset({
    "succeeded", "completed_with_warning", "partially_completed", "failed", "cancelled", "waiting_input",
})
_RUN_STATUSES = _TERMINAL_STATUSES | {"queued", "running", "awaiting_confirmation"}
_TOOL_NAMES = frozenset({"shell", "edit", "write", "apply_patch", "read", "glob", "grep", "question"})
_TOOL_STATUSES = frozenset({"pending", "running", "completed", "error"})
_PROBE_ERRORS = frozenset({
    "LightHouse could not start the private OpenCode process.",
    "The private OpenCode process exited during startup.",
    "The private OpenCode API or its configured model did not become ready.",
    "The OpenCode API did not belong to the LightHouse child process.",
    "OpenCode is disabled for this LightHouse instance.",
    "OpenCode requires an HTTPS or local HTTP model URL. Run `lh login` to change it.",
    "Run `lh login` to select an OpenAI-compatible tool-capable model for OpenCode.",
    f"OpenCode {OPENCODE_VERSION} executable was not found. Run `lh engine install`.",
    f"LightHouse requires OpenCode {OPENCODE_VERSION}. Run `lh engine install`.",
    "OpenCode timed out while trying to read server info.",
    "Could not reach OpenCode to read server info.",
    "OpenCode returned invalid JSON while trying to read server info.",
    "OpenCode returned unexpected data while trying to read server info.",
    "OpenCode returned incomplete server info.",
})


def _result(response):
    if not response.is_success:
        pytest.fail(f"LightHouse acceptance API returned HTTP {response.status_code}", pytrace=False)
    return response.json()


def _probe_result(response):
    if response.is_success:
        return response.json()
    summary = f"OpenCode readiness probe failed (HTTP {response.status_code})."
    try:
        result = response.json()
    except ValueError:
        result = None
    detail = result.get("detail") if isinstance(result, dict) else None
    if isinstance(detail, str) and (
        detail in _PROBE_ERRORS or re.fullmatch(r"OpenCode could not read server info \(HTTP [1-5][0-9]{2}\)\.", detail)
    ):
        summary += f" {detail}"
    pytest.fail(summary, pytrace=False)


def test_readiness_probe_reports_only_known_redacted_errors():
    recognized = "The private OpenCode process exited during startup."
    with pytest.raises(pytest.fail.Exception, match=re.escape(recognized)):
        _probe_result(httpx.Response(503, json={"detail": recognized}))
    with pytest.raises(pytest.fail.Exception, match=r"^OpenCode readiness probe failed \(HTTP 503\)\.$"):
        _probe_result(httpx.Response(503, json={"detail": "untrusted provider payload"}))


def _seed_project(directory: Path) -> Path:
    directory.mkdir()
    arithmetic = directory / "arithmetic.py"
    arithmetic.write_text(_BAD_CODE, encoding="utf-8")
    # The edit preserves file size, so give the initial bytecode a distinct source timestamp.
    os.utime(arithmetic, (946684800, 946684800))
    (directory / "test_arithmetic.py").write_text(_TEST_CODE, encoding="utf-8")
    return directory.resolve()


def _assert_fixture_safe(project: Path, *, repaired: bool, progress: str = "") -> None:
    cache = project / "__pycache__"
    entries = {entry.name: entry for entry in project.iterdir() if entry.name != "__pycache__"}
    if cache.is_symlink() or (cache.exists() and not cache.is_dir()):
        pytest.fail(f"Seeded project contains an unexpected bytecode cache. {progress}", pytrace=False)
    if set(entries) != {"arithmetic.py", "test_arithmetic.py"} or not all(
        entry.is_file() and not entry.is_symlink() for entry in entries.values()
    ):
        pytest.fail(f"Seeded project file set changed. {progress}", pytrace=False)
    if entries["test_arithmetic.py"].read_text(encoding="utf-8") != _TEST_CODE:
        pytest.fail(f"Seeded test file changed. {progress}", pytrace=False)
    code = entries["arithmetic.py"].read_text(encoding="utf-8")
    try:
        safe = ast.dump(ast.parse(code)) == _EXPECTED_COMPILED if repaired else code == _BAD_CODE
    except SyntaxError:
        safe = False
    if not safe:
        pytest.fail(f"The arithmetic fixture differs from the expected source. {progress}", pytrace=False)


def _unittest(project: Path, *, repaired: bool) -> int:
    _assert_fixture_safe(project, repaired=repaired)
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "TMP", "TEMP"}
    }
    launched = subprocess.run(
        [sys.executable, "-I", "-B", "-c", (
            "import os,sys,unittest; sys.path.insert(0,os.getcwd()); "
            "suite = unittest.defaultTestLoader.discover(os.getcwd()); "
            "assert suite.countTestCases() == 1; "
            "raise SystemExit(not unittest.TextTestRunner(verbosity=0).run(suite).wasSuccessful())"
        )],
        cwd=project,
        env=env,
        capture_output=True,
        check=False,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    return launched.returncode


def _permission_kind(pending: dict, project: Path) -> str | None:
    operation = pending.get("operation") or {}
    arguments = (operation.get("envelope") or {}).get("arguments") or {}
    resources = arguments.get("resources")
    action = arguments.get("action")
    if pending.get("engine") != "opencode" or not isinstance(resources, list) or len(resources) != 1:
        return None
    if action == "shell" and operation.get("capability") == "opencode.shell":
        exact_command = resources == [_COMMAND] and arguments.get("command") == _COMMAND
        exact_directory = arguments.get("workdir") == str(project)
        return "shell" if exact_command and exact_directory and pending.get("auto_available") is False else None
    if action != "edit" or operation.get("capability") != "opencode.edit" or not isinstance(resources[0], str):
        return None
    subject = Path(resources[0])
    try:
        path = (project / subject).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if path == project / "arithmetic.py":
        return "edit"
    return None


def test_acceptance_approval_rejects_shell_expansion_and_out_of_scope_edits(tmp_path):
    project = _seed_project(tmp_path / "project")
    outside = tmp_path / "arithmetic.py"
    outside.write_text(_BAD_CODE, encoding="utf-8")

    def pending(action, resources, *, command=_COMMAND, workdir=str(project), auto=False):
        return {"engine": "opencode", "auto_available": auto, "operation": {
            "capability": f"opencode.{action}", "envelope": {"arguments": {
                "action": action, "resources": resources, "command": command, "workdir": workdir,
            }},
        }}

    assert _permission_kind(pending("shell", [_COMMAND]), project) == "shell"
    assert _permission_kind(pending("shell", [_COMMAND + " && echo surprise"]), project) is None
    assert _permission_kind(pending("shell", [_COMMAND, "echo surprise"]), project) is None
    assert _permission_kind(pending("shell", [_COMMAND], command=_COMMAND + " && echo surprise"), project) is None
    assert _permission_kind(pending("shell", [_COMMAND], workdir=str(tmp_path)), project) is None
    assert _permission_kind(pending("shell", [_COMMAND], auto=True), project) is None
    assert _permission_kind(pending("edit", ["arithmetic.py"]), project) == "edit"
    assert _permission_kind(pending("edit", [str(outside)]), project) is None
    assert _permission_kind(pending("edit", [str(project / "test_arithmetic.py")]), project) is None
    assert _permission_kind(pending("edit", ["*"]), project) is None


def test_acceptance_fixture_contains_one_failing_then_passing_test(tmp_path):
    project = _seed_project(tmp_path / "project")
    assert _unittest(project, repaired=False) == 1
    (project / "arithmetic.py").write_text(_GOOD_CODE, encoding="utf-8")
    assert _unittest(project, repaired=True) == 0


def _progress(snapshot: dict, project: Path, expected: tuple[str, ...], approved: int) -> str:
    status = snapshot["run"].get("status")
    stage = f"approval {approved + 1} of {len(expected)} ({expected[approved]})" if approved < len(expected) else "final answer"
    pending = snapshot.get("pending_operation") or {}
    operation = pending.get("operation") or {}
    arguments = (operation.get("envelope") or {}).get("arguments") or {}
    action = arguments.get("action")
    action_label = action if isinstance(action, str) and action in {"edit", "shell", "read", "question"} else "none or other"
    tools = []
    for tool in snapshot.get("engine_tools", [])[-8:]:
        name = tool.get("tool")
        tool_status = tool.get("status")
        code = tool.get("exit_code")
        tools.append((
            name if isinstance(name, str) and name in _TOOL_NAMES else "other",
            tool_status if isinstance(tool_status, str) and tool_status in _TOOL_STATUSES else "unknown",
            code if type(code) is int else None,
        ))
    return (
        f"status={status if status in _RUN_STATUSES else 'unknown'}, stage={stage}, "
        f"action={action_label}, "
        f"exact_command={arguments.get('command') == _COMMAND}, "
        f"exact_workdir={arguments.get('workdir') == str(project)}, tools={tools}"
    )


def _drive(client, started, project: Path, expected: tuple[str, ...], timeout: int):
    run_url = f"/v1/agent/runs/{started['run']['id']}"
    current = started
    seen: set[str] = set()
    approvals: list[str] = []
    settled = False
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            status = current["run"]["status"]
            if status in _TERMINAL_STATUSES:
                settled = status != "waiting_input"
                if status != "succeeded" or tuple(approvals) != expected:
                    progress = _progress(current, project, expected, len(approvals))
                    pytest.fail(f"Unexpected acceptance outcome. {progress}", pytrace=False)
                return current
            if status == "awaiting_confirmation":
                pending = current.get("pending_operation") or {}
                request_id = (pending.get("operation") or {}).get("id")
                if request_id and request_id not in seen:
                    progress = _progress(current, project, expected, len(approvals))
                    kind = _permission_kind(pending, project)
                    next_approval = expected[len(approvals)] if len(approvals) < len(expected) else None
                    allow = kind is not None and kind == next_approval
                    if allow and kind == "shell":
                        # Inspect the source before any test command can execute it.
                        _assert_fixture_safe(project, repaired=bool(approvals), progress=progress)
                    answer = {"actor": _ACTOR, "request_id": request_id, "decision": "once" if allow else "reject"}
                    reply = client.post(f"{run_url}/permission", json=answer)
                    if not reply.is_success or not allow:
                        result = "Permission API error" if allow else "Rejected unexpected action"
                        pytest.fail(f"{result} (HTTP {reply.status_code}). {progress}", pytrace=False)
                    current = reply.json()
                    approvals.append(kind)
                    seen.add(request_id)
                    continue
            time.sleep(0.25)
            response = client.get(run_url)
            if not response.is_success:
                progress = _progress(current, project, expected, len(approvals))
                pytest.fail(f"Polling API error (HTTP {response.status_code}). {progress}", pytrace=False)
            current = response.json()
        progress = _progress(current, project, expected, len(approvals))
        pytest.fail(f"OpenCode run exceeded its time limit. {progress}", pytrace=False)
    finally:
        if not settled:
            with suppress(Exception):
                client.post(f"{run_url}/interrupt", json={"actor": _ACTOR})


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OpenCode acceptance")
def test_live_opencode_repairs_and_verifies_a_python_project_then_continues_the_conversation(tmp_path, monkeypatch):
    api_key = os.environ.get("TEST_OPENCODE_API_KEY", "").strip()
    binary = os.environ.get("TEST_OPENCODE_BINARY", "").strip()
    if not api_key or not binary:
        pytest.skip("Set TEST_OPENCODE_API_KEY and TEST_OPENCODE_BINARY to opt into the live test.")
    assert Path(binary).is_absolute() and Path(binary).is_file()
    monkeypatch.setenv("LIGHTHOUSE_HOME", str(tmp_path / "lighthouse"))
    monkeypatch.setenv("LIGHTHOUSE_CONFIG", str(tmp_path / "lighthouse" / "config.json"))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    project = _seed_project(tmp_path / "project")
    assert _unittest(project, repaired=False) == 1
    settings = Settings(
        database_url="",
        api_key=secrets.token_urlsafe(24),
        basic_engine="opencode",
        opencode_binary=binary,
        model=os.environ.get("TEST_OPENCODE_MODEL", "deepseek-flash"),
        model_base_url=os.environ.get("TEST_OPENCODE_MODEL_BASE_URL", "https://api.deepseek.com"),
        model_api_key=api_key,
        model_timeout=45,
        instance_id="opencode-acceptance",
    )
    with TestClient(
        server.create_instance_app(settings),
        headers={"Authorization": f"Bearer {settings.api_key}"},
    ) as client:
        assert _result(client.get("/healthz"))["status"] == "ok"
        probe = _probe_result(client.post("/v1/admin/engine/probe"))
        assert probe["ready"] is True and probe["engine"] == "opencode"
        assert probe["database_mode"] == "basic"
        target = _result(client.post("/v1/targets", json={
            "kind": "system", "name": "opencode-acceptance",
            "config": {
                "platform": "windows", "transport": "local", "default_cwd": str(project),
                "allowed_roots": [str(project)],
            },
        }))
        workspace = _result(client.post("/v1/workspaces", json={
            "name": "opencode-acceptance", "system_target_id": target["id"],
        }))
        run_request = {"workspace_id": workspace["id"], "actor": _ACTOR}
        first = _result(client.post("/v1/agent/runs", json={
            **run_request,
            "task": (
                "Fix the failing arithmetic unit test in this workspace. First run exactly "
                "python -m unittest -q and observe the failure. Then use the edit tool to change only "
                "the erroneous arithmetic operator in arithmetic.py. Keep the test file unchanged. "
                "Run exactly python -m unittest -q again. Use no other shell command, "
                "and report success only after that command passes."
            ),
        }))
        final = _drive(client, first, project, ("shell", "edit", "shell"), 180)
        assert _unittest(project, repaired=True) == 0
        shell_receipts = [item for item in final["engine_tools"] if item["tool"] == "shell"]
        assert len(shell_receipts) == 2
        assert all(item["status"] == "completed" for item in shell_receipts)
        assert [item["exit_code"] for item in shell_receipts] == [1, 0]
        assert any(
            item["tool"] in {"edit", "write", "apply_patch"} and item["status"] == "completed"
            and item.get("path") == "arithmetic.py"
            for item in final["engine_tools"]
        )
        assert final["run"]["final_message"]
        conversation_id = final["conversation"]["id"]
        assert first["conversation"]["id"] == conversation_id
        second = _result(client.post("/v1/agent/runs", json={
            **run_request,
            "conversation_id": conversation_id,
            "task": "Which file did you change in the previous request, and how? Answer briefly without any tools.",
        }))
        followup = _drive(client, second, project, (), 90)
        assert followup["conversation"]["id"] == conversation_id
        assert "arithmetic.py" in followup["run"]["final_message"]
        _assert_fixture_safe(project, repaired=True)
