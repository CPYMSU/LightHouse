from __future__ import annotations

import argparse
import getpass
import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlencode

from prompt_toolkit import prompt
from prompt_toolkit.clipboard import DummyClipboard
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.utils import is_dumb_terminal
from rich.text import Text

from . import cli as legacy
from .desktop_location import local_desktop_path
from .local_service import _matching_default_instance, _wait_until_healthy
from .model_presets import MODEL_PROVIDERS, ProviderPreset, provider_for_url
from .secrets import (
    CONTROL_KEY_SERVICE,
    MODEL_KEY_SERVICE,
    SecretStoreError,
    canonical_model_base_url,
    control_api_key,
    keychain_available,
    keychain_delete,
    keychain_get,
    keychain_set,
    model_key_service,
    secret_store_name,
)
from .ui import SwissTerminal


LEGACY_COMMANDS = {
    "status", "migrate", "capabilities", "targets", "target-add",
    "workspaces", "workspace-add", "configure", "use", "mode", "run",
    "confirm", "operation", "events", "receipt", "agent", "agent-show",
    "agent-resume", "agent-input", "agent-events",
}
_MODEL_PROFILE_KEYS = ("model_base_url", "model", "model_key_source", "model_json_mode")
_WORKSPACE_FIELDS = (
    "workspace", "workspace_name", "project_path", "platform", "system_target", "desktop_target", "mode",
)
_WINDOW_PREFERENCES = ("terminal_view", "observe_mode", "work_intensity", "auto_mode")


class TerminalWindow(dict[str, Any]):
    """Keep each interactive terminal's workspace and run pointers in its own process."""

    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(settings)
        for key in (*_WORKSPACE_FIELDS, "conversation_id", "last_run_id", "memory_scanned_workspace"):
            self.pop(key, None)
        self["new_conversation_pending"] = True
        self.saved_preferences = {key: settings.get(key) for key in _WINDOW_PREFERENCES}


def _config() -> tuple[Path, dict[str, Any]]:
    args = argparse.Namespace(config=None)
    path = legacy.config_path(args)
    return path, legacy.load_config(path)


def _save(config: dict[str, Any]) -> None:
    if isinstance(config, TerminalWindow):
        preferences = {
            key: config[key] for key, saved in config.saved_preferences.items()
            if key in config and config[key] != saved
        }
        if preferences:
            path, current = _config()
            legacy.save_config(path, {**current, **preferences})
            config.saved_preferences.update(preferences)
        return
    path, current = _config()
    # Other terminals can change the model profile or PostgreSQL settings.
    value = {key: item for key, item in config.items() if key not in {"active_database_mode", "active_agent_engine", "active_storage_warning", "storage_warning_shown"}}
    for key in (
        "database_url", "database_enabled", "database_managed", "database_mode",
        "database_port", "postgres_bin", "postgres_data_dir", "sqlite_path",
        "basic_engine", "opencode_binary",
        *_MODEL_PROFILE_KEYS,
    ):
        if key in current:
            value[key] = current[key]
        else:
            value.pop(key, None)
    legacy.save_config(path, value)


def _base_url(config: dict[str, Any]) -> str:
    return os.environ.get("LIGHTHOUSE_URL") or str(config.get("url") or "") or "http://127.0.0.1:8787"


def _client(config: dict[str, Any]) -> legacy.Client:
    key = control_api_key()
    if len(key) < 16:
        raise legacy.CLIError("LightHouse control credential is missing. Run the platform installer or `lh login`.")
    os.environ["LIGHTHOUSE_API_KEY"] = key
    return legacy.Client(_base_url(config), key)


def _host_platform() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def _restart_background_service() -> None:
    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.cpym.su.lighthouse"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            raise legacy.CLIError("macOS could not restart the LightHouse service. Run `lh doctor` for its status.") from None
        _path, config = _config()
        if not _wait_until_healthy(_base_url(config)):
            raise legacy.CLIError("LightHouse did not become healthy after its macOS service restarted.")
    elif sys.platform == "win32":
        from .database_setup import DatabaseSetupError, restart_windows_service

        _path, config = _config()
        try:
            restart_windows_service(_base_url(config))
        except DatabaseSetupError as exc:
            raise legacy.CLIError(str(exc)) from exc


