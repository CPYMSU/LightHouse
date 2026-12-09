# Unified Runtime foundation

Version 2.2.0 introduces a common Run coordinator and composed service bundle while retaining compatible engine backends and existing persistence. The coordinator is the public lifecycle boundary for the HTTP API; `/v1/admin/runtime` reports available capabilities. Basic native memory remains in-process, Basic OpenCode retains its local store, and PostgreSQL mode enables shared persistent intelligence. No unavailable service is emulated.

## Authority and evidence

- Native and CodeFoundry Run actions use Run-bound operation keys and the same explicit scope checks. Configuration flags do not grant authority.
- CodeFoundry pauses at pending Kernel operations. The durable action journal restores the exact requested action, observations and evidence after approval. Operation keys return existing receipts instead of reapplying changes.
- A failed patch or empty evidence cannot produce VERIFIED. Patch checks do not advance the evidence generation.
- PostgreSQL finalizes receipts, terminal status and terminal events in one transaction. If an external operation has an unknown outcome, it remains running/uncertain rather than being blindly replayed. Atomic exactly-once execution across the operating system and PostgreSQL is not claimed.
- External engine permissions remain adapter-mediated; a native scope is not a Codex session grant.
- Terminal windows keep new-conversation intent in their own window state instead of monkey-patching the shared settings writer.

## Migration boundary

No schema or user-data migration is required. Existing API shapes and installers remain compatible. New work should target RuntimeCoordinator and RuntimeServices. Legacy Brain MRO, OpenCode/Codex storage and sandbox enforcement, physical-operation recovery, semantic engine selection and a global connection pool remain separate migration work. The engine adapters do not yet share a single physical sandbox. A real provider, multi-instance and crash-injection acceptance suite is needed before asserting production-grade parity.
