from __future__ import annotations

from io import StringIO

from rich.console import Console

from lighthouse.execution_observability import ExecutionObservatoryTerminal


def _terminal(*, force_terminal: bool = False):
    output = StringIO()
    console = Console(file=output, width=100, color_system=None, force_terminal=force_terminal)
    return ExecutionObservatoryTerminal(console, compact=True), output


def test_compact_startup_and_prompt_omit_the_dashboard(monkeypatch):
    ui, output = _terminal()

    def prompt(message, *, bottom_toolbar):
        assert message == "› "
        assert bottom_toolbar is None
        return "  /help "

    class Session:
        pass

    session = Session()
    session.prompt = prompt
    ui.compact_header("C:/project", "1.8.0", basic=True)
    assert ui.prompt(mode="auto", project="C:/project", session=session) == "/help"

    def read_input(prompt):
        assert prompt.plain == "› "
        return "  yes "

    monkeypatch.setattr(ui.console, "input", read_input)
    assert ui.input_required("Use the current branch?") == "yes"
    assert output.getvalue().splitlines() == [
        "╲◆╱  LightHouse 1.8.0 · Basic mode", " ║   C:/project  ·  /help", "", "Use the current branch?",
    ]


def test_compact_run_shows_progress_once_and_a_plain_reply():
    ui, output = _terminal()
    snapshot = {
        "run": {"id": "run-1", "status": "running"},
        "agent_execution_activity": [
            {"id": 1, "role": "testing", "payload": {"label": "TEST", "status": "running"}},
        ],
        "token_usage": {"turn": {"total_tokens": 200}},
    }
    ui.task_banner("Check details")
    for _ in range(4):
        ui.render_run(snapshot)
    ui.final({"run": {"status": "succeeded", "final_message": "The check passed.\nAll files are present."}})

    assert output.getvalue().splitlines() == ["Working…", "The check passed.", "All files are present.", ""]


def test_compact_header_keeps_the_project_name_and_help_on_narrow_terminals():
    output = StringIO()
    ui = ExecutionObservatoryTerminal(Console(file=output, width=32), compact=True)
    ui.compact_header("C:/work/long/parent/with/many/segments/demo", "1.8.0")
    assert output.getvalue().splitlines() == ["╲◆╱  LightHouse 1.8.0", " ║   demo  ·  /help", ""]


def test_compact_recovery_notifies_once_when_a_fresh_conversation_is_needed():
    ui, output = _terminal()
    snapshot = {
        "engine": "opencode",
        "run": {"id": "current-run", "status": "running"},
        "steps": [{"kind": "engine_reconciled", "payload": {
            "previous_run_id": "interrupted-run", "new_conversation": True,
        }}],
    }
    seen = ui.render_run(snapshot)
    ui.render_run(snapshot, seen=seen)
    assert output.getvalue().splitlines() == [
        "Previous run interrupted. Starting a new conversation.", "Working…",
    ]


def test_compact_failure_and_warning_remain_actionable_without_duplication():
    ui, output = _terminal()
    error = "HTTP 401. Run lh model-key to replace the key."
    ui.final({"run": {"status": "failed", "final_message": "Model provider failed. " + error, "warning": error}})
    ui.final({"run": {"status": "completed_with_warning", "final_message": "The file was saved.", "warning": "Validation timed out."}})

    text = output.getvalue()
    assert text.count(error) == 1
    assert "Model provider failed." in text
    assert "The file was saved." in text
    assert "Warning  Validation timed out." in text
    assert "RECEIPT-BACKED" not in text


def test_compact_confirmation_preserves_frozen_operations_and_consent_choices(monkeypatch):
    ui, output = _terminal(force_terminal=True)
    ui.compact = False
    ui.confirmation(
        {
            "operation": {
                "id": "op-9",
                "capability": "system.file.patch.v1",
                "kernel": "system",
                "target_id": "target-1",
                "envelope": {"arguments": {"path": "C:/project/main.py", "patch": "example"}},
            }
        }
    )
    offered = []

    answers = iter(["1", "2", None])
    def choose(choices):
        offered.append(list(choices))
        return next(answers)

    monkeypatch.setattr("lighthouse.ui_v12.read_approval_key", choose)
    assert ui.permission_choice() == "auto"
    assert ui.permission_choice(conversation=True) == "once"
    assert ui.permission_choice(auto_available=False) == "deny"
    assert offered == [["1", "2", "3"], ["1", "2", "3"], ["1", "2"]]
    text = output.getvalue()
    for value in ("op-9", "system.file.patch.v1", "target-1", "C:/project/main.py", "example", "[1] This conversation"):
        assert value in text


def test_compact_mode_keeps_explicit_detail_views():
    ui, output = _terminal()
    ui.tokens({"turn": {"total_tokens": 42}, "conversation": {"total_tokens": 96}})
    assert "42 TURN" in output.getvalue()
    assert "96 CONVERSATION" in output.getvalue()
