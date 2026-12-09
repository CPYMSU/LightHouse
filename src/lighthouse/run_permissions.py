from collections.abc import Iterable


CONVERSATION_SCOPE = "conversation"
NATIVE_CONVERSATION_OPERATIONS = frozenset({
    "system.file.write.v1",
    "system.directory.create.v1",
    "system.file.patch.v1",
    "system.shell.exec.v1",
    "system.test.run.v1",
})
OPENCODE_CONVERSATION_OPERATIONS = frozenset({"edit", "shell"})


def conversation_approval_summary(roots: Iterable[str]) -> str:
    return (
        "Allow workspace edits and terminal commands throughout this conversation. "
        "Commands run with your operating-system account's permissions. "
        "Use /auto off to revoke access. Workspace: " + ", ".join(roots)
    )
