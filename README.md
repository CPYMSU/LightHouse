# LightHouse OS

LightHouse is an autonomous, local-first AI operating terminal. The main AI is
the highest-level decision maker: it understands the conversation, acts directly,
delegates to specialist Agents, waits for results, works in parallel, reviews them
later, or combines these strategies without a fixed workflow.

The system provides tools, context, evidence and safe execution primitives. It does
not replace the main AI's semantic judgment with keyword routing or mandatory steps.

## Local storage by default

New installations use embedded SQLite without installing or starting a database server. Local workspaces, native runs, conversation history, operation events and receipts persist in `~/.lighthouse/data/lighthouse.sqlite3`. OpenCode retains its own session engine and indexes new runs in local storage. Use `/history [query]` and `/resume RUN_ID`, `lh database status`, or `lh database backup [PATH]`. PostgreSQL remains the optional advanced backend for Memory Fabric, neuron learning, Agent Bus, business-data targets and Massive Build; those services are not yet ported to SQLite. See [Local SQLite storage](docs/SQLITE_LOCAL.md).

## Architecture

```text
User
  -> Main AI / Project Director
       -> Context Intelligence + Tool Knowledge Registry
       -> Direct capabilities
       -> Observable, elastic Agent Bus
       -> Optional Mega Project / Massive Build knowledge space
  -> Thin Operation Kernel
  -> Data / System / Desktop / Research executors
  -> immutable Operation Receipts

Background intelligence
  -> Memory Steward
  -> Research / Taste / Frontend / Backend Agents
  -> Wiring / Integration / Test / Contract Agents
  -> 24-neuron reflex field
  -> cached Context and project distillation
```

## Unified Runtime foundation

The [Unified Runtime contract](docs/UNIFIED_RUNTIME.md) describes the common lifecycle, composed services, authority and evidence migration. Use the authenticated `/v1/admin/runtime` API to inspect services and storage guarantees. Basic and PostgreSQL deployments have different persistence capabilities.

## Coding production line

The planned native coding runtime is documented in the
[CodeFoundry Blueprint](docs/CODE_FOUNDRY_BLUEPRINT.md). It defines how
LightHouse will internalise Codex-inspired coding-loop design without embedding
Codex or adopting its runtime interfaces.

## Trusted main AI

The main AI can freely decide to:

- execute a capability directly;
- search or inspect the persistent tool library;
- dispatch one or thousands of logical specialist Work Orders;
- wait for all Agents, wait only for critical Agents, continue immediately, or
  implement in parallel and review distilled results later;
- create Build Cells, contracts, Worktrees, write leases, code batches and
  integrations for very large projects;
- revise the project direction when new evidence arrives;
- ask the user only when evidence or authority genuinely requires it.

Agent Bus coordination advice is advisory. No file count, keyword or phase machine
forces the main AI to wait, plan, build or test in a particular order.

## Agent Observatory

LightHouse 1.2 makes delegated intelligence visible. During a Run the terminal shows:

- total, active, queued and completed Agents;
- each Agent's role, current task, progress and status;
- critical findings and Agent Bus waiting advice;
- this-turn and conversation Token usage;
- whether Token values came from the provider or local estimation.

```text
/agents
/tokens
```

Professional roles include:

```text
research
taste
frontend
backend
wiring-verification
integration
test-design
contract
```

Research Agents can use bounded public-web research tools. Taste Agents review
hierarchy, typography, grid, spacing, color and generic AI-template patterns.
Backend and Wiring Verification Agents distinguish static demos, mock-connected UI,
API-connected features, database-connected features and Receipt-verified behavior.

## Lazy Auto Mode

Normal conversation, explanation, research, context loading and read-only Agent work
do not display an Auto Mode card.

When an action needs permission and Auto is available, choose one of the
numbered options.

1. Auto for this run. Pressing Enter selects this option.
2. Allow this action.
3. Deny.

With Auto off, choose 1 to allow the action once or 2 to deny it. Pressing
Enter selects Deny.

A Run-scoped Auto grant is tied to the actor, Workspace, target, capability class and
allowed roots. Scope expansion asks again. `/auto on` controls whether the action-time
card offers the Run-scoped Auto choice; it never pre-authorizes every conversation.

```text
/auto on
/auto off
/auto status
```

## Receipt-preserving failure semantics

Execution outcome and natural-language response outcome are independent. If a file
was written or opened successfully and the model provider disconnects afterward,
LightHouse preserves the successful Receipt and returns:

```text
COMPLETED_WITH_WARNING
execution_status = succeeded
response_status = provider_failed
```

