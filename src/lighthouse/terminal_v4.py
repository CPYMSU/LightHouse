from __future__ import annotations

from pathlib import Path
import getpass
import os
import shlex
import sys
from urllib.parse import urlencode
from typing import Any

from . import cli as legacy
from . import terminal as base
from . import terminal_v2 as durable
from .execution_observability import ExecutionObservatoryTerminal as ObservatoryTerminal
from .instances import lighthouse_home
from .work_intensity import normalize_intensity, resolve_intensity


AUTO_MODE_KEY = "auto_mode"
OBSERVE_MODE_KEY = "observe_mode"
WORK_INTENSITY_KEY = "work_intensity"
TERMINAL_VIEW_KEY = "terminal_view"
_OBSERVE_MODES = {"off", "focus", "balanced", "verbose"}


def auto_mode_enabled(config: dict[str, Any]) -> bool:
    """Whether permission cards offer the engine's Auto option."""
    return bool(config.get(AUTO_MODE_KEY, True))


def observe_mode(config: dict[str, Any]) -> str:
    value = str(config.get(OBSERVE_MODE_KEY) or "balanced").strip().lower()
    return value if value in _OBSERVE_MODES else "balanced"


def terminal_view(config: dict[str, Any]) -> str:
    value = str(config.get(TERMINAL_VIEW_KEY) or "").strip().lower()
    return "detailed" if value == "detailed" else "simple"


def _terminal_for_config(config: dict[str, Any], *, console=None) -> ObservatoryTerminal:
    return ObservatoryTerminal(
        console=console,
        observe_mode=observe_mode(config),
        compact=terminal_view(config) == "simple",
    )


def _view_command(argument: str, *, config: dict[str, Any], ui: ObservatoryTerminal) -> None:
    requested = argument.strip().lower()
    if requested in {"simple", "detailed"}:
        config[TERMINAL_VIEW_KEY] = requested
        base._save(config)
        ui.compact = requested == "simple"
    elif requested not in {"", "status"}:
        ui.notice("View", "Use /view simple or /view detailed.", tone="amber")
        return
    ui.notice("View", f"Current view is {terminal_view(config)}.", tone="cyan")


def _help_command(ui: ObservatoryTerminal, *, compact: bool) -> None:
    if compact:
        ui.notice(
            "Commands",
            "/new  Start a new conversation\n"
            "/init desktop  Use your Desktop as the workspace\n"
            "/view simple|detailed  Choose the display\n"
            "/status  Check LightHouse\n"
            "/resume [ID]  Reopen a run\n"
            "/interrupt [ID]  Stop an OpenCode run\n"
            "/login  Choose a model provider and model\n"
            "/model-key  Replace the model API key\n"
            "/database  Check storage and optional PostgreSQL\n"
            "/history [query]  Find saved local runs\n"
            "/exit  Close LightHouse",
            tone="cyan",
        )
        return
    ui.help()
    ui.notice(
        "Run commands",
        "/view simple|detailed  Choose the display\n"
        "/observe off|focus|balanced|verbose  Set activity detail\n"
        "/intensity quick|balanced|advanced|extreme  Set work depth\n"
        "/agents  Show specialist activity\n"
        "/tokens  Show token usage\n"
        "/cognition  Show the latest Run state\n"
        "/steer <direction>  Give the latest Run new direction\n"
        "/auto on|off  Enable or hide Run-wide authorization at the first action\n"
        "/database  Check storage and optional PostgreSQL\n"
        "/history [query]  Find saved local runs\n"
        "/login  Choose a model provider and model\n"
        "/model-key  Replace the model API key",
        tone="cyan",
    )


def work_intensity(config: dict[str, Any]) -> str:
    try:
        return normalize_intensity(config.get(WORK_INTENSITY_KEY) or "balanced")
    except ValueError:
        return "balanced"


def set_auto_mode(
    config: dict[str, Any],
    enabled: bool,
    *,
    ui: ObservatoryTerminal | None = None,
) -> bool:
    config[AUTO_MODE_KEY] = bool(enabled)
    base._save(config)
    if ui is not None:
        scope = "conversation" if config.get("active_database_mode") in {"basic", "sqlite"} else "run"
        ui.notice(
            "AUTO MODE",
            (
                f"Enabled. LightHouse offers approval for the {scope} at the first eligible action."
                if enabled
                else "Disabled. Each governed operation asks for exact one-time permission."
            ),
            tone="green" if enabled else "cyan",
        )
    return bool(enabled)


