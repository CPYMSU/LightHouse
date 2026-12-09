from io import StringIO

import pytest
from rich.console import Console
from rich.prompt import Prompt

from lighthouse import terminal, terminal_entry, terminal_v4


class TerminalAPI:
    def __init__(self):
        self.targets = []
        self.workspaces = []
        self.calls = []
        self.runs = {}

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == "/v1/targets":
            if method == "GET":
                return {"items": self.targets}
            target = {"id": f"target-{len(self.targets) + 1}", **payload}
            self.targets.append(target)
            return target
        if path == "/v1/workspaces":
            if method == "GET":
                return {"items": self.workspaces, "database_mode": "postgres"}
            workspace = {"id": "workspace-1", **payload}
            self.workspaces.append(workspace)
            return workspace
        if path == "/v1/memory/scan":
            return {"queued": True}
        if method == "POST" and path == "/v1/agent/runs":
            task = payload["task"]
            run_id = f"run-{len(self.runs) + 1}"
            self.runs[run_id] = task
            return self._run(run_id, task)
        if method == "POST" and path == "/v1/operations/write-1/confirm-deferred":
            return {"operation": {"id": "write-1", "status": "running"}}
        if method == "GET" and path == "/v1/operations/write-1":
            return {"operation": {"id": "write-1", "status": "succeeded"}}
        if method == "POST" and path.startswith("/v1/agent/runs/") and path.endswith("/advance"):
            run_id = path.split("/")[-2]
            return self._run(run_id, self.runs[run_id], confirmed=True)
        pytest.fail(f"Unexpected API request: {method} {path}")

    @staticmethod
    def _run(run_id, task, *, confirmed=False):
        failed = task == "Fail the request"
        pending = task == "Write the file" and not confirmed
        status = "failed" if failed else "succeeded"
        message = "Model credential rejected. Run /model-key and try again." if failed else f"Answer for {task}."
        steps = [{"kind": "run_created", "sequence": 1, "payload": {"task": task}}]
        operation = None
        if pending:
            status = "awaiting_confirmation"
            message = None
            operation = {
                "operation": {
                    "id": "write-1",
                    "capability": "system.file.write.v1",
                    "kernel": "system",
                    "target_id": "target-1",
                    "envelope": {"arguments": {"path": "result.txt"}},
                },
            }
        else:
            steps.append({
                "kind": "run_failed" if failed else "run_completed",
                "sequence": 2,
                "payload": {"message": message},
            })
        return {
            "run": {"id": run_id, "status": status, "final_message": message},
            "conversation": {"id": "conversation-1"},
            "steps": steps,
            "pending_operation": operation,
            "agent_observatory": {
                "active": 1,
                "total": 1,
                "items": [{"id": "agent-1", "status": "running", "display_summary": "Research worker activity"}],
            },
            "token_usage": {"turn": {"calls": 1, "total_tokens": 123}, "conversation": {"total_tokens": 123}},
        }