A provider failure can no longer erase a verified real-world operation.

## Token receipts

Every main-AI, Memory Steward and specialist-Agent model call can persist:

```text
input_tokens
output_tokens
cached_input_tokens
reasoning_tokens
total_tokens
model / provider
Run / conversation / Work Order / project
```

Provider-reported usage is preferred. When a provider omits usage, LightHouse stores
a bounded local estimate and marks it as estimated instead of presenting it as exact.

## Tool Knowledge Registry

The Capability Atlas is synchronized into PostgreSQL so the main AI and authorized
Agents can rediscover tools instead of relying on prompt memory:

```text
tools.search.v1
tools.inspect.v1
tools.recommend.v1
```

The registry stores schemas, aliases, categories, risk, confirmation mode,
requirements and examples.

## Massive Build Mode

Very large projects, including projects that cumulatively create or change tens of
thousands of lines, are built from reviewable and independently verifiable units.
They are not produced as one unreviewable model response.

```text
Build Cells
  -> versioned shared contracts
  -> isolated Git Worktrees when useful
  -> non-overlapping expiring Write Leases
  -> reviewable code batches
  -> incremental domain and project integrations
  -> continuous focused and regression testing
  -> full-stack wiring evidence
```

Key tools include:

```text
project.cell.create.v1
project.contract.create.v1
project.write_lease.acquire.v1
project.worktree.create.v1
project.batch.create.v1
project.batch.update.v1
project.integration.create.v1
project.integration.update.v1
project.wiring.verify.v1
agent.bus.wait_many.v1
agent.bus.events.v1
agent.bus.coordination.v1
```

Logical Work Orders have no product-level count ceiling. Physical concurrency is
controlled by configurable worker pools, per-role Agent capacity, durable leases and
PostgreSQL `FOR UPDATE SKIP LOCKED` claims. The default installation runs up to eight
specialist workers and can be adjusted with `LIGHTHOUSE_AGENT_WORKERS` up to 64.

Massive Build does not impose a fixed investigation, planning, implementation or test
sequence. The main AI can create only the tools and coordination structures useful
for the current project.

## Full-stack truth

Feature wiring can be persisted across:

```text
UI -> event -> API -> service -> repository -> database -> Receipt -> E2E
```

A feature is not described as real or fully connected unless suitable evidence exists.
Static or mock dashboards remain explicitly labelled as such.

## Context Intelligence

Each main-AI decision receives a compact evidence-rich bundle containing recent
complete conversation turns, older summaries, active tasks, verified facts,
uncertainties, relevant files and Receipts, available tools, Agent state, coordination
advice, project findings, Build Cells, contracts, write leases, integration state,
wiring evidence and the latest completed neuron snapshot.

Foreground reasoning does not synchronously scan repositories or process neuron ABM
work. Those tasks remain in background workers.

## Operation Kernel

Every side effect still passes through typed capabilities and the thin deterministic
Kernel, preserving:

- Workspace and Target authority;
- real address and allowed-root validation;
- immutable Operation arguments;
- action-time confirmation and scoped Auto authority;
- idempotent execution claims;
- durable Receipts and database transaction results.

The Kernel validates reality and authority. It does not decide what the user means.

## Multi-instance Kernel

In PostgreSQL mode, multiple local LightHouse instances share one PostgreSQL Data, Memory, Neuron, Tool,
Agent and Massive Build state while keeping separate ports, project bindings, logs and
conversation pointers. Database migrations are serialized with a PostgreSQL advisory
transaction lock.

```text
lh new research --project /path/to/project
lh instances
lh attach research
lh stop research
lh start research
```

## Install on macOS

Use the GitHub API entry point so installation does not depend on a working
`raw.githubusercontent.com` TLS route:

```bash
curl --http1.1 --fail --location --silent --show-error \
  --connect-timeout 20 --retry 5 --retry-delay 2 --retry-all-errors \
  -H 'Accept: application/vnd.github.raw+json' \
  'https://api.github.com/repos/CPYMSU/LightHouse/contents/install-macos.sh?ref=main' | bash
```

After the first script is received, the installer downloads to a temporary file,
validates its Bash syntax, and automatically retries both GitHub raw and API hosts.
It repairs stale LightHouse launchd state without requiring PostgreSQL. When `lh` later finds
that its configured loopback API is not listening, it wakes the platform service and
retries the original request once.

## Install on Windows PowerShell

```powershell
irm https://raw.githubusercontent.com/CPYMSU/LightHouse/main/install-windows.ps1 | iex
```