def set_observe_mode(
    config: dict[str, Any],
    mode: str,
    *,
    ui: ObservatoryTerminal | None = None,
) -> str:
    requested = str(mode or "balanced").strip().lower()
    if requested not in _OBSERVE_MODES:
        raise ValueError("observe mode must be off, focus, balanced or verbose")
    config[OBSERVE_MODE_KEY] = requested
    base._save(config)
    if ui is not None:
        ui.set_observe_mode(requested)
    return requested


def set_default_intensity(
    config: dict[str, Any],
    intensity: str,
    *,
    ui: ObservatoryTerminal | None = None,
) -> str:
    policy = resolve_intensity(intensity)
    config[WORK_INTENSITY_KEY] = policy.name
    base._save(config)
    if ui is not None:
        ui.notice(
            "WORK INTENSITY",
            (
                f"{policy.name.upper()} — reasoning {policy.reasoning_effort.upper()}, "
                f"context {policy.context_depth.upper()}, verification {policy.verification_depth.upper()}, "
                f"Agent parallelism hint {policy.parallelism_hint}."
            ),
            tone="green" if policy.name in {"advanced", "extreme"} else "cyan",
        )
    return policy.name


def _auto_command(
    argument: str,
    *,
    config: dict[str, Any],
    ui: ObservatoryTerminal,
) -> None:
    requested = str(argument or "status").strip().lower()
    if requested in {"", "status"}:
        scope = "this conversation" if config.get("active_database_mode") in {"basic", "sqlite"} else "this run"
        ui.notice(
            "AUTO MODE",
            (
                f"ON — LightHouse can offer approval for {scope}"
                if auto_mode_enabled(config)
                else "OFF — allow each governed operation once"
            ),
            tone="green" if auto_mode_enabled(config) else "cyan",
        )
        return
    if requested in {"on", "enable", "enabled", "1", "true"}:
        set_auto_mode(config, True, ui=ui)
        return
    if requested in {"off", "disable", "disabled", "0", "false"}:
        set_auto_mode(config, False, ui=ui)
        return
    ui.notice("AUTO MODE", "Use /auto on, /auto off or /auto status.", tone="amber")


def _observe_command(
    argument: str,
    *,
    config: dict[str, Any],
    ui: ObservatoryTerminal,
) -> None:
    requested = str(argument or "status").strip().lower()
    if requested in {"", "status"}:
        ui.notice(
            "OBSERVE MODE",
            f"{observe_mode(config).upper()} — use /observe off|focus|balanced|verbose",
            tone="cyan",
        )
        return
    try:
        set_observe_mode(config, requested, ui=ui)
    except ValueError as exc:
        ui.notice("OBSERVE MODE", str(exc), tone="amber")


def _intensity_command(
    argument: str,
    *,
    config: dict[str, Any],
    ui: ObservatoryTerminal,
    client: legacy.Client | None = None,
    run_id: str | None = None,
) -> None:
    requested = str(argument or "status").strip().lower()
    if requested in {"", "status"}:
        policy = resolve_intensity(work_intensity(config))
        ui.notice(
            "WORK INTENSITY",
            (
                f"{policy.name.upper()} — reasoning {policy.reasoning_effort.upper()}, "
                f"context {policy.context_depth.upper()}, verification {policy.verification_depth.upper()}\n"
                "Use /intensity quick|balanced|advanced|extreme. Intensity controls work depth; "
                "Observe controls display detail; Auto controls permission prompts."
            ),
            tone="cyan",
        )
        return
    try:
        selected = set_default_intensity(config, requested, ui=ui)
    except ValueError as exc:
        ui.notice("WORK INTENSITY", str(exc), tone="amber")
        return
    active_run_id = str(run_id or config.get("last_run_id") or "").strip()
    if client is None or not active_run_id:
        return
    actor = str(config.get("actor") or getpass.getuser())
    try:
        snapshot = client.request(
            "POST",
            f"/v1/agent/runs/{active_run_id}/intensity",
            {"actor": actor, "intensity": selected},
        )
    except Exception:
        return
    effective = snapshot.get("work_intensity") if isinstance(snapshot, dict) else {}
    ui.notice(
        "RUN INTENSITY UPDATED",
        f"Run {active_run_id[:12]} now uses {str((effective or {}).get('selected') or selected).upper()} preferences from its next model decision.",
        tone="green",
    )


