from __future__ import annotations

from io import StringIO

from rich.console import Console

from lighthouse.execution_observability import ExecutionObservatoryTerminal
from lighthouse.run_permissions import CONVERSATION_SCOPE, conversation_approval_summary


def _render(capability, arguments, *, workspace=None, compact=True, width=96):
    output = StringIO()
    terminal = ExecutionObservatoryTerminal(
        Console(file=output, width=width, color_system=None), compact=compact,
    )
    pending = {
        "operation": {
            "id": "operation-fixture-id",
            "target_id": "target-fixture-id",
            "capability": capability,
            "kernel": "system",
            "envelope": {"arguments": arguments},
        },
    }
    if workspace:
        pending["auto_scope_kind"] = CONVERSATION_SCOPE
        pending["auto_summary"] = conversation_approval_summary([workspace])
    terminal.confirmation(pending)
    return output.getvalue()


def test_shell_shows_the_full_command_and_only_one_copy_of_the_workspace():
    project = r"C:\work\[fixture]"
    command = r"python .\check.py --filter '[slow]' && python .\report.py --all"
    text = _render(
        "opencode.shell",
        {"action": "shell", "resources": [command], "command": command, "workdir": project},
        workspace=project,
    )

    assert text.splitlines()[0] == "Run terminal command"
    assert text.count(command) == 1
    assert text.count(project) == 1
    assert "Working folder" in text
    assert "operating-system account's permissions" in " ".join(text.split())
    assert "/auto off" in text
    for machine_label in ("opencode.shell", "operation-fixture-id", "target-fixture-id", "FROZEN ARGUMENTS"):
        assert machine_label not in text


def test_shell_wraps_without_truncating_or_printing_terminal_control_characters():
    command = "echo " + "x" * 180 + " end\x1b[0m"
    text = _render("system.shell.exec.v1", {"command": command, "cwd": "."}, width=28)

    assert text.count("x") == 181  # The escaped control character is shown as \x1b.
    assert "end\\x1b[0m" in text
    assert "\x1b" not in text
    assert "…" not in text


def test_file_approval_shows_paths_overwrite_and_distinct_conversation_root():
    path = r"C:\work\project\中文 file.txt"
    text = _render(
        "system.file.write.v1", {"path": path, "overwrite": True, "content": "first\nsecond"},
        workspace=r"C:\work",
    )

    assert text.startswith("Write file\n")
    assert f"Path  {path}\n" in text
    assert "Overwrite  true" in text
    assert "Content  first\nsecond\n" in text
    assert "Workspace  C:\\work\n" in text


def test_patch_is_literal_and_compact_file_preview_points_to_full_detail():
    patch = "--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-before\n+after"
    text = _render("system.file.patch.v1", {"patch": patch, "cwd": "C:/project", "check": True})
    assert text.startswith("Apply patch\n")
    assert patch in text
    assert "Check  true" in text

    content = "start of body\n" + "x" * 180 + "\nfinal body marker"
    arguments = {"path": "note.txt", "content": content}
    compact = _render("system.file.write.v1", arguments)
    detailed = _render("system.file.write.v1", arguments, compact=False)
    assert "start of body" in compact
    assert f"{len(content)} characters" in compact
    assert "/view detailed shows the full content" in compact
    assert "final body marker" not in compact
    assert "final body marker" in detailed
    assert "operation-fixture-id" in detailed
    assert "target-fixture-id" in detailed
