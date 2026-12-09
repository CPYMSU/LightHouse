# Embedded local storage (2.3.0)

Fresh installs use Python's SQLite runtime; there is no PostgreSQL service, port, administrator account or database installer prerequisite. Windows and macOS preserve an explicitly enabled existing PostgreSQL connection. The server tries that configured connection first, then a separate local SQLite store if it fails. It does not transfer, reset or delete the PostgreSQL database. If local storage also cannot open, the server clearly reports temporary mode and never deletes the failed file.

## Scope

| Feature | Local SQLite | PostgreSQL |
| --- | --- | --- |
| Workspaces, targets, native Runs and steps | durable | durable |
| Operation receipts and events | durable | durable |
| Conversation history, recent context, search | durable (native; new OpenCode runs indexed) | durable |
| Backup | SQLite online backup | existing PostgreSQL administration |
| Advanced Memory Fabric, neuron learning, Agent Bus, Massive Build, business-data SQL | not yet ported | supported |

OpenCode's own session/checkpoint store remains authoritative for its external engine and is not copied into the SQLite control-plane backup. Existing OpenCode checkpoints remain in their original store and can be reopened by Run ID. Legacy in-memory state cannot be recovered after an old process has exited. Native conversation history is restored on explicit conversation continuation; a new terminal opens a new conversation.

## Layout and controls

- Default: `~/.lighthouse/data/lighthouse.sqlite3` (under LIGHTHOUSE_HOME if configured).
- Named instance: `instances/<name>/data/lighthouse.sqlite3`, isolated by default.
- `LIGHTHOUSE_SQLITE_PATH` or config `sqlite_path` selects an explicit file. Keep it on a local filesystem, not a network share. Do not intentionally share it between independent service processes until their Run scheduling/approval coordination is unified.
- `LIGHTHOUSE_STORAGE=sqlite` explicitly selects local storage; `LIGHTHOUSE_STORAGE=temporary` opts out of persistence. Existing explicit PostgreSQL configuration is otherwise respected.
- `lh database status` or `/database` explains the active storage and fallback state.
- `/history [query]` lists or searches saved runs for the current actor and workspace. `/resume RUN_ID` reopens one.
- `lh database backup [PATH]` uses SQLite's online backup API, creates a separate file, and refuses to overwrite an existing file. Back up the OpenCode session store separately if used.

## Reliability and limits

WAL and a busy timeout allow concurrent reads. Short BEGIN IMMEDIATE transactions serialize writes across connections; no model call or file operation runs inside the database transaction. Operation claims are atomic, idempotency keys are unique, and final receipt/status/event are committed together. Native conversation Auto grants remain process-local and are not regranted from persisted history. A database transaction cannot make an arbitrary OS action exactly-once across a process crash; an operation without a receipt must be treated as uncertain.

The local backend is a first migration slice, not PostgreSQL feature parity. Advanced services retain their existing interfaces and PostgreSQL implementations until dedicated embedded implementations and compatibility tests are available.
