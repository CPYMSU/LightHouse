from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys

from . import terminal as base_terminal
from . import terminal_entry
from .cli import CLIError
from .codex_engine.terminal import main as code_engine_main
from .config import Settings
from .database_setup import DatabaseSetupError, install_database
from .instances import (
    InstanceError,
    lighthouse_home,
    create_instance,
    instance_config,
    list_instances,
    start_instance,
    stop_instance,
)
from .opencode_install import OpenCodeInstallError, install_opencode, managed_opencode_path
from .warehouse_federation import (
    WarehouseFederationError,
    disable_warehouse_federation,
    pair_warehouse_device,
    warehouse_federation_status,
)


def _instance_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lh new",
        description="Start another isolated LightHouse API instance",
    )
    parser.add_argument("name", nargs="?")
    parser.add_argument("--project")
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-attach", action="store_true")
    return parser


def _warehouse_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lh warehouse",
        description="Pair and inspect Warehouse OS 2.1 federation",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    pair = subparsers.add_parser("pair", help="pair this LightHouse instance")
    pair.add_argument("origin", help="Warehouse HTTPS origin")
    pair.add_argument("pairing_code", help="one-time Warehouse pairing code")
    pair.add_argument("--label", default="LightHouse")
    pair.add_argument("--workspace", dest="workspace_id")
    subparsers.add_parser("status", help="show local federation configuration")
    subparsers.add_parser("disconnect", help="remove the local device credential")
    return parser


def _database(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="lh database", description="Check or enable optional PostgreSQL")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status", help="show the active storage backend and available options")
    backup = subparsers.add_parser("backup", help="make a consistent online SQLite backup")
    backup.add_argument("destination", nargs="?")
    install = subparsers.add_parser("install", help="enable PostgreSQL on the default Windows installation")
    source = install.add_mutually_exclusive_group()
    source.add_argument("--existing", action="store_true", help="enable the saved PostgreSQL connection")
    source.add_argument("--external", action="store_true", help="use the server in LIGHTHOUSE_DATABASE_URL")
    args = parser.parse_args(argv)
    if args.command == "install":
        print("Preparing optional PostgreSQL. This may take a few minutes.", file=sys.stderr)
        return _print_json(install_database(external=args.external, existing=args.existing))
    _, config = base_terminal._config()
    status = base_terminal._client(config).request("GET", "/v1/admin/database")
    if args.command == "backup":
        if status.get("mode") != "sqlite":
            raise CLIError("SQLite backup requires an active local SQLite instance.")
        from .sqlite_storage import SQLiteDatabase
        import sqlite3
        settings = Settings.from_env()
        if not settings.sqlite_path or not Path(settings.sqlite_path).is_file():
            raise CLIError("The active local database file could not be located.")
        target = args.destination or lighthouse_home() / "backups" / ("lighthouse-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".sqlite3")
        try:
            saved = SQLiteDatabase(settings.sqlite_path).backup(target)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise CLIError(f"SQLite backup failed: {type(exc).__name__}") from None
        return _print_json({"ok": True, "backup": str(saved)})
    return _print_json(status)


def _engine(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="lh engine", description="Configure the Basic mode execution engine")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="display the active engine and model setup")
    commands.add_parser("probe", help="check that the active engine can start")
    commands.add_parser("install", help="download and enable the verified OpenCode release")
    enable = commands.add_parser("enable", help="enable a local OpenCode executable")
    enable.add_argument("--binary")
    commands.add_parser("disable", help="switch back to the native LightHouse engine")
    args = parser.parse_args(argv or ["status"])
    path, config = base_terminal._config()
    client = base_terminal._client(config)
    if args.command == "status":
        return _print_json(client.request("GET", "/v1/admin/engine"))
    if args.command == "probe":
        return _print_json(client.request("POST", "/v1/admin/engine/probe", {}))
    if sys.platform not in {"win32", "darwin"}:
        raise CLIError("Set LIGHTHOUSE_BASIC_ENGINE and LIGHTHOUSE_OPENCODE_BINARY in the service environment, then restart it.")
    base_terminal._require_default_model_installation(config, "lh engine")
    status = client.request("GET", "/v1/admin/engine")
    engine = "native" if args.command == "disable" else "opencode"
    updated = {**config, "basic_engine": engine}
    if engine == "opencode":
        if status["database_mode"] not in {"basic", "sqlite"}:
            raise CLIError("OpenCode currently runs in Basic mode. Start a Basic instance before enabling it.")
        if not status["model_configured"]:
            raise CLIError("Run lh login to configure a model before enabling OpenCode.")
        if args.command == "install":
            print("Downloading and verifying the OpenCode release.", file=sys.stderr)
            binary = install_opencode()
        else:
            managed_binary = managed_opencode_path()
            selected = args.binary or (str(managed_binary) if managed_binary.is_file() else "opencode")
            located = shutil.which(selected)
            if not located:
                raise CLIError("OpenCode is unavailable. Run lh engine install or supply an executable with --binary.")
            binary = Path(located).resolve()
        updated["opencode_binary"] = str(binary)

    base_terminal.legacy.save_config(path, updated)
    try:
        base_terminal._restart_background_service()
        result = client.request("POST", "/v1/admin/engine/probe", {})
        if result.get("engine") != engine:
            raise CLIError("The service environment overrides the selected engine.")
    except (CLIError, OSError, ValueError, KeyboardInterrupt) as failure:
        latest = base_terminal.legacy.load_config(path)
        for name in ("basic_engine", "opencode_binary"):
            if latest.get(name) == updated.get(name):
                if name in config:
                    latest[name] = config[name]
                else:
                    latest.pop(name, None)
        base_terminal.legacy.save_config(path, latest)
        base_terminal._restart_background_service()
        raise CLIError(f"Engine setup reverted. {failure}") from None
    return _print_json(result)