def _steer_run(
    client: legacy.Client,
    config: dict[str, Any],
    ui: ObservatoryTerminal,
    *,
    run_id: str,
    message: str,
) -> dict[str, Any] | None:
    run_id = str(run_id or "").strip()
    message = str(message or "").strip()
    if not run_id:
        ui.notice("STEER", "No Run ID is available. Start a Run or provide one explicitly.", tone="amber")
        return None
    if not message:
        ui.notice("STEER", "Provide a concrete direction for the active Run.", tone="amber")
        return None
    actor = str(config.get("actor") or getpass.getuser())
    with ui.busy("COGNITIVE CONTINUITY / APPLY USER DIRECTION"):
        snapshot = client.request(
            "POST",
            f"/v1/agent/runs/{run_id}/direction",
            {"actor": actor, "message": message},
        )
    ui.notice(
        "DIRECTION ACCEPTED",
        "The direction is durable and has priority over the previous strategy on the next model decision.",
        tone="green",
    )
    return snapshot


def run_task(
    task: str,
    *,
    auto_confirm: bool = False,
    auto_mode: bool | None = None,
    intensity: str | None = None,
    client: legacy.Client | None = None,
    config: dict[str, Any] | None = None,
    ui: ObservatoryTerminal | None = None,
    new_conversation: bool = False,
    project_path: Path | None = None,
) -> int:
    task = str(task or "").strip()
    if not task:
        raise legacy.CLIError("task cannot be empty")
    if config is None:
        _path, config = base._config()
    new_conversation = new_conversation or bool(config.get("new_conversation_pending"))
    selected_intensity = normalize_intensity(intensity or work_intensity(config))
    policy = resolve_intensity(selected_intensity)
    if ui is None or not hasattr(ui, "set_observe_mode"):
        ui = _terminal_for_config(config, console=ui.console if ui is not None else None)
    compact = terminal_view(config) == "simple"
    ui.set_observe_mode(observe_mode(config), announce=False)
    client = client or base._client(config)
    with ui.busy("Opening workspace" if compact else "WORKSPACE / RESOLVE KERNELS + COGNITIVE FIELD"):
        base.ensure_workspace(client, config, project_path or Path.cwd())
    durable._scan_memory(client, config, ui)
    if config.get("active_storage_warning") and not config.get("storage_warning_shown"):
        ui.notice("Storage", str(config["active_storage_warning"]), tone="amber")
        config["storage_warning_shown"] = True
    actor = str(config.get("actor") or getpass.getuser())
    if not compact:
        ui.task_banner(task)
        ui.notice(
            "WORK INTENSITY",
            (
                f"{policy.name.upper()} · REASONING {policy.reasoning_effort.upper()} · "
                f"AGENTS ADAPTIVE/{policy.parallelism_hint} · VERIFY {policy.verification_depth.upper()}"
            ),
            tone="cyan",
        )
    with ui.busy("Working…" if compact else "BRAIN / START RUN"):
        snapshot = client.request(
            "POST",
            "/v1/agent/runs",
            {
                "task": task,
                "workspace_id": config["workspace"],
                "actor": actor,
                "mode": config.get("mode") or "auto",
                "max_steps": min(policy.initial_main_steps, 64),
                "auto_confirm": bool(auto_confirm),
                "conversation_id": None if new_conversation else config.get("conversation_id"),
                "new_conversation": bool(new_conversation),
                "work_intensity": policy.name,
            },
        )
    run = snapshot.get("run") if isinstance(snapshot.get("run"), dict) else {}
    if run.get("id"):
        config["last_run_id"] = run["id"]
    conversation = snapshot.get("conversation") if isinstance(snapshot.get("conversation"), dict) else {}
    if conversation.get("id"):
        config["conversation_id"] = conversation["id"]
        config.pop("new_conversation_pending", None)
    base._save(config)
    snapshot = durable._drive_run(
        client,
        snapshot,
        actor=actor,
        ui=ui,
        auto_mode_available=(auto_mode_enabled(config) if auto_mode is None else bool(auto_mode)),
    )
    conversation = snapshot.get("conversation") if isinstance(snapshot.get("conversation"), dict) else {}
    if conversation.get("id"):
        config["conversation_id"] = conversation["id"]
        base._save(config)
    return 0


