# LightHouse OS 2.3.0

- Zero-configuration local SQLite storage for new installations, preserving explicit PostgreSQL configurations.
- Persistent workspaces, runs, conversation history, operations, events and receipts.
- Local history search and online backup, with separate isolated database files by default for named instances.
- No forced PostgreSQL server install on macOS; Windows upgrades no longer disable explicitly enabled PostgreSQL.
- PostgreSQL startup fallback to SQLite, then clearly disclosed temporary mode on local storage failure.
- SQLite-backed local runtime and cross-platform regression contracts.

Advanced PostgreSQL services have not yet been migrated; see [Local SQLite storage](docs/SQLITE_LOCAL.md).