def _activate(config_path: Path) -> None:
    os.environ["LIGHTHOUSE_CONFIG"] = str(config_path)


def _print_json(value: object) -> int:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str))
    return 0


def _print_instances() -> int:
    return _print_json({"items": [record.public() for record in list_instances()]})


def _new(argv: list[str]) -> int:
    args = _instance_parser().parse_args(argv)
    record = create_instance(
        args.name,
        project_path=args.project,
        preferred_port=args.port,
    )
    _print_json(
        {
            "instance": record.public(),
            "message": "LightHouse instance started",
        }
    )
    if args.no_attach:
        return 0
    _activate(Path(record.config_path))
    if args.project:
        os.chdir(Path(args.project).expanduser().resolve())
    return terminal_entry.main([])


def _warehouse(argv: list[str]) -> int:
    args = _warehouse_parser().parse_args(argv)
    if args.command == "status":
        return _print_json(warehouse_federation_status())
    if args.command == "disconnect":
        return _print_json(disable_warehouse_federation())
    settings = Settings.from_env()
    result = pair_warehouse_device(
        origin=args.origin,
        pairing_code=args.pairing_code,
        instance_id=settings.instance_id,
        label=args.label,
        workspace_id=args.workspace_id,
    )
    result["connection"] = (
        "The running LightHouse service detects the new credential automatically."
    )
    return _print_json(result)


def _attach(name: str, remaining: list[str]) -> int:
    config = instance_config(name, start_if_needed=True)
    _activate(config)
    if remaining[:1] == ["database"]:
        return _database(remaining[1:])
    if remaining[:1] == ["engine"]:
        return _engine(remaining[1:])
    return terminal_entry.main(remaining)


def _help() -> int:
    base_terminal.help_text()
    print(
        """
Instance Kernel:
  lh new [NAME] [--project PATH] [--port PORT]   start and attach to another instance
  lh instances                                  list all local instances
  lh attach NAME                                attach to an existing instance
  lh stop NAME                                  stop an instance
  lh start NAME                                 restart a stopped instance
  lh --instance NAME [COMMAND]                  run against a named instance

Code Engine:
  lh code doctor                                inspect Codex and Rust kernel availability
  lh code run "TASK"                            run one Codex-compatible coding turn
  lh code interactive                           open the coding REPL
  lh code evaluate FIXTURE.json                 inspect the evaluation matrix
  lh engine status                              show the active Basic mode engine
  lh engine install                             install and enable OpenCode
  lh engine disable                             restore the native Basic mode engine

Database:
  lh database status                            show the active storage backend
  lh database backup [PATH]                     back up the local SQLite database
  lh database install                           enable private PostgreSQL on Windows
  lh database install --existing                enable the saved connection on Windows
  lh database install --external                enable an existing PostgreSQL server on Windows

Warehouse Federation:
  lh warehouse pair ORIGIN CODE [--workspace ID] [--label NAME]
  lh warehouse status
  lh warehouse disconnect
"""
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv[:1] == ["--instance"]:
            if len(argv) < 2:
                raise InstanceError("--instance requires an instance name")
            return _attach(argv[1], argv[2:])
        if not argv:
            return terminal_entry.main([])
        first = argv[0]
        if first in {"help", "--help", "-h"}:
            return _help()
        if first == "new":
            return _new(argv[1:])
        if first == "code":
            return code_engine_main(argv[1:])
        if first == "database":
            return _database(argv[1:])
        if first == "engine":
            return _engine(argv[1:])
        if first == "warehouse":
            return _warehouse(argv[1:])
        if first in {"instances", "instance-list"}:
            return _print_instances()
        if first in {"attach", "instance-use"}:
            if len(argv) < 2:
                raise InstanceError(f"{first} requires an instance name")
            return _attach(argv[1], argv[2:])
        if first in {"stop", "instance-stop"}:
            if len(argv) != 2:
                raise InstanceError(f"{first} requires exactly one instance name")
            record = stop_instance(argv[1])
            return _print_json({"instance": record.public()})
        if first in {"start", "instance-start"}:
            if len(argv) != 2:
                raise InstanceError(f"{first} requires exactly one instance name")
            record = start_instance(argv[1])
            return _print_json({"instance": record.public()})
        return terminal_entry.main(argv)
    except (DatabaseSetupError, CLIError, InstanceError, OpenCodeInstallError, WarehouseFederationError) as exc:
        base_terminal.SwissTerminal().error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