def _show_agents(client, config: dict[str, Any], ui: ObservatoryTerminal) -> None:
    run_id = str(config.get("last_run_id") or "")
    if not run_id:
        ui.notice("AGENTS", "No Run has been started in this terminal yet.", tone="cyan")
        return
    with ui.busy("AGENT FIELD / LOAD"):
        payload = client.request("GET", f"/v1/agent/runs/{run_id}/agents")
    ui.agents(payload)


def _show_tokens(client, config: dict[str, Any], ui: ObservatoryTerminal) -> None:
    run_id = str(config.get("last_run_id") or "")
    if not run_id:
        ui.notice("TOKENS", "No Run has been started in this terminal yet.", tone="cyan")
        return
    with ui.busy("TOKEN RECEIPTS / LOAD"):
        try:
            payload = client.request("GET", f"/v1/agent/runs/{run_id}/usage")
        except legacy.CLIError as exc:
            ui.error(str(exc))
            return
    ui.tokens(payload)


def _show_cognition(client, config: dict[str, Any], ui: ObservatoryTerminal) -> None:
    run_id = str(config.get("last_run_id") or "")
    if not run_id:
        ui.notice("COGNITION", "No Run has been started in this terminal yet.", tone="cyan")
        return
    with ui.busy("COGNITIVE CONTINUITY / LOAD"):
        payload = client.request("GET", f"/v1/agent/runs/{run_id}/cognition")
    ui.cognition(payload)
    intensity = payload.get("work_intensity") if isinstance(payload, dict) else {}
    if intensity:
        ui.notice(
            "RUN INTENSITY",
            str(intensity.get("selected") or "balanced").upper(),
            tone="cyan",
        )


