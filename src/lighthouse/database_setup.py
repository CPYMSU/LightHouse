"""Opt-in PostgreSQL activation for the default Windows installation."""

from __future__ import annotations

from contextlib import contextmanager
import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .cli import CLIError, load_config, save_config
from .instances import base_config_path


_DATABASE_KEYS = (
    "database_url", "database_managed", "database_port", "postgres_bin",
    "postgres_data_dir", "database_mode", "database_enabled",
)


class DatabaseSetupError(RuntimeError):
    pass


def _database_config(config: dict[str, Any]) -> dict[str, Any]:
    return {key: config[key] for key in _DATABASE_KEYS if key in config}


def _run(
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 20,
    capture_stdout: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
        timeout=timeout,
    )


def _task(action: str, *arguments: str) -> subprocess.CompletedProcess:
    return _run(["schtasks.exe", action, "/TN", "LightHouse", *arguments])


def _check_task(home: Path) -> None:
    expected = home / "start-server.ps1"
    task = _run([
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "ConvertTo-Json -Compress -InputObject @((Get-ScheduledTask -TaskPath '\\' -TaskName 'LightHouse').Actions "
        "| Select-Object Execute,Arguments)",
    ])
    try:
        actions = json.loads(task.stdout)
    except (UnicodeError, json.JSONDecodeError):
        actions = []
    if task.returncode == 0 and isinstance(actions, list) and len(actions) == 1 and expected.is_file():
        action = actions[0]
        executable = Path(str(action.get("Execute") or "")).name.lower()
        args = str(action.get("Arguments") or "")
        match = re.search(r'(?:^|\s)-File\s+"([^"]+)"\s*$', args, flags=re.IGNORECASE)
        if executable == "powershell.exe" and match and Path(match[1]).resolve() == expected.resolve():
            return
    raise DatabaseSetupError("The LightHouse scheduled task does not match this installation. Rerun the Windows installer before enabling PostgreSQL.")


@contextmanager
def _setup_lock(home: Path):
    import msvcrt

    # The lock is released by Windows if the setup process exits unexpectedly.
    with (home / ".database-setup.lock").open("a+b") as lock_file:
        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise DatabaseSetupError("Another LightHouse database setup is already running.") from None
        yield


def _current_user_sid() -> str:
    identity = _run(["whoami.exe", "/user", "/fo", "csv", "/nh"])
    row = next(csv.reader(identity.stdout.decode("ascii", errors="replace").splitlines()), [])
    if identity.returncode != 0 or len(row) != 2 or not re.fullmatch(r"S-1-[0-9-]+", row[1]):
        raise DatabaseSetupError("Could not determine the Windows account for database setup.")
    return row[1]