def _masked_key(label: str) -> str:
    error = "Use an interactive terminal that can mask the key as you enter it."
    try:
        if is_dumb_terminal() or not all(
            stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout)
        ):
            raise legacy.CLIError(error)
        return prompt(
            label, is_password=True, history=DummyHistory(), clipboard=DummyClipboard(),
            enable_open_in_editor=False, set_exception_handler=False,
        ).strip()
    except (OSError, ValueError):
        raise legacy.CLIError(error) from None


def _choose_number(ui: SwissTerminal, title: str, labels: list[str]) -> int | None:
    choices = {str(number): index for index, number in enumerate(range(1, len(labels) + 1))}
    rows = [title, *(f"  {number}. {labels[index]}" for number, index in choices.items()), "  0. Cancel"]
    ui.console.print(Text("\n".join(rows)))
    while True:
        answer = input("Choose a number: ").strip()
        if answer in {"", "0"}:
            return None
        if answer in choices:
            return choices[answer]
        ui.error(f"Enter a number from 0 to {len(labels)}.")


def _canonical_endpoint(value: Any) -> str:
    try:
        return canonical_model_base_url(str(value or "").strip())
    except ValueError:
        return ""


def _choose_model(ui: SwissTerminal, config: dict[str, Any]) -> tuple[str, str, ProviderPreset | None] | None:
    saved_profile = config.get("model_key_source") == "saved"
    current_endpoint = _canonical_endpoint(
        (not saved_profile and os.environ.get("LIGHTHOUSE_MODEL_BASE_URL", "").strip())
        or config.get("model_base_url")
    )
    current_model = str(
        (not saved_profile and os.environ.get("LIGHTHOUSE_MODEL", "").strip()) or config.get("model") or ""
    ).strip()
    current_provider = provider_for_url(current_endpoint) if current_endpoint else None
    labels = [
        preset.label + (" (current provider)" if preset == current_provider else "")
        for preset in MODEL_PROVIDERS
    ]
    if current_endpoint and current_provider is None:
        labels.append(f"Current custom endpoint ({current_endpoint})")
    selected = _choose_number(ui, "Model provider", [*labels, "Custom endpoint"])
    if selected is None:
        return None
    if selected < len(MODEL_PROVIDERS):
        provider = MODEL_PROVIDERS[selected]
        endpoint = current_endpoint if provider == current_provider else canonical_model_base_url(provider.base_url)
    elif selected < len(labels):
        provider = None
        endpoint = current_endpoint
    else:
        custom = input("API base URL (Enter cancels): ").strip()
        if not custom:
            return None
        endpoint = _canonical_endpoint(custom)
        if not endpoint:
            raise legacy.CLIError("Enter an HTTP or HTTPS API base URL without credentials, a query or a fragment.")
        provider = provider_for_url(endpoint)

    models: dict[str, str] = {}
    if endpoint == current_endpoint and current_model:
        models[current_model] = f"{current_model} (current model)"
    if provider is not None:
        for preset in provider.models:
            models.setdefault(preset.model_id, f"{preset.label} ({preset.model_id})")
    selected = _choose_number(ui, "Model", [*models.values(), "Custom model ID"])
    if selected is None:
        return None
    if selected < len(models):
        model = list(models)[selected]
    else:
        model = input("Model ID (Enter cancels): ").strip()
        if not model:
            return None
    return endpoint, model, provider


def _legacy_key_can_be_reused(config: dict[str, Any], endpoint: str) -> bool:
    override = os.environ.get("LIGHTHOUSE_MODEL_BASE_URL", "").strip()
    return (
        config.get("model_key_source") != "saved"
        and _canonical_endpoint(config.get("model_base_url")) == endpoint
        and (not override or _canonical_endpoint(override) == endpoint)
        and not os.environ.get("LIGHTHOUSE_MODEL_API_KEY", "").strip()
    )


def _model_profile(config: dict[str, Any]) -> dict[str, Any]:
    return {key: config[key] for key in _MODEL_PROFILE_KEYS if key in config}


def _restore_key(service: str, expected: str | None, previous: str | None) -> None:
    current = keychain_get(service)
    if current == previous:
        return
    if current != expected:
        raise legacy.CLIError("Another terminal changed the saved credential.")
    if previous:
        keychain_set(service, previous)
    else:
        keychain_delete(service)


