from __future__ import annotations

from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import sys
from typing import Any

from .codex_engine.models import normalize_engine_mode
from .instances import base_config_path, lighthouse_home
from .secrets import control_api_key, keychain_get, model_api_key, model_key_service


_CODE_FOUNDRY_MODES = frozenset({"off", "shadow", "on"})


def normalize_code_foundry_mode(value: Any) -> str:
    mode = str(value or "off").strip().lower()
    if mode not in _CODE_FOUNDRY_MODES:
        raise ValueError("LIGHTHOUSE_CODE_FOUNDRY_MODE must be off, shadow, or on")
    return mode


def _boolean(value: Any, *, default: bool = False) -> bool:
    if value in (None, ""):
        return default
    return str(value).strip().lower() not in {"0", "false", "off", "no"}


def normalize_basic_engine(value: Any) -> str:
    engine = str(value or "native").strip().lower()
    if engine not in {"native", "opencode"}:
        raise ValueError("LIGHTHOUSE_BASIC_ENGINE must be native or opencode")
    return engine


def local_config() -> dict[str, Any]:
    path = Path(os.environ.get("LIGHTHOUSE_CONFIG") or base_config_path()).expanduser()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Settings:
    database_url: str
    api_key: str
    host: str = "127.0.0.1"
    port: int = 8787
    instance_id: str = "default"
    instance_name: str = "default"
    model_base_url: str = ""
    model_api_key: str = ""
    model: str = ""
    model_timeout: int = 120
    model_json_mode: bool = True
    model_max_state_chars: int = 120_000
    code_foundry_mode: str = "off"
    code_engine_mode: str = "auto"
    codex_binary: str = "codex"
    codex_model: str = ""
    codex_network_access: bool = False
    rust_kernel_binary: str = ""
    database_managed: bool = False
    database_unavailable: bool = False
    database_configured: bool = False
    basic_engine: str = "native"
    opencode_binary: str = "opencode"
    sqlite_path: str = ""
    sqlite_unavailable: bool = False

    @property
    def database_mode(self) -> str:
        return "postgres" if self.database_url else ("sqlite" if self.sqlite_path else "basic")

    def database_status(self) -> dict[str, bool | str]:
        setup_supported = sys.platform == "win32" and self.instance_id == "default"
        state = "unavailable" if self.database_unavailable else "disabled"
        if self.database_url:
            state = "ready"
            next_step = "PostgreSQL is active."
        elif self.sqlite_path:
            state = "degraded" if self.database_unavailable else "ready"
            next_step = "SQLite local storage is active; no database server is required."
            if self.database_unavailable:
                next_step += " PostgreSQL was unavailable; its existing data is unchanged."
            if setup_supported:
                next_step += (" Run `lh database install --existing` to retry the saved PostgreSQL connection."
                              if self.database_configured else " PostgreSQL is optional: `lh database install`.")
        elif self.sqlite_unavailable:
            state = "unavailable"
            next_step = "Local SQLite could not be opened. This temporary session does not persist state. Check the storage path and permissions; existing data was not deleted."
        elif setup_supported and self.database_configured:
            next_step = (
                "Run `lh database install --existing` locally to enable the saved PostgreSQL connection. "
                "Run `lh database install` to set up private PostgreSQL."
            )
        elif setup_supported:
            next_step = (
                "Run `lh database install` locally to enable private PostgreSQL. "
                "For an existing PostgreSQL server, set LIGHTHOUSE_DATABASE_URL and "
                "run `lh database install --external`."
            )
        else:
            next_step = "Configure PostgreSQL for this instance and restart it."
        return {
            "mode": self.database_mode,
            "state": state,
            "configured": bool(self.sqlite_path or self.database_url or self.database_configured or self.database_unavailable),
            "postgres_configured": bool(self.database_url or self.database_configured or self.database_unavailable),
            "durable": bool(self.database_url or self.sqlite_path),
            "sqlite_unavailable": self.sqlite_unavailable,
            "managed": self.database_managed,
            "setup_supported": setup_supported,
            "next_step": next_step,
        }

    @classmethod
    def from_env(cls) -> "Settings":
        local = local_config()
        configured_database = str(local.get("database_url") or "").strip()
        environment_database = os.environ.get("LIGHTHOUSE_DATABASE_URL", "").strip()
        if sys.platform == "win32" and local.get("platform") == "windows":
            database_url = configured_database if local.get("database_enabled") is True else ""
        else:
            database_url = environment_database or configured_database
        storage = str(os.environ.get("LIGHTHOUSE_STORAGE") or local.get("database_mode") or "").strip().lower()
        if storage in {"sqlite", "temporary"}:
            database_url = ""
        # Legacy Basic configurations now acquire embedded local persistence.
        # Explicit PostgreSQL URLs remain active; never guess an unconfigured server.
        api_key = control_api_key()
        if len(api_key) < 16:
            raise RuntimeError("LightHouse control credential is missing; run the platform installer or set LIGHTHOUSE_API_KEY")
        model_base_url = str(local.get("model_base_url") or "").strip()
        model = str(local.get("model") or "").strip()
        json_mode_value = local.get("model_json_mode")
        if local.get("model_key_source") == "saved":
            try:
                key_service = model_key_service(model_base_url)
            except ValueError:
                model_key = ""
            else:
                model_key = keychain_get(key_service) or ""
        else:
            model_base_url = os.environ.get("LIGHTHOUSE_MODEL_BASE_URL", "").strip() or model_base_url
            model = os.environ.get("LIGHTHOUSE_MODEL", "").strip() or model
            json_mode_value = os.environ.get("LIGHTHOUSE_MODEL_JSON_MODE") or json_mode_value
            model_key = model_api_key()
        code_foundry_mode = normalize_code_foundry_mode(
            os.environ.get("LIGHTHOUSE_CODE_FOUNDRY_MODE")
            or local.get("code_foundry_mode")
            or "off"
        )
        code_engine_mode = normalize_engine_mode(
            os.environ.get("LIGHTHOUSE_CODE_ENGINE_MODE")
            or local.get("code_engine_mode")
            or "auto"
        )
        instance_id = os.environ.get("LIGHTHOUSE_INSTANCE_ID", "").strip() or str(local.get("instance_id") or "default").strip()
        instance_name = os.environ.get("LIGHTHOUSE_INSTANCE_NAME", "").strip() or str(local.get("instance_name") or instance_id).strip()
        instance_home = lighthouse_home() if instance_id == "default" else lighthouse_home() / "instances" / instance_id
        sqlite_path = "" if storage == "temporary" else str(Path(os.environ.get("LIGHTHOUSE_SQLITE_PATH") or local.get("sqlite_path") or instance_home / "data" / "lighthouse.sqlite3").expanduser().resolve())
        return cls(
            database_url=database_url,
            sqlite_path=sqlite_path,
            database_configured=bool(configured_database),
            database_managed=bool(configured_database and database_url == configured_database and local.get("database_managed")),
            api_key=api_key,
            host=os.environ.get("LIGHTHOUSE_HOST", str(local.get("host") or "127.0.0.1")),
            port=int(os.environ.get("LIGHTHOUSE_PORT", str(local.get("port") or "8787"))),
            instance_id=instance_id or "default",
            instance_name=instance_name or instance_id or "default",
            model_base_url=model_base_url,
            model_api_key=model_key,
            model=model,
            model_timeout=int(os.environ.get("LIGHTHOUSE_MODEL_TIMEOUT", str(local.get("model_timeout") or "120"))),
            model_json_mode=_boolean(json_mode_value, default=True),
            model_max_state_chars=int(os.environ.get("LIGHTHOUSE_MODEL_MAX_STATE_CHARS", str(local.get("model_max_state_chars") or "120000"))),
            code_foundry_mode=code_foundry_mode,
            code_engine_mode=code_engine_mode,
            codex_binary=os.environ.get("LIGHTHOUSE_CODEX_BINARY", "").strip() or str(local.get("codex_binary") or "codex").strip(),
            codex_model=os.environ.get("LIGHTHOUSE_CODEX_MODEL", "").strip() or str(local.get("codex_model") or "").strip(),
            codex_network_access=_boolean(
                os.environ.get("LIGHTHOUSE_CODEX_NETWORK_ACCESS", local.get("codex_network_access")),
                default=False,
            ),
            rust_kernel_binary=os.environ.get("LIGHTHOUSE_RUST_KERNEL_BINARY", "").strip() or str(local.get("rust_kernel_binary") or "").strip(),
            basic_engine=normalize_basic_engine(os.environ.get("LIGHTHOUSE_BASIC_ENGINE") or local.get("basic_engine")),
            opencode_binary=os.environ.get("LIGHTHOUSE_OPENCODE_BINARY", "").strip() or str(local.get("opencode_binary") or "opencode").strip(),
        )