def _protect(path: Path, sid: str, *, directory: bool = False) -> None:
    permissions = "(OI)(CI)(F)" if directory else "(F)"
    result = _run(["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"*{sid}:{permissions}"])
    if result.returncode != 0:
        raise DatabaseSetupError("Could not protect the database configuration for this Windows account.")


def _prepare_database(home: Path, candidate: Path, external_url: str) -> None:
    helper = home / "app" / "install-windows-database.ps1"
    if not helper.is_file():
        raise DatabaseSetupError("The PostgreSQL setup helper is missing. Rerun the Windows installer.")
    env = {**os.environ, "LIGHTHOUSE_HOME": str(home)}
    env.pop("LIGHTHOUSE_DATABASE_URL", None)
    if external_url:
        env["LIGHTHOUSE_DATABASE_URL"] = external_url
    mode = "External" if external_url else "Managed"
    result = _run(
        [
            "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(helper),
            "-Stage", "Prepare", "-ConfigPath", str(candidate), "-Mode", mode,
        ],
        env=env,
        timeout=1200,
        # The private PostgreSQL process can outlive the helper and inherit its handles.
        capture_stdout=False,
    )
    if result.returncode != 0:
        if external_url:
            raise DatabaseSetupError("PostgreSQL setup could not read the external configuration. Check LIGHTHOUSE_DATABASE_URL and try again.")
        raise DatabaseSetupError("Private PostgreSQL setup failed. Check Winget and the LightHouse logs/postgres.log file, then retry `lh database install`.")


def _validate_database(candidate: dict[str, Any]) -> None:
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from .bootstrap import migration_sql
    from .repository import PostgresRepository

    try:
        dsn = str(candidate["database_url"])
        options = conninfo_to_dict(dsn).get("options", "")
        checked_dsn = make_conninfo(
            dsn, connect_timeout=5,
            options=f"{options} -c lock_timeout=8000 -c statement_timeout=60000".strip(),
        )
        PostgresRepository(checked_dsn).migrate(migration_sql())
    except (psycopg.Error, KeyError, ValueError):
        raise DatabaseSetupError(
            "PostgreSQL could not be initialized. Check the connection, database permissions and PostgreSQL log before retrying."
        ) from None


def _health(url: str) -> dict[str, Any] | None:
    try:
        response = httpx.get(url + "/healthz", timeout=1, trust_env=False)
        response.raise_for_status()
        health = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if isinstance(health, dict) and health.get("instance_id") == "default" and health.get("status") == "ok":
        return health
    return None


def _require_healthy_service(url: str) -> dict[str, Any]:
    health = _health(url)
    if health and health.get("runtime_id") and health.get("database_mode") in ("basic", "sqlite", "postgres"):
        return health
    raise DatabaseSetupError(
        "Start the default LightHouse API and check `lh doctor` before enabling PostgreSQL."
    )


def _stop_owned_server(home: Path) -> None:
    # Task Scheduler can end PowerShell while its Start-Process child keeps listening.
    marker = home / "service-id.txt"
    if not marker.is_file():
        return
    service_id = marker.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", service_id):
        raise DatabaseSetupError("LightHouse service identity is invalid. Rerun the Windows installer.")
    env = {**os.environ, "LIGHTHOUSE_SETUP_SERVICE_ID": service_id}
    stopped = _run(
        [
            "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "$match = '\\s-m\\s+lighthouse\\.server\\s+--windows-service-id\\s+' "
            "+ $env:LIGHTHOUSE_SETUP_SERVICE_ID + '\\s*$'; "
            "$servers = Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\"; "
            "foreach ($server in $servers) { "
            "if ($server.CommandLine -cmatch $match) { "
            "Stop-Process -Id $server.ProcessId -Force -ErrorAction SilentlyContinue } }",
        ],
        env=env,
    )
    if stopped.returncode != 0:
        raise DatabaseSetupError("Windows could not verify the existing LightHouse process before restarting it.")


def _stop_service(url: str, home: Path) -> None:
    _task("/End")
    _stop_owned_server(home)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if _health(url) is None:
            return
        time.sleep(0.25)
    raise DatabaseSetupError(
        "LightHouse did not stop through its scheduled task. Rerun the Windows installer to repair service startup."
    )


def _start_service(url: str, *, mode: str | None, previous_runtime: str | None = None) -> dict[str, Any]:
    if _task("/Run").returncode != 0:
        raise DatabaseSetupError("Windows could not start the LightHouse scheduled task.")
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        health = _health(url)
        if health and health.get("runtime_id") and health["runtime_id"] != previous_runtime:
            if mode is None or health.get("database_mode") == mode:
                return health
            raise DatabaseSetupError("LightHouse restarted in basic mode or SQLite instead of PostgreSQL. Check the server log.")
        time.sleep(0.25)
    raise DatabaseSetupError("LightHouse did not become healthy after the scheduled task restarted.")


def _default_windows_config() -> tuple[Path, str]:
    if sys.platform != "win32":
        raise DatabaseSetupError("This command requires the default Windows LightHouse installation.")
    path = base_config_path()
    selected = Path(os.environ.get("LIGHTHOUSE_CONFIG") or path).expanduser().resolve()
    if selected != path.resolve() or os.environ.get("LIGHTHOUSE_INSTANCE_ID", "default") != "default":
        raise DatabaseSetupError("This command applies to the default Windows LightHouse installation.")
    config = load_config(path)
    url = str(config.get("url") or "").rstrip("/")
    parsed = urlsplit(url)
    if not (
        config.get("platform") == "windows"
        and config.get("instance_id", "default") == "default"
        and parsed.scheme == "http"
        and parsed.hostname == "127.0.0.1"
        and parsed.port == config.get("port")
        and not (parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment)
        and os.environ.get("LIGHTHOUSE_URL", url).rstrip("/") == url
    ):
        raise DatabaseSetupError("This command requires the default local Windows LightHouse API.")
    _check_task(path.parent)
    return path, url


def restart_windows_service(url: str) -> None:
    try:
        path, installed_url = _default_windows_config()
        if url.rstrip("/") != installed_url:
            raise DatabaseSetupError("This command requires the default local Windows LightHouse API.")
        previous = _health(installed_url) or {}
        _stop_service(installed_url, path.parent)
        _start_service(installed_url, mode=None, previous_runtime=previous.get("runtime_id"))
    except (CLIError, OSError, ValueError, subprocess.SubprocessError):
        raise DatabaseSetupError("Windows could not restart the LightHouse service. Run `lh doctor` for its status.") from None


def _write_database_config(path: Path, database: dict[str, Any], staging: Path, sid: str) -> None:
    latest = load_config(path)
    updated = {key: value for key, value in latest.items() if key not in _DATABASE_KEYS}
    updated.update(database)
    pending = staging / "pending.json"
    save_config(pending, updated)
    _protect(pending, sid)
    os.replace(pending, path)


def _activate_database(path: Path, url: str, before: dict[str, Any], candidate: dict[str, Any], staging: Path, sid: str) -> dict[str, Any]:
    previous_health = _require_healthy_service(url)
    _stop_service(url, path.parent)
    updated = False
    try:
        if _database_config(load_config(path)) != before:
            raise DatabaseSetupError("The database configuration changed during setup. Retry the command.")
        updated = True
        _write_database_config(path, candidate, staging, sid)
        return _start_service(url, mode="postgres", previous_runtime=previous_health.get("runtime_id"))
    except (DatabaseSetupError, CLIError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        try:
            if updated:
                # Restore the old configuration before trying to restart the previous backend.
                _write_database_config(path, before, staging, sid)
                _stop_service(url, path.parent)
            _start_service(url, mode=None, previous_runtime=previous_health.get("runtime_id"))
        except (DatabaseSetupError, CLIError, OSError, ValueError, subprocess.SubprocessError):
            raise DatabaseSetupError(
                "PostgreSQL activation failed and LightHouse could not restart automatically. Check its server log or rerun the Windows installer."
            ) from None
        message = str(exc) if isinstance(exc, DatabaseSetupError) else "PostgreSQL activation failed."
        if updated:
            message += " The previous configuration was restored."
        raise DatabaseSetupError(message) from None


def install_database(*, external: bool = False, existing: bool = False) -> dict[str, Any]:
    external_url = os.environ.get("LIGHTHOUSE_DATABASE_URL", "").strip() if external else ""
    if external and not external_url.startswith(("postgresql://", "postgres://")):
        raise DatabaseSetupError("Set LIGHTHOUSE_DATABASE_URL to a PostgreSQL connection URL before running `lh database install --external`.")

    try:
        path, url = _default_windows_config()
        _require_healthy_service(url)
        with _setup_lock(path.parent), tempfile.TemporaryDirectory(
            prefix=".database-setup-", dir=path.parent, ignore_cleanup_errors=True
        ) as temporary:
            staging = Path(temporary)
            before = _database_config(load_config(path))
            if existing and not str(before.get("database_url") or "").strip():
                raise DatabaseSetupError(
                    "There is no saved PostgreSQL connection. Run `lh database install` for private PostgreSQL "
                    "or use `lh database install --external` to choose an existing server."
                )
            sid = _current_user_sid()
            _protect(staging, sid, directory=True)
            candidate = before.copy()
            if not existing or before.get("database_managed"):
                candidate_path = staging / "candidate.json"
                save_config(candidate_path, before)
                _prepare_database(path.parent, candidate_path, external_url)
                candidate = _database_config(load_config(candidate_path))
                candidate_path.unlink()
            if existing:
                candidate["database_url"] = before["database_url"]
            candidate.pop("database_mode", None)
            candidate["database_enabled"] = True
            _validate_database(candidate)
            _activate_database(path, url, before, candidate, staging, sid)
    except KeyboardInterrupt:
        raise DatabaseSetupError("Database setup was interrupted. Run `lh database status` to check the active backend.") from None
    except (CLIError, OSError, ValueError, subprocess.SubprocessError):
        raise DatabaseSetupError("Database setup could not finish. Check the LightHouse installation and try again.") from None
    return {"mode": "postgres", "configured": True, "managed": bool(candidate.get("database_managed"))}