def _save_model_setup(
    path: Path,
    config: dict[str, Any],
    profile: dict[str, Any],
    changes: dict[str, str],
) -> None:
    current = legacy.load_config(path)
    previous_profile = _model_profile(config)
    if _model_profile(current) != previous_profile:
        raise legacy.CLIError("Another terminal changed the model settings. Run `lh login` again.")
    previous_keys: dict[str, str | None] = {}
    config_attempted = False
    restart_attempted = False
    try:
        for service, value in changes.items():
            previous_keys[service] = keychain_get(service)
            keychain_set(service, value)
        config_attempted = True
        legacy.save_config(path, {**current, **profile})
        restart_attempted = True
        _restart_background_service()
    except (legacy.CLIError, SecretStoreError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        try:
            if config_attempted:
                latest = legacy.load_config(path)
                active_profile = _model_profile(latest)
                if active_profile == profile:
                    for key in _MODEL_PROFILE_KEYS:
                        latest.pop(key, None)
                    legacy.save_config(path, {**latest, **previous_profile})
                elif active_profile != previous_profile:
                    raise legacy.CLIError("Another terminal changed the model settings.")
            for service, previous in previous_keys.items():
                _restore_key(service, changes[service], previous)
        except (legacy.CLIError, SecretStoreError, OSError, ValueError, KeyboardInterrupt):
            raise legacy.CLIError(
                "Model setup failed and the previous settings could not be fully restored. Run `lh doctor`."
            ) from None
        if restart_attempted:
            try:
                _restart_background_service()
            except (legacy.CLIError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
                raise legacy.CLIError(
                    "The previous model settings were restored. Run `lh doctor` to check why LightHouse could not restart."
                ) from None
        raise legacy.CLIError("Model setup failed. The previous model settings were restored. Run `lh doctor` before retrying.") from None


def _complete_model_setup(path: Path, config: dict[str, Any], ui: SwissTerminal) -> bool:
    selection = _choose_model(ui, config)
    if selection is None:
        return False
    endpoint, model, provider = selection
    service = model_key_service(endpoint)
    saved = keychain_get(service)
    previous = keychain_get(MODEL_KEY_SERVICE) if not saved and _legacy_key_can_be_reused(config, endpoint) else None
    labels = ["Reuse the saved key"] if saved else ["Reuse the previous key for this endpoint"] if previous else []
    selected = _choose_number(ui, "Model API key", [*labels, "Enter a new key"])
    if selected is None:
        return False
    changes: dict[str, str] = {}
    if selected == len(labels):
        if provider is not None and provider.keys_url:
            ui.console.print(Text(f"Get an API key: {provider.keys_url}"))
        key = _masked_key("Model API key (shown as *, Enter cancels): ")
        if not key:
            return False
        changes[service] = key
    elif previous:
        changes[service] = previous
    elif keychain_get(service) != saved:
        raise legacy.CLIError("The saved API key changed. Run `lh login` again.")

    if len(control_api_key()) < 16:
        changes[CONTROL_KEY_SERVICE] = os.urandom(32).hex()
    profile = {
        "model_base_url": endpoint,
        "model": model,
        "model_key_source": "saved",
        "model_json_mode": config.get("model_json_mode", True),
    }
    _save_model_setup(path, config, profile, changes)
    return True


def login(*, ui: SwissTerminal | None = None) -> int:
    if not keychain_available():
        raise legacy.CLIError("`lh login` requires macOS Keychain or Windows DPAPI. Use LIGHTHOUSE_MODEL_API_KEY on other systems.")
    ui = ui or SwissTerminal()
    path, config = _config()
    _require_default_model_installation(config, "lh login")
    try:
        completed = _complete_model_setup(path, config, ui)
    except (EOFError, KeyboardInterrupt):
        completed = False
    except (SecretStoreError, OSError):
        raise legacy.CLIError("Could not access the native credential store. Check your account's access and retry.") from None
    message = f"Model settings saved and LightHouse restarted. Keys are stored in {secret_store_name()}." if completed else "Model setup canceled."
    ui.notice("CREDENTIALS", message, tone="green" if completed else "cyan")
    return 0


def _require_default_model_installation(config: dict[str, Any], command: str) -> None:
    if os.environ.get("LIGHTHOUSE_INSTANCE_ID", "default") != "default" or not _matching_default_instance(_base_url(config)):
        raise legacy.CLIError(f"Run `{command}` from the default local LightHouse installation.")


def _configured_model_key_service(config: dict[str, Any]) -> str:
    if config.get("model_key_source") != "saved":
        return MODEL_KEY_SERVICE
    endpoint = _canonical_endpoint(config.get("model_base_url"))
    if not endpoint:
        raise legacy.CLIError("The saved model endpoint is invalid. Run `lh login` to set it up again.")
    return model_key_service(endpoint)


def model_key(*, ui: SwissTerminal | None = None) -> int:
    ui = ui or SwissTerminal()
    _path, config = _config()
    service = _configured_model_key_service(config)
    if service == MODEL_KEY_SERVICE and os.environ.get("LIGHTHOUSE_MODEL_API_KEY", "").strip():
        raise legacy.CLIError(
            "LIGHTHOUSE_MODEL_API_KEY takes precedence over the saved key. Update or remove that environment override before retrying."
        )
    if not keychain_available():
        raise legacy.CLIError("Set LIGHTHOUSE_MODEL_API_KEY in the LightHouse service environment and restart the service.")
    _require_default_model_installation(config, "lh model-key")

    try:
        replacement = _masked_key("New model API key (shown as *, Enter cancels): ")
    except (EOFError, KeyboardInterrupt):
        replacement = ""
    if not replacement:
        ui.notice("CREDENTIALS", "Key replacement canceled.", tone="cyan")
        return 0

    try:
        latest_path, latest_config = _config()
        if latest_path != _path or _configured_model_key_service(latest_config) != service:
            raise legacy.CLIError("The configured model endpoint changed. Run `lh model-key` again.")
        previous = keychain_get(service)
        keychain_set(service, replacement)
    except (SecretStoreError, OSError, ValueError):
        raise legacy.CLIError("Could not update the native credential store. Check your account's access and retry.") from None

    try:
        _restart_background_service()
    except (legacy.CLIError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
        try:
            _restore_key(service, replacement, previous)
        except (legacy.CLIError, SecretStoreError, OSError, ValueError, KeyboardInterrupt):
            raise legacy.CLIError(
                "LightHouse could not reload the model key or restore the native credential. Check the credential store and run `lh doctor`."
            ) from None
        restored = "The previous key was restored." if previous else "The new key was removed."
        try:
            _restart_background_service()
        except (legacy.CLIError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
            raise legacy.CLIError(f"{restored} Run `lh doctor` to check why the service could not restart.") from None
        raise legacy.CLIError(f"{restored} LightHouse could not reload the replacement key. Run `lh doctor` before retrying.") from None

    ui.notice("CREDENTIALS", f"Model key saved in {secret_store_name()} and LightHouse restarted.", tone="green")
    return 0


def _interactive_model_key(line: str, ui: SwissTerminal) -> None:
    if line != "/model-key":
        ui.error("Run /model-key and enter the replacement at the hidden prompt.")
        return
    try:
        model_key(ui=ui)
    except (legacy.CLIError, OSError, ValueError) as exc:
        ui.error(str(exc))


def logout(*, ui: SwissTerminal | None = None) -> int:
    _path, config = _config()
    service = _configured_model_key_service(config)
    if service == MODEL_KEY_SERVICE:
        removed = keychain_delete(service)
    else:
        _require_default_model_installation(config, "lh logout")
        try:
            previous = keychain_get(service)
            removed = keychain_delete(service) if previous else False
        except (SecretStoreError, OSError, ValueError):
            raise legacy.CLIError("Could not remove the saved model key. Check access to the native credential store.") from None
        if removed:
            try:
                _restart_background_service()
            except (legacy.CLIError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
                try:
                    _restore_key(service, None, previous)
                    _restart_background_service()
                except (legacy.CLIError, SecretStoreError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
                    raise legacy.CLIError("Model logout did not finish. Run `lh doctor` to check the service and credential store.") from None
                raise legacy.CLIError("The key was restored after LightHouse could not restart. Run `lh doctor` before retrying.") from None
    (ui or SwissTerminal()).notice("CREDENTIALS", "Model credential removed." if removed else "No model credential was stored.", tone="cyan")
    return 0


def _project_test_command(path: Path) -> str | None:
    if (path / "pyproject.toml").exists() or (path / "pytest.ini").exists():
        return "python -m pytest -q"
    if (path / "package.json").exists():
        return "npm test"
    if (path / "Cargo.toml").exists():
        return "cargo test"
    return None


def _named(items: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((item for item in items if item.get("name") == name), None)


def _create_local_binding(client: legacy.Client, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return client.request("POST", path, payload)
    except legacy.CLIError as failure:
        # Another window can register this binding between our list and create requests.
        try:
            existing = _named(client.request("GET", path).get("items", []), payload["name"])
        except legacy.CLIError:
            raise failure from None
        if not existing or not existing.get("id") or existing.get("active") is False:
            raise
        for key, value in payload.items():
            if key == "config":
                registered = existing.get("config") or {}
                if any(registered.get(field) != expected for field, expected in value.items()):
                    raise
            elif existing.get(key) != value:
                raise
        return existing


def _desktop_config(platform: str, project_path: Path) -> dict[str, Any]:
    apps = ["explorer.exe", "msedge.exe", "chrome.exe", "firefox.exe", "notepad.exe", "code.exe"] if platform == "windows" else ["Safari", "Google Chrome", "Firefox", "Arc", "Finder"]
    return {"platform": platform, "default_cwd": str(project_path), "allowed_roots": [str(project_path)], "allowed_apps": apps, "allowed_schemes": ["http", "https", "file"], "browser": "default"}


def ensure_workspace(client: legacy.Client, config: dict[str, Any], project_path: Path) -> str:
    project_path = project_path.expanduser().resolve()
    if not project_path.is_dir():
        raise legacy.CLIError(f"project path does not exist: {project_path}")
    previous_workspace = str(config.get("workspace") or "")
    platform = _host_platform()
    identity_source = str(project_path) if platform == "macos" else f"{platform}\0{project_path}"
    identity = hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:12]
    system_name = f"local-system-{identity}"
    desktop_name = f"local-desktop-{identity}"
    workspace_name = f"workspace-{identity}" + ("-desktop" if platform in {"macos", "windows"} else "")
    targets = client.request("GET", "/v1/targets").get("items", [])
    system_target = _named(targets, system_name)
    if system_target is None:
        target_config: dict[str, Any] = {"transport": "local", "platform": platform, "default_cwd": str(project_path), "allowed_roots": [str(project_path)], "shell": "powershell.exe" if platform == "windows" else "/bin/bash"}
        test_command = _project_test_command(project_path)
        if test_command:
            target_config["test_command"] = test_command
        system_target = _create_local_binding(
            client, "/v1/targets", {"name": system_name, "kind": "system", "config": target_config},
        )
    desktop_target: dict[str, Any] | None = None
    if platform in {"macos", "windows"}:
        desktop_target = _named(targets, desktop_name)
        if desktop_target is None:
            desktop_target = _create_local_binding(client, "/v1/targets", {
                "name": desktop_name, "kind": "desktop", "config": _desktop_config(platform, project_path),
            })
    workspace_response = client.request("GET", "/v1/workspaces")
    config["active_database_mode"] = workspace_response.get("database_mode")
    config["active_storage_warning"] = workspace_response.get("storage_warning")
    config["active_agent_engine"] = workspace_response.get("agent_engine")
    workspaces = workspace_response.get("items", [])
    workspace = _named(workspaces, workspace_name)
    if workspace is None:
        workspace = _create_local_binding(client, "/v1/workspaces", {
            "name": workspace_name, "data_target_id": None, "system_target_id": system_target["id"],
            "desktop_target_id": desktop_target["id"] if desktop_target else None,
        })
    if previous_workspace and previous_workspace != str(workspace["id"]):
        if config["active_agent_engine"] != "opencode" or config.get("workspace_name") != workspace_name:
            config.pop("conversation_id", None)
            config.pop("last_run_id", None)
        config.pop("memory_scanned_workspace", None)
    config.update({"workspace": workspace["id"], "workspace_name": workspace_name, "mode": "auto", "actor": config.get("actor") or getpass.getuser(), "project_path": str(project_path), "platform": platform, "system_target": system_target["id"], "desktop_target": desktop_target["id"] if desktop_target else None})
    _save(config)
    return str(workspace["id"])


def _scan_memory(client: legacy.Client, config: dict[str, Any], ui: SwissTerminal, *, force: bool = False) -> dict[str, Any] | None:
    if config.get("active_database_mode") in {"basic", "sqlite"}:
        return None
    workspace = str(config.get("workspace") or "")
    if not workspace or (not force and config.get("memory_scanned_workspace") == workspace):
        return None
    try:
        with ui.busy("MEMORY / INDEX AUTHORIZED FILES"):
            result = client.request("POST", "/v1/memory/scan", {"workspace_id": workspace, "max_files": 5000})
        config["memory_scanned_workspace"] = workspace
        _save(config)
        if force:
            ui.notice("MEMORY INDEX", f"Indexed {result.get('indexed', 0)} files and {result.get('directories_indexed', 0)} directories; skipped {result.get('skipped', 0)}.", tone="green")
        return result
    except Exception as exc:
        ui.notice("MEMORY INDEX", f"Index refresh was skipped: {exc}", tone="amber")
        return None


def init_project(
    path: str | None = None, *, ui: SwissTerminal | None = None,
    config: dict[str, Any] | None = None, client: legacy.Client | None = None,
) -> int:
    ui = ui or SwissTerminal()
    if path and path.casefold() == "desktop":
        project = local_desktop_path()
        if project is None:
            raise legacy.CLIError("LightHouse could not find this account's Desktop folder.")
    else:
        project = Path(path or os.getcwd())
    if config is None:
        _path, config = _config()
    client = client or _client(config)
    with ui.busy("WORKSPACE / BIND SYSTEM + DESKTOP"):
        workspace_id = ensure_workspace(client, config, project)
    _scan_memory(client, config, ui)
    if isinstance(config, TerminalWindow):
        shared_path, shared = _config()
        if shared.get("workspace") != workspace_id:
            for key in ("conversation_id", "last_run_id", "memory_scanned_workspace"):
                shared.pop(key, None)
        shared.update({field: config[field] for field in _WORKSPACE_FIELDS})
        legacy.save_config(shared_path, shared)
    kernels = "SYSTEM + DESKTOP" if _host_platform() in {"macos", "windows"} else "SYSTEM"
    ui.notice("WORKSPACE READY", f"{project.resolve()}\nWorkspace {workspace_id}\nKernels {kernels}", tone="green")
    return 0


def doctor(*, ui: SwissTerminal | None = None, config: dict[str, Any] | None = None) -> int:
    ui = ui or SwissTerminal()
    if config is None:
        _path, config = _config()
    checks: dict[str, Any] = {"control_key": len(control_api_key()) >= 16, "model_config": bool(config.get("model_base_url") and config.get("model")), "secret_store": secret_store_name(), "platform": config.get("platform") or _host_platform(), "url": _base_url(config), "workspace": config.get("workspace"), "project_path": config.get("project_path"), "desktop_target": config.get("desktop_target"), "conversation": config.get("conversation_id"), "memory_index": config.get("memory_scanned_workspace") == config.get("workspace"), "kernel_profile": config.get("mode") or "auto"}
    try:
        checks["api"] = _client(config).request("GET", "/healthz")
    except Exception as exc:
        checks["api"] = {"ok": False, "error": str(exc)}
    ui.doctor(checks)
    return 0 if checks["control_key"] and checks["api"].get("status") == "ok" else 2


def _await_operation(client: legacy.Client, operation_id: str, *, timeout: float = 660.0, poll_interval: float = 0.25) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        try:
            last = client.request("GET", f"/v1/operations/{operation_id}")
        except Exception:
            time.sleep(min(1.0, poll_interval * 2))
            continue
        if str((last.get("operation") or {}).get("status") or "") in {"succeeded", "failed", "cancelled"}:
            return last
        time.sleep(poll_interval)
    return last or {"operation": {"id": operation_id, "status": "running"}, "receipt": None, "events": []}


def _drive_run(client: legacy.Client, snapshot: dict[str, Any], *, actor: str, ui: SwissTerminal) -> dict[str, Any]:
    seen: set[tuple[Any, ...]] = set()
    while True:
        seen = ui.render_run(snapshot, seen=seen)
        run = snapshot.get("run") or {}
        status = str(run.get("status") or "")
        if status == "awaiting_confirmation":
            pending = snapshot.get("pending_operation") or {}
            ui.confirmation(pending)
            if not ui.confirm():
                ui.notice("PAUSED", "The frozen operation remains pending. Resume it later with its run ID.", tone="amber")
                return snapshot
            operation_id = str(((pending.get("operation") or {}).get("id")) or "")
            try:
                client.request("POST", f"/v1/operations/{operation_id}/confirm-deferred", {"actor": actor})
            except Exception:
                pass
            with ui.busy("EXECUTE / WAIT FOR OPERATION RECEIPT"):
                operation_snapshot = _await_operation(client, operation_id)
            operation_status = str((operation_snapshot.get("operation") or {}).get("status") or "")
            if operation_status == "running":
                ui.notice("OPERATION CONTINUES", f"Operation {operation_id} is still running and remains recoverable. Resume run {run.get('id')} later.", tone="amber")
                return snapshot
            if operation_snapshot.get("receipt"):
                ui.receipt(operation_snapshot["receipt"])
            with ui.busy("BRAIN / CONTINUE FROM RECEIPT"):
                snapshot = client.request("POST", f"/v1/agent/runs/{run['id']}/advance", {})
            continue
        if status == "waiting_input":
            message = ui.input_required(str(run.get("final_message") or ""))
            if not message:
                ui.notice("PAUSED", "The run is waiting for additional input.", tone="amber")
                return snapshot
            with ui.busy("BRAIN / CONTINUE WITH INPUT"):
                snapshot = client.request("POST", f"/v1/agent/runs/{run['id']}/input", {"actor": actor, "message": message})
            continue
        ui.final(snapshot)
        return snapshot


def run_task(task: str, *, auto_confirm: bool = False, client: legacy.Client | None = None, config: dict[str, Any] | None = None, ui: SwissTerminal | None = None, new_conversation: bool = False) -> int:
    task = str(task or "").strip()
    if not task:
        raise legacy.CLIError("task cannot be empty")
    ui = ui or SwissTerminal()
    if config is None:
        _path, config = _config()
    client = client or _client(config)
    with ui.busy("WORKSPACE / RESOLVE THREE KERNELS"):
        ensure_workspace(client, config, Path.cwd().resolve())
    _scan_memory(client, config, ui)
    actor = str(config.get("actor") or getpass.getuser())
    ui.task_banner(task)
    with ui.busy("THINK / BUILD PLAN WITH MEMORY"):
        snapshot = client.request("POST", "/v1/agent/runs", {"task": task, "workspace_id": config["workspace"], "actor": actor, "mode": config.get("mode") or "auto", "max_steps": 24, "auto_confirm": bool(auto_confirm), "conversation_id": None if new_conversation else config.get("conversation_id"), "new_conversation": bool(new_conversation)})
    conversation = snapshot.get("conversation") if isinstance(snapshot.get("conversation"), dict) else {}
    if conversation.get("id"):
        config["conversation_id"] = conversation["id"]
        _save(config)
    snapshot = _drive_run(client, snapshot, actor=actor, ui=ui)
    conversation = snapshot.get("conversation") if isinstance(snapshot.get("conversation"), dict) else {}
    if conversation.get("id"):
        config["conversation_id"] = conversation["id"]
        _save(config)
    return 0


def _redraw(ui: SwissTerminal, config: dict[str, Any], *, brain: str = "READY") -> None:
    ui.clear()
    ui.masthead(mode=str(config.get("mode") or "auto"), workspace=str(config.get("workspace_name") or config.get("workspace") or "local"), project=str(config.get("project_path") or os.getcwd()), brain=brain)
    ui.guide()
    ui.terminal_size_warning()


def _capability_view(client: legacy.Client, config: dict[str, Any], ui: SwissTerminal, query: str = "") -> None:
    params = urlencode({"q": query, "kernel": config.get("mode") or "auto", "limit": 100})
    with ui.busy("ATLAS / LOAD AUTHORIZED CAPABILITIES"):
        value = client.request("GET", "/v1/capabilities?" + params)
    ui.capabilities(value.get("items") or [])


def _legacy_passthrough(line: str, ui: SwissTerminal) -> None:
    command = line[1:].strip()
    if not command:
        ui.notice("EXACT COMMAND", "Prefix a complete lh command with !", tone="amber")
        return
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        ui.error(str(exc))
        return
    ui.section("EXACT COMMAND", command)
    legacy.main(argv)


def interactive() -> int:
    ui = SwissTerminal()
    _path, config = _config()
    client = _client(config)
    current_project = Path.cwd().resolve()
    with ui.busy("WORKSPACE / BIND SYSTEM + DESKTOP"):
        ensure_workspace(client, config, current_project)
    _scan_memory(client, config, ui)
    _redraw(ui, config)
    session = ui.session(Path.home() / ".lighthouse" / "history")
    while True:
        try:
            line = ui.prompt(mode=str(config.get("mode") or "auto"), project=str(config.get("project_path") or current_project), session=session)
        except (EOFError, KeyboardInterrupt):
            ui.console.print()
            return 0
        if not line:
            continue
        if line in {"/exit", "/quit"}:
            return 0
        if line == "/clear":
            _redraw(ui, config)
        elif line == "/help":
            ui.help()
        elif line == "/new":
            config.pop("conversation_id", None)
            _save(config)
            ui.notice("NEW CONVERSATION", "The next task starts a new conversation while retaining indexed long-term memory.", tone="cyan")
        elif line == "/reindex":
            _scan_memory(client, config, ui, force=True)
        elif line == "/status":
            _redraw(ui, config)
            doctor(ui=ui)
        elif line.startswith("/capabilities"):
            _capability_view(client, config, ui, line[len("/capabilities"):].strip())
        elif line.split(maxsplit=1)[:1] == ["/model-key"]:
            _interactive_model_key(line, ui)
        elif line.startswith("/mode"):
            requested = line[len("/mode"):].strip().lower()
            if requested not in {"auto", "system", "data", "desktop"}:
                ui.notice("MODE", "Use /mode auto, /mode system, /mode data or /mode desktop.", tone="amber")
            else:
                config["mode"] = requested
                _save(config)
                ui.notice("KERNEL PROFILE", f"Active mode changed to {requested.upper()}.", tone="cyan")
        elif line.startswith("/init"):
            init_project(line[len("/init"):].strip() or os.getcwd(), ui=ui)
            _path, config = _config()
            client = _client(config)
            _redraw(ui, config)
        elif line == "/doctor":
            doctor(ui=ui)
        elif line == "/login":
            try:
                login(ui=ui)
                _path, config = _config()
                client = _client(config)
            except (legacy.CLIError, OSError, ValueError) as exc:
                ui.error(str(exc))
        elif line.startswith("/receipt "):
            operation_id = line.split(maxsplit=1)[1]
            with ui.busy("RECEIPT / LOAD"):
                receipt = client.request("GET", f"/v1/operations/{operation_id}/receipt")
            ui.receipt(receipt)
        elif line.startswith("!"):
            _legacy_passthrough(line, ui)
        else:
            run_task(line, client=client, config=config, ui=ui)


def help_text() -> None:
    print("""LightHouse OS — integrated LightHouse terminal

  lh                         open the Swiss interactive terminal
  lh "task"                  run one natural-language task across kernels
  lh init [PATH]             bind System + Desktop targets for a project
  lh login                   store the model key in the native secret store
  lh model-key               replace the saved model key using a hidden prompt
  lh doctor                  verify installation, conversation and memory index
  lh capabilities            list governed capabilities
  lh mode desktop            select only the Desktop Kernel
  /new                       start a new conversation, keep long-term memory
  /reindex                   refresh the authorized file index
  lh run ...                 execute an exact capability
  lh agent ...               compatibility alias for scripted runs
""")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ui = SwissTerminal()
    try:
        if not argv:
            return interactive()
        first = argv[0]
        if first in {"help", "--help", "-h"}:
            help_text()
            return 0
        if first == "login":
            return login(ui=ui)
        if first == "model-key":
            if len(argv) != 1:
                raise legacy.CLIError("Run `lh model-key` and enter the replacement at the hidden prompt.")
            return model_key(ui=ui)
        if first == "logout":
            return logout(ui=ui)
        if first == "init":
            return init_project(argv[1] if len(argv) > 1 else None, ui=ui)
        if first == "doctor":
            return doctor(ui=ui)
        if first not in LEGACY_COMMANDS and not first.startswith("-"):
            return run_task(" ".join(argv), ui=ui)
        key = control_api_key()
        if key:
            os.environ["LIGHTHOUSE_API_KEY"] = key
        return legacy.main(argv)
    except (legacy.CLIError, OSError, ValueError) as exc:
        ui.error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