In PowerShell, change to the folder you want to work in and run `lh`.
If you still need to configure a model, run `lh login` or enter `/login` inside
LightHouse.

The installers preserve PostgreSQL data, configuration and native secret storage
during upgrades.

Fresh Windows installs start the local API with embedded SQLite; upgrades retain an explicitly enabled PostgreSQL connection. The installer
sets up OpenCode by default and reuses an existing verified managed copy. It
respects an explicitly selected native engine or custom OpenCode executable.
If OpenCode cannot be downloaded or verified, LightHouse starts with the native
engine. Run the same PowerShell installer again to retry OpenCode setup.

Use `/init desktop` to work in the current account's Desktop folder, including
a redirected Desktop.

Use `lh database status` or `/database` in the terminal to see the database
options. Run `lh database install` to set up a private PostgreSQL cluster,
`lh database install --existing` to enable a saved connection, or
`lh database install --external` to use the `LIGHTHOUSE_DATABASE_URL` in your
current PowerShell session. A successful selection applies across ordinary
restarts and upgrades. If PostgreSQL cannot start, LightHouse falls back to independent local SQLite without migrating or deleting existing PostgreSQL data. See
[Windows PostgreSQL setup](docs/WINDOWS_PRIVATE_DATABASE.md).

## Configure a model

After installation starts the local API, run `lh login` or enter `/login` in
LightHouse. Choose the provider and model by number. For a custom provider,
enter its API URL. Use your own provider key, which you can enter in the masked
prompt or reuse from the operating system's secret store.

Use `lh model-key` or `/model-key` to replace the selected provider's key, or
open the guided setup again to change providers or models.

### OpenCode engine

The Windows installer sets up OpenCode automatically. On the default Windows or
macOS Basic instance, run `lh login` and then `lh engine install` to set it up
manually. Use `lh engine probe` to check startup or `lh engine disable` to select
the native engine. To use an existing OpenCode v2.5.0 executable, run
`lh engine enable --binary PATH`.

OpenCode reuses your selected Chat Completions model. It keeps its conversations
and run checkpoints on disk without a PostgreSQL service. `/resume [ID]` reopens a
run, and `/interrupt [ID]` requests that the active OpenCode turn stop. In Basic
mode, the first approval offers access for the current conversation or for one
action. Conversation access covers workspace edits and terminal commands across
later turns in the same workspace. Commands run under your OS account. Use
`/auto off` to revoke access or `/new` to start a fresh conversation. Use
`/init desktop` to select the verified Desktop folder before editing files there.
Press a displayed number to approve or deny immediately. Esc dismisses the
approval. The detailed view includes the full frozen request.

LightHouse owns the approval policy for both Basic engines in
[`run_permissions.py`](src/lighthouse/run_permissions.py). The native task loop
lives in [`agent.py`](src/lighthouse/agent.py) and tool dispatch in
[`kernel.py`](src/lighthouse/kernel.py). These are the starting points for
changing how LightHouse plans, grants access and executes tools.

[Engine design](docs/AGENT_ENGINE_DESIGN.md) · [OpenCode release](https://github.com/anomalyco/opencode/releases/tag/v2.5.0)

## Use

Open `lh` in multiple terminals to work on separate projects in parallel. Each
window starts its own conversation and tracks its own approvals. OpenCode runs
one task at a time in the same working folder. Other windows can stay open while
that task runs.

Ask for current public information or today's headlines directly in the terminal.
LightHouse can search for public sources and return links with publication times
for news. Search works in Basic mode without a separate search API key.

```text
cd /path/to/project
lh
```

Then describe the goal naturally:

```text
Investigate this repository, use as many Agents and Build Cells as useful, decide
whether to wait for their results or work in parallel, implement the complete system,
verify every frontend-to-database path, and finish regression testing.
```

Useful commands:

```text
/help
/login
/model-key
/new
/init desktop
/reindex
/status
/agents
/tokens
/capabilities
/mode auto|system|data|desktop
/auto on|off|status
/exit
```

The terminal opens in a simple view with the LightHouse mark, a prompt,
replies, and action or approval requests. Use `/view detailed` to show the run
panels and `/view simple` to return. The choice is saved for the next session.

The filesystem and PostgreSQL remain sources of truth. Memory, indexes, Agent results,
neuron state and project knowledge improve relevance and speed but cannot expand
Target authority.

## Release version

Increment the LightHouse version for each published update. Keep
`pyproject.toml`, `src/lighthouse/__init__.py`, the Windows installer helper
URLs, and the matching release notes on the same version. Tag the tested
release commit with that version.