def interactive() -> int:
    _path, settings = base._config()
    config = base.TerminalWindow(settings)
    ui = _terminal_for_config(config)
    client = base._client(config)
    current_project = Path.cwd().resolve()
    with ui.busy("Opening workspace" if terminal_view(config) == "simple" else "WORKSPACE / BIND SYSTEM + DESKTOP"):
        base.ensure_workspace(client, config, current_project)
    durable._scan_memory(client, config, ui)
    base._redraw(ui, config)
    if config.get("active_storage_warning"):
        ui.notice("Storage", str(config["active_storage_warning"]), tone="amber")
        config["storage_warning_shown"] = True
    if terminal_view(config) == "detailed":
        if config.get("active_database_mode") == "sqlite":
            ui.notice("LOCAL MODE", "SQLite saves conversation and operation history. Open /database for storage options.", tone="cyan")
        elif config.get("active_database_mode") == "basic":
            ui.notice("TEMPORARY MODE", "Native runs are temporary. Open /database for storage options.", tone="amber")
        _auto_command("status", config=config, ui=ui)
        _observe_command("status", config=config, ui=ui)
        _intensity_command("status", config=config, ui=ui)
    session = ui.session(lighthouse_home() / "history")
    while True:
        try:
            line = ui.prompt(
                mode=str(config.get("mode") or "auto"),
                project=str(config.get("project_path") or current_project),
                session=session,
            )
        except (EOFError, KeyboardInterrupt):
            ui.console.print()
            return 0
        if not line:
            continue
        first_line = line.splitlines()[0].strip().removeprefix("› ").strip()
        if " ".join(first_line.split()) in {
            "[once] Allow once [auto] Auto-approve this Run [deny] Deny",
            "[once] Allow once [deny] Deny",
            "1 Auto-approve this Run 2 Allow this action 3 Deny",
            "1 Allow this conversation 2 Allow this action 3 Deny",
            "[1] This conversation [2] Once [3] Deny",
            "[1] This run [2] Once [3] Deny",
            "[1] Once [2] Deny",
            "1 Allow this action 2 Deny",
        }:
            ui.notice("Permission menu", "Choose a number when the permission menu is open.", tone="amber")
            continue
        if line in {"/exit", "/quit"}:
            return 0
        if line == "/clear":
            base._redraw(ui, config)
        elif line == "/help":
            _help_command(ui, compact=terminal_view(config) == "simple")
        elif line.split(maxsplit=1)[:1] == ["/view"]:
            _view_command(line[len("/view"):], config=config, ui=ui)
        elif line == "/new":
            config.pop("conversation_id", None)
            config.pop("last_run_id", None)
            config["new_conversation_pending"] = True
            ui.notice(
                "NEW CONVERSATION",
                "The next task starts a new conversation while retaining indexed long-term memory.",
                tone="cyan",
            )
        elif line == "/reindex":
            durable._scan_memory(client, config, ui, force=True)
        elif line == "/status":
            if terminal_view(config) == "detailed":
                base._redraw(ui, config)
                _auto_command("status", config=config, ui=ui)
                _observe_command("status", config=config, ui=ui)
                _intensity_command("status", config=config, ui=ui)
            base.doctor(ui=ui, config=config)
        elif line.split(maxsplit=1)[0] in {"/resume", "/interrupt"}:
            command, _, requested = line.partition(" ")
            run_id = requested.strip() or str(config.get("last_run_id") or "")
            if not run_id:
                ui.notice("Run", "Enter a Run ID.", tone="amber")
                continue
            actor = str(config.get("actor") or getpass.getuser())
            try:
                if command == "/interrupt":
                    snapshot = client.request("POST", f"/v1/agent/runs/{run_id}/interrupt", {"actor": actor})
                    ui.final(snapshot)
                else:
                    snapshot = client.request("GET", f"/v1/agent/runs/{run_id}")
                    snapshot = durable._drive_run(
                        client, snapshot, actor=actor, ui=ui, auto_mode_available=auto_mode_enabled(config),
                    )
                    run = snapshot.get("run") or {}
                    if (
                        run.get("id") == run_id
                        and run.get("actor") == actor
                        and run.get("workspace_id") == config.get("workspace")
                    ):
                        config["last_run_id"] = run_id
                        conversation_id = (snapshot.get("conversation") or {}).get("id")
                        if conversation_id:
                            config["conversation_id"] = conversation_id
                            config.pop("new_conversation_pending", None)
                        else:
                            config.pop("conversation_id", None)
            except legacy.CLIError as exc:
                ui.error(str(exc))
        elif line == "/agents":
            _show_agents(client, config, ui)
        elif line == "/tokens":
            _show_tokens(client, config, ui)
        elif line == "/cognition":
            _show_cognition(client, config, ui)
        elif line.startswith("/steer"):
            _steer_run(
                client,
                config,
                ui,
                run_id=str(config.get("last_run_id") or ""),
                message=line[len("/steer"):].strip(),
            )
        elif line.startswith("/intensity"):
            _intensity_command(
                line[len("/intensity"):].strip(),
                config=config,
                ui=ui,
                client=client,
            )
        elif line.startswith("/observe"):
            _observe_command(line[len("/observe"):].strip(), config=config, ui=ui)
        elif line.startswith("/auto"):
            argument = line[len("/auto"):].strip()
            conversation_id = config.get("conversation_id")
            if (
                argument.lower() in {"off", "disable", "disabled", "0", "false"}
                and conversation_id and config.get("active_database_mode") in {"basic", "sqlite"}
            ):
                try:
                    client.request(
                        "POST", f"/v1/agent/conversations/{conversation_id}/revoke-approval",
                        {"actor": str(config.get("actor") or getpass.getuser())},
                    )
                except legacy.CLIError as exc:
                    ui.error(str(exc))
                    continue
            _auto_command(argument, config=config, ui=ui)
        elif line.startswith("/capabilities"):
            base._capability_view(client, config, ui, line[len("/capabilities"):].strip())
        elif line.split(maxsplit=1)[:1] == ["/model-key"]:
            base._interactive_model_key(line, ui)
        elif line.startswith("/mode"):
            requested = line[len("/mode"):].strip().lower()
            if requested not in {"auto", "system", "data", "desktop"}:
                ui.notice("MODE", "Use /mode auto, /mode system, /mode data or /mode desktop.", tone="amber")
            else:
                config["mode"] = requested
                base._save(config)
                ui.notice("KERNEL PROFILE", f"Active mode changed to {requested.upper()}.", tone="cyan")
        elif line.startswith("/init"):
            try:
                base.init_project(line[len("/init"):].strip() or os.getcwd(), ui=ui, config=config, client=client)
            except (legacy.CLIError, OSError, ValueError) as exc:
                ui.error(str(exc))
                continue
            base._redraw(ui, config)
        elif line == "/doctor":
            base.doctor(ui=ui, config=config)
        elif line == "/history" or line.startswith("/history "):
            try:
                q = line[len("/history"):].strip()
                params = urlencode({"workspace_id": config["workspace"], "actor": str(config.get("actor") or getpass.getuser()), "q": q, "limit": 30})
                result = client.request("GET", "/v1/local/history?" + params)
                rows = []
                for item in result.get("items", []):
                    run = item.get("run") or {}
                    run_id = run.get("id") or item.get("last_run_id")
                    label = str(run.get("task") or item.get("last_task") or "Conversation").replace("\n", " ")[:120]
                    if run_id:
                        rows.append(f"{run_id}  {label}")
                ui.notice("Saved local runs", "\n".join(rows) + "\nUse /resume RUN_ID to reopen." if rows else "No matching runs.", tone="cyan")
            except legacy.CLIError as exc:
                ui.error(str(exc))
        elif line == "/database":
            try:
                database = client.request("GET", "/v1/admin/database")
                ui.notice(f"DATABASE / {database['state'].upper()}", database["next_step"], tone="cyan")
            except legacy.CLIError as exc:
                ui.error(str(exc))
        elif line == "/login":
            try:
                base.login(ui=ui)
                _path, updated = base._config()
                client = base._client(updated)
                for key in ("url", *base._MODEL_PROFILE_KEYS):
                    if key in updated:
                        config[key] = updated[key]
                    else:
                        config.pop(key, None)
            except (legacy.CLIError, OSError, ValueError) as exc:
                ui.error(str(exc))
        elif line.startswith("/receipt "):
            operation_id = line.split(maxsplit=1)[1]
            with ui.busy("RECEIPT / LOAD"):
                receipt = client.request("GET", f"/v1/operations/{operation_id}/receipt")
            ui.receipt(receipt)
        elif line.startswith("!"):
            command = line[1:].strip()
            if not command:
                ui.notice("EXACT COMMAND", "Prefix a complete lh command with !", tone="amber")
                continue
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                ui.error(str(exc))
                continue
            ui.section("EXACT COMMAND", command)
            legacy.main(argv)
        else:
            try:
                run_task(
                    line, client=client, config=config, ui=ui,
                    project_path=Path(config.get("project_path") or current_project),
                )
            except legacy.CLIError as exc:
                ui.error(str(exc))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    durable_base_main = base.main
    base._scan_memory = durable._scan_memory
    base._drive_run = durable._drive_run
    base.run_task = run_task
    base.interactive = interactive
    if argv and argv[0] == "auto":
        _path, config = base._config()
        ui = _terminal_for_config(config)
        _auto_command(" ".join(argv[1:]) if len(argv) > 1 else "status", config=config, ui=ui)
        return 0
    if argv and argv[0] == "observe":
        _path, config = base._config()
        ui = _terminal_for_config(config)
        _observe_command(" ".join(argv[1:]) if len(argv) > 1 else "status", config=config, ui=ui)
        return 0
    if argv and argv[0] == "intensity":
        _path, config = base._config()
        ui = _terminal_for_config(config)
        client = base._client(config) if config.get("url") else None
        _intensity_command(
            " ".join(argv[1:]) if len(argv) > 1 else "status",
            config=config,
            ui=ui,
            client=client,
        )
        return 0
    if argv and argv[0] == "steer":
        if len(argv) < 3:
            raise legacy.CLIError('usage: lh steer <run-id> "direction"')
        _path, config = base._config()
        ui = _terminal_for_config(config)
        client = base._client(config)
        _steer_run(client, config, ui, run_id=argv[1], message=" ".join(argv[2:]))
        return 0
    if argv[:1] != ["model-key"] and "--intensity" in argv:
        index = argv.index("--intensity")
        if index + 1 >= len(argv):
            raise legacy.CLIError("--intensity requires quick, balanced, advanced or extreme")
        selected = normalize_intensity(argv[index + 1])
        task_argv = [*argv[:index], *argv[index + 2:]]
        if task_argv and task_argv[0] not in base.LEGACY_COMMANDS and not task_argv[0].startswith("-"):
            _path, config = base._config()
            return run_task(" ".join(task_argv), intensity=selected, config=config)
    return durable_base_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
