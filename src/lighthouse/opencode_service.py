"""Own one opt-in OpenCode process and its scoped model connection."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Lock, Thread
import time
from typing import Literal

import httpx

from .config import Settings
from .instances import lighthouse_home
from .opencode_client import OpenCodeClient, OpenCodeClientError
from .opencode_install import OPENCODE_VERSION, managed_opencode_path
from .opencode_research import RESEARCH_MCP_ACTIONS, RESEARCH_MCP_SERVER


_HOST = "127.0.0.1"
_MODEL_PROVIDER = "lighthouse"
_MODEL_PROXY_KEY = "LIGHTHOUSE_OPENCODE_PROXY_KEY"
_COMPLETIONS = "/chat/completions"
_BASE_ENV = frozenset({
    "COMSPEC", "LANG", "LC_ALL", "LC_CTYPE", "PATH", "PATHEXT",
    "SYSTEMDRIVE", "SYSTEMROOT", "TZ", "WINDIR",
})
_MODEL_REQUEST_LIMIT = 32 * 1024 * 1024
_STATE_DIRECTORY_HASH_LENGTH = 24


OpenCodeErrorCode = Literal[
    "unavailable", "disabled", "model_not_configured", "invalid_model_url", "binary_missing",
    "startup_os_error", "job_assignment_failed", "version_mismatch", "process_mismatch", "process_exited",
    "startup_timeout",
]
OpenCodeStartupStage = Literal[
    "binary_lookup", "cleanup", "instance_state", "temporary_directory", "model_proxy", "write_config",
    "child_environment", "loopback_bind", "create_process", "initialize_client", "verify_api",
    "job_create", "job_limits", "job_assign",
]
_OSErrorKind = Literal["WinError", "errno"]


class OpenCodeServiceError(RuntimeError):
    def __init__(
        self, message: str, *, code: OpenCodeErrorCode = "unavailable", stage: OpenCodeStartupStage | None = None,
        os_error: int | None = None, os_error_kind: _OSErrorKind | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.os_error = os_error
        self.os_error_kind = os_error_kind


def _startup_failure(
    stage: OpenCodeStartupStage, os_error: int | None, kind: _OSErrorKind | None,
) -> OpenCodeServiceError:
    if stage == "job_assign":
        code: OpenCodeErrorCode = "job_assignment_failed"
        message = "Windows could not attach OpenCode to a managed process job"
    else:
        code = "startup_os_error"
        message = "LightHouse could not start the private OpenCode process"
        if stage == "create_process" and kind == "WinError" and os_error == 5:
            message = "Windows denied permission to start the OpenCode executable"
    detail = f"{stage}, {kind} {os_error}" if kind is not None and os_error is not None else stage
    return OpenCodeServiceError(f"{message} ({detail}).", code=code, stage=stage, os_error=os_error, os_error_kind=kind)


def _os_failure(stage: OpenCodeStartupStage, error: OSError) -> OpenCodeServiceError:
    winerror = getattr(error, "winerror", None)
    if type(winerror) is int:
        return _startup_failure(stage, winerror, "WinError")
    if type(error.errno) is int:
        return _startup_failure(stage, error.errno, "errno")
    return _startup_failure(stage, None, None)


def _provider_endpoint(base_url: str) -> str:
    try:
        url = httpx.URL(base_url)
        localhost = url.host == "localhost"
        try:
            localhost = localhost or ip_address(url.host).is_loopback
        except ValueError:
            pass
        if (
            url.host and (url.scheme == "https" or (url.scheme == "http" and localhost))
            and not (url.userinfo or url.query or url.fragment)
        ):
            endpoint = str(url).rstrip("/")
            return endpoint if endpoint.endswith(_COMPLETIONS) else endpoint + _COMPLETIONS
    except (ValueError, httpx.InvalidURL):
        pass
    raise OpenCodeServiceError(
        "OpenCode requires an HTTPS or local HTTP model URL. Run `lh login` to change it.", code="invalid_model_url",
    )


class _ModelProxy(ThreadingHTTPServer):
    """Connect OpenCode to the selected model without exposing the provider key to the child."""

    def __init__(self, settings: Settings):
        self.endpoint = _provider_endpoint(settings.model_base_url)
        self.deepseek = httpx.URL(self.endpoint).host == "api.deepseek.com"
        self.model = settings.model.strip()
        self.key = settings.model_api_key.strip()
        self.token = secrets.token_urlsafe(32)
        self.authorization = b"Bearer " + self.token.encode("ascii")
        super().__init__((_HOST, 0), _ModelRequest)
        self.http = httpx.Client(
            timeout=settings.model_timeout, follow_redirects=False, trust_env=False,
            transport=httpx.HTTPTransport(retries=1, trust_env=False),
        )
        self.thread = Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://{_HOST}:{self.server_port}"

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self.thread.join()
        self.http.close()


class _ModelRequest(BaseHTTPRequestHandler):
    server: _ModelProxy

    def log_message(self, *_args: object) -> None:
        pass

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def _send(self, status: int, content_type: str = "application/json") -> None:
        self.send_response_only(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def _error(self, status: int, message: str) -> None:
        self._send(status)
        self.wfile.write(json.dumps({"error": {"message": message}}).encode("utf-8"))

    def do_POST(self) -> None:
        try:
            self._completions()
        except OSError:
            # The local client may disconnect after a cancellation.
            pass

    def _completions(self) -> None:
        authorization = self.headers.get("Authorization", "").encode("latin-1")
        if not secrets.compare_digest(authorization, self.server.authorization):
            self._error(401, "Model connection authorization failed.")
            return
        if self.path != "/v1" + _COMPLETIONS:
            self._error(404, "Unknown model route.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= _MODEL_REQUEST_LIMIT:
                self._error(413, "Invalid model request size.")
                return
            body = self.rfile.read(length)
            request = json.loads(body)
        except (ValueError, RecursionError):
            self._error(400, "Invalid model request.")
            return
        if not isinstance(request, dict) or request.get("model") != self.server.model:
            self._error(400, "Only the configured LightHouse model is available.")
            return
        if self.server.deepseek and "thinking" not in request:
            request["thinking"] = {"type": "disabled"}
            body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + self.server.key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }
        response_started = False
        try:
            with self.server.http.stream("POST", self.server.endpoint, headers=headers, content=body) as reply:
                if reply.status_code in {401, 403}:
                    self._error(reply.status_code, "Model authorization failed. Run `lh model-key` to update the key.")
                    return
                if not reply.is_success:
                    self._error(502, f"The selected model returned HTTP {reply.status_code}.")
                    return
                content_type = "text/event-stream" if reply.headers.get("content-type", "").startswith(
                    "text/event-stream"
                ) else "application/json"
                self._send(reply.status_code, content_type)
                response_started = True
                for line in reply.iter_lines():
                    self.wfile.write(line.replace(self.server.key, "[redacted]").encode("utf-8") + b"\n")
        except httpx.HTTPError:
            if not response_started:
                self._error(502, "LightHouse could not reach the selected model provider.")


def _config(model: str, proxy_origin: str, working_directory: Path) -> dict[str, object]:
    return {
        "model": f"{_MODEL_PROVIDER}/{model}",
        "providers": {
            _MODEL_PROVIDER: {
                "name": "LightHouse",
                "env": [_MODEL_PROXY_KEY],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": proxy_origin + "/v1"},
                "models": {model: {"name": model, "capabilities": {"tools": True}}},
            },
        },
        "automations": False,
        "snapshots": False,
        "formatter": False,
        "lsp": False,
        "mcp": {"servers": {RESEARCH_MCP_SERVER: {
            "type": "local",
            "command": [sys.executable, "-I", "-B", "-m", "lighthouse.opencode_research"],
            "cwd": str(working_directory),
            "protocol": "legacy",
            "codemode": False,
            "timeout": {"startup": 10000, "execution": 25000},
        }}},
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            *({"action": tool, "resource": "*", "effect": "allow"}
              for tool in ("read", "glob", "grep", *RESEARCH_MCP_ACTIONS)),
            *({"action": tool, "resource": "*", "effect": "ask"} for tool in ("edit", "shell")),
        ],
        "policies": [
            {"action": action, "resource": "*", "effect": "deny"}
            for action in (
                "plugin.use", "mcp.use", "skill.use", "integration.connect", "websearch.use",
                "experimental.permission.save", "experimental.server.pair",
            )
        ] + [{"action": "mcp.use", "resource": RESEARCH_MCP_SERVER, "effect": "allow"}] + [
            {"action": "tool.use", "resource": f"{tool}:*", "effect": "deny"}
            for tool in ("external_directory", "execute", "opencode_worktree_*")
        ] + [
            {"action": "tool.use", "resource": f"{tool}:{path}", "effect": "deny"}
            for tool in ("read", "glob", "grep", "edit") for path in ("..", "../*")
        ] + [
            {"action": "experimental.tool.auto", "resource": f"{tool}:*", "effect": "deny"}
            for tool in ("edit", "shell")
        ] + [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": _MODEL_PROVIDER, "effect": "allow"},
        ],
    }


def _child_env(state_root: Path, temporary: Path, config: Path, password: str, proxy_token: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _BASE_ENV}
    destinations = {
        "HOME": temporary / "home",
        "USERPROFILE": temporary / "home",
        "APPDATA": temporary / "appdata",
        "LOCALAPPDATA": temporary / "localappdata",
        "XDG_CONFIG_HOME": temporary / "config",
        "XDG_CACHE_HOME": temporary / "cache",
        "XDG_STATE_HOME": state_root / "state",
        "XDG_DATA_HOME": state_root / "data",
        "TMP": temporary / "tmp",
        "TEMP": temporary / "tmp",
        "TMPDIR": temporary / "tmp",
    }
    for name, destination in destinations.items():
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        env[name] = str(destination)
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "OPENCODE_CONFIG": str(config),
        "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_FILEWATCHER_DISABLE": "1",
        "OPENCODE_PASSWORD": password,
        _MODEL_PROXY_KEY: proxy_token,
    })
    return env


def _windows_job(process: subprocess.Popen[bytes]) -> Callable[[], None]:
    # Assign before accepting prompts, so the PTY and approved test subprocesses share this child lifetime.
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong), ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
            ("active_process_limit", wintypes.DWORD), ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD), ("scheduling_class", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_ulonglong * 6),
            ("process_memory_limit", ctypes.c_size_t), ("job_memory_limit", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise _startup_failure("job_create", ctypes.get_last_error(), "WinError")
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise _startup_failure("job_limits", error, "WinError")
    if not kernel.AssignProcessToJobObject(job, int(process._handle)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise _startup_failure("job_assign", error, "WinError")

    def close() -> None:
        if not kernel.CloseHandle(job):
            raise ctypes.WinError(ctypes.get_last_error())

    return close


class OpenCodeService:
    def __init__(self, settings: Settings, *, state_root: Path | None = None, startup_timeout: float = 15):
        self._settings = settings
        self._startup_timeout = startup_timeout
        instance = sha256(settings.instance_id.encode("utf-8")).hexdigest()[:_STATE_DIRECTORY_HASH_LENGTH]
        self.state_root = (state_root or lighthouse_home() / "opencode" / "state" / instance).resolve()
        self.provider_id = _MODEL_PROVIDER
        self.model_id = settings.model.strip()
        self._lock = Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._client: OpenCodeClient | None = None
        self._temporary: tempfile.TemporaryDirectory[str] | None = None
        self._proxy: _ModelProxy | None = None
        self._close_job: Callable[[], None] | None = None

    @property
    def profile_id(self) -> str:
        selected = _provider_endpoint(self._settings.model_base_url), self.model_id
        return sha256(json.dumps(selected).encode("utf-8")).hexdigest()

    def _binary(self) -> Path:
        configured = self._settings.opencode_binary
        if configured == "opencode":
            managed = managed_opencode_path()
            if managed.is_file():
                return managed.resolve()
        binary = shutil.which(configured)
        if binary and (sys.platform != "win32" or Path(binary).suffix.lower() == ".exe"):
            return Path(binary).resolve()
        raise OpenCodeServiceError(
            f"OpenCode {OPENCODE_VERSION} executable was not found. Run `lh engine install`.", code="binary_missing",
        )

    def client(self) -> OpenCodeClient:
        with self._lock:
            if self._client and self._process and self._process.poll() is None:
                return self._client
            try:
                self._stop()
            except OSError as exc:
                raise _os_failure("cleanup", exc) from None
            if self._settings.basic_engine != "opencode":
                raise OpenCodeServiceError("OpenCode is disabled for this LightHouse instance.", code="disabled")
            if not (self.model_id and self._settings.model_base_url.strip() and self._settings.model_api_key.strip()):
                raise OpenCodeServiceError(
                    "Run `lh login` to select an OpenAI-compatible tool-capable model for OpenCode.",
                    code="model_not_configured",
                )
            try:
                binary = self._binary()
            except OSError as exc:
                raise _os_failure("binary_lookup", exc) from None
            try:
                self._start(binary)
            except BaseException as exc:
                try:
                    self._stop()
                except OSError:
                    exc.add_note("LightHouse could not completely clean up the private OpenCode service.")
                raise
            assert self._client is not None
            return self._client

    def _start(self, binary: Path) -> None:
        stage: OpenCodeStartupStage = "instance_state"
        try:
            profile = self.state_root / "profiles" / self.profile_id[:_STATE_DIRECTORY_HASH_LENGTH]
            profile.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Native Windows helpers add their own nested paths beneath the cache and temp directories.
            stage = "temporary_directory"
            self._temporary = tempfile.TemporaryDirectory(prefix="lh-opencode-")
            temporary = Path(self._temporary.name)
            stage = "model_proxy"
            self._proxy = _ModelProxy(self._settings)
            stage = "write_config"
            config = temporary / "opencode.json"
            config.write_text(json.dumps(_config(self.model_id, self._proxy.origin, temporary)), encoding="utf-8")
            stage = "child_environment"
            password = secrets.token_urlsafe(32)
            env = _child_env(profile, temporary, config, password, self._proxy.token)
            stage = "loopback_bind"
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
                reserved.bind((_HOST, 0))
                port = reserved.getsockname()[1]
            stage = "create_process"
            self._process = subprocess.Popen(
                [str(binary), "serve", "--stdio", "--hostname", _HOST, "--port", str(port)],
                cwd=temporary / "home", env=env,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if sys.platform == "win32":
                stage = "job_create"
                self._close_job = _windows_job(self._process)
            stage = "initialize_client"
            self._client = OpenCodeClient(f"http://{_HOST}:{port}", password)
            stage = "verify_api"
            self._await_ready(self._process, self._client)
        except OSError as exc:
            raise _os_failure(stage, exc) from None

    def _await_ready(self, process: subprocess.Popen[bytes], client: OpenCodeClient) -> None:
        deadline = time.monotonic() + self._startup_timeout
        verified_process = False
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise OpenCodeServiceError("The private OpenCode process exited during startup.", code="process_exited")
            try:
                if not verified_process:
                    info = client.info()
                    if info["version"] != OPENCODE_VERSION:
                        raise OpenCodeServiceError(
                            f"LightHouse requires OpenCode {OPENCODE_VERSION}. Run `lh engine install`.",
                            code="version_mismatch",
                        )
                    if info["pid"] != process.pid:
                        raise OpenCodeServiceError(
                            "The OpenCode API did not belong to the LightHouse child process.", code="process_mismatch",
                        )
                    verified_process = True
                models = client.models()
            except OpenCodeClientError:
                models = []
            if len(models) == 1:
                model = models[0]
                if model.get("providerID") == self.provider_id and model.get("id") == self.model_id:
                    return
            time.sleep(0.05)
        raise OpenCodeServiceError(
            "The private OpenCode API or its configured model did not become ready.", code="startup_timeout",
        )

    def _stop(self) -> None:
        if self._process is not None:
            # The stdio server exits when its parent closes this lease, including after a parent crash.
            try:
                if self._process.stdin is not None:
                    self._process.stdin.close()
                try:
                    self._process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        self._process.terminate()
                        self._process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                        self._process.wait(timeout=5)
            except ProcessLookupError:
                pass
            finally:
                if self._close_job is not None:
                    self._close_job()
                    self._close_job = None
        self._process = None
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._proxy is not None:
            self._proxy.close()
            self._proxy = None
        if self._temporary is not None:
            for delay in (0.05, 0.1, 0.2, 0.4, None):
                try:
                    self._temporary.cleanup()
                except OSError as exc:
                    if delay is None or getattr(exc, "winerror", None) not in {5, 32, 145}:
                        raise
                    time.sleep(delay)
                else:
                    self._temporary = None
                    break

    def shutdown(self) -> None:
        with self._lock:
            self._stop()
