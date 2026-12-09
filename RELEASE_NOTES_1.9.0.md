# LightHouse OS 1.9.0

## Windows Basic mode

- The one-line PowerShell installer prepares OpenCode v2.5.0 as the default agent engine for Windows Basic mode. It verifies the upstream release archive and selects the bundled engine before starting LightHouse.
- OpenCode runs as a private local process and uses the model selected in LightHouse. After installation, start `lh` and use `lh login` to choose a model if you have not configured one yet.
- The terminal shows the requested file action or command before approval. Shell commands require individual approval. The agent reports verification from tool results, including test exit codes.
- If the OpenCode download or verification fails, the base terminal remains available. Rerun the same PowerShell installer to retry.
- Native file operations accept absolute Windows paths within the workspace's allowed roots, including paths with non-ASCII folder names. Files outside those roots still require a workspace that authorizes their location.
- LightHouse retries temporary interruptions to its model connection. If the connection still fails, the Run reports the interruption and retains any verified writes. An inspection receipt cannot report a file write as completed.
- PostgreSQL is optional in Basic mode. Use `lh database install` when you want to add PostgreSQL-backed features.

## Upgrade

Run the standard Windows installer again to update LightHouse, then start `lh` and check that the header shows `LightHouse 1.9.0`.