@pytest.fixture
def terminal_flow(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    terminal.legacy.save_config(config_path, {"actor": "operator"})
    monkeypatch.setenv("LIGHTHOUSE_CONFIG", str(config_path))
    monkeypatch.chdir(tmp_path)
    api = TerminalAPI()
    monkeypatch.setattr(terminal, "_client", lambda _config: api)
    monkeypatch.setattr(terminal, "_redraw", terminal_entry._redraw)
    terminal_class = terminal_v4.ObservatoryTerminal

    def run(*lines):
        stream = StringIO()
        prompts = iter((*lines, "/exit"))

        class ScriptedTerminal(terminal_class):
            def __init__(self, console=None, **kwargs):
                super().__init__(
                    console=console or Console(file=stream, color_system=None, force_terminal=True, width=115),
                    **kwargs,
                )

            def session(self, history_path):
                return None

            def prompt(self, **kwargs):
                return next(prompts)

        monkeypatch.setattr(terminal_v4, "ObservatoryTerminal", ScriptedTerminal)
        assert terminal_v4.interactive() == 0
        return stream.getvalue()

    return run, api, config_path


def test_default_terminal_prints_one_answer_and_keeps_workspace_binding(terminal_flow):
    run, api, _ = terminal_flow

    output = run("Read the project")

    assert output.count("LightHouse") == 1
    assert output.count("Answer for Read the project.") == 1
    assert "Research worker activity" not in output
    for label in ("WORKSPACE", "WORK INTENSITY", "AGENT FIELD", "TOKENS", "RUN REQUEST", "RECEIPT-BACKED"):
        assert label not in output
    assert len(api.workspaces) == 1
    start = next(payload for method, path, payload in api.calls if method == "POST" and path == "/v1/agent/runs")
    assert start["workspace_id"] == "workspace-1"


def test_one_off_task_uses_the_same_compact_view(terminal_flow, capsys, monkeypatch):
    for name in ("run_task", "interactive", "_scan_memory", "_drive_run"):
        monkeypatch.setattr(terminal, name, getattr(terminal, name))
    assert terminal_v4.main(["Read once"]) == 0
    output = capsys.readouterr().out
    assert output.count("Answer for Read once.") == 1
    assert "RECEIPT-BACKED" not in output


def test_view_switches_live_and_restores_saved_preference(terminal_flow):
    run, _, config_path = terminal_flow

    output = run("Read in simple mode", "/view detailed", "Read in detailed mode")

    assert output.count("RUN REQUEST") == 1
    assert output.count("Answer for Read in simple mode.") == 1
    assert "Answer for Read in detailed mode." in output
    assert terminal.legacy.load_config(config_path)["terminal_view"] == "detailed"

    output = run("Read after reopening", "/view simple", "Read quietly again")

    assert output.count("RUN REQUEST") == 1
    assert "Answer for Read after reopening." in output
    assert output.count("Answer for Read quietly again.") == 1
    assert terminal.legacy.load_config(config_path)["terminal_view"] == "simple"


def test_simple_terminal_keeps_model_key_permissions_and_actionable_failures(terminal_flow, monkeypatch):
    run, api, _ = terminal_flow
    model_key_calls = []
    choices_seen = []

    def rotate_key(*, ui):
        model_key_calls.append(True)
        ui.notice("CREDENTIALS", "Model key updated in the test store.", tone="green")

    def choose_permission(*args, choices, **kwargs):
        assert "/v1/operations/write-1/confirm-deferred" not in [path for _, path, _ in api.calls]
        choices_seen.extend(choices)
        return "2"

    monkeypatch.setattr(terminal, "model_key", rotate_key)
    monkeypatch.setattr(Prompt, "ask", choose_permission)
    output = run("Write the file", "Fail the request", "/model-key", "Read again")

    assert model_key_calls == [True]
    assert choices_seen == ["1", "2", "3"]
    assert ("POST", "/v1/operations/write-1/confirm-deferred", {"actor": "operator"}) in api.calls
    assert "result.txt" in output
    assert output.count("Run /model-key and try again") == 1
    assert "Answer for Read again." in output
    assert "Model key updated in the test store." in output


def test_pasted_permission_menu_stays_out_of_task_history(terminal_flow):
    run, api, _ = terminal_flow
    transcript = (
        "› [once] Allow once  [auto] Auto-approve this Run  [deny] Deny\n"
        "PERMISSION [once/auto/deny] (once): auto\n"
        "Run-wide approval is active."
    )
    output = run(transcript, "Create an HTML file")

    assert "Choose a number when the permission menu is open." in output
    assert list(api.runs.values()) == ["Create an HTML file"]


def test_init_desktop_uses_verified_directory_in_following_task(terminal_flow, tmp_path, monkeypatch):
    run, api, config_path = terminal_flow
    desktop = tmp_path / "Redirected Desktop"
    desktop.mkdir()
    monkeypatch.setattr(terminal, "local_desktop_path", lambda: desktop)

    run("/init desktop", "Create a file on my desktop")

    assert terminal.legacy.load_config(config_path)["project_path"] == str(desktop.resolve())
    assert any(target["config"]["default_cwd"] == str(desktop.resolve()) for target in api.targets)
