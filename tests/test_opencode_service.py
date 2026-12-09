import ctypes
from dataclasses import replace
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import httpx
import pytest

from lighthouse.config import Settings
from lighthouse import opencode_service
from lighthouse.opencode_service import OpenCodeService, OpenCodeServiceError


def _settings(**kwargs):
    return replace(Settings(
        database_url="postgresql://private-dsn",
        api_key="lighthouse-control-key",
        basic_engine="opencode",
        model_base_url="https://api.deepseek.com/v1",
        model="deepseek-v4-flash",
        model_api_key="fixture-provider-key",
    ), **kwargs)


def test_native_mode_is_lazy_and_cannot_start(tmp_path, monkeypatch):
    spawn = Mock()
    monkeypatch.setattr(opencode_service.subprocess, "Popen", spawn)
    root = tmp_path / "isolated"
    service = OpenCodeService(_settings(basic_engine="native"), state_root=root)
    with pytest.raises(OpenCodeServiceError, match="disabled"):
        service.client()
    service.shutdown()
    assert not root.exists()
    spawn.assert_not_called()


def _fake_child(monkeypatch, service, root, *, reported_pid=4121, version=opencode_service.OPENCODE_VERSION):
    child = Mock(pid=4121, poll=Mock(return_value=None))
    mock_client = Mock()
    mock_client.info.return_value = {"version": version, "pid": reported_pid}
    mock_client.models.side_effect = [[], [{"id": service.model_id, "providerID": service.provider_id}]]
    connector = Mock(return_value=mock_client)
    spawn = Mock(return_value=child)
    monkeypatch.setattr(opencode_service, "OpenCodeClient", connector)
    monkeypatch.setattr(opencode_service.subprocess, "Popen", spawn)
    monkeypatch.setattr(opencode_service, "_windows_job", Mock(return_value=Mock()))
    monkeypatch.setattr(service, "_binary", lambda: root / "opencode.exe")
    return child, connector, spawn


def test_launch_is_scoped_and_reuses_exact_verified_child(tmp_path, monkeypatch):
    for key in ("LIGHTHOUSE_API_KEY", "LIGHTHOUSE_DATABASE_URL", "OPENAI_API_KEY", "HTTPS_PROXY", "OPENCODE_CONFIG"):
        monkeypatch.setenv(key, f"parent-{key}")
    root = tmp_path / "isolated"
    service = OpenCodeService(_settings(), state_root=root)
    child, connector, spawn = _fake_child(monkeypatch, service, tmp_path)
    try:
        assert service.client() is service.client()
        assert spawn.call_count == 1
        args, kwargs = spawn.call_args
        assert args[0][1:-1] == ["serve", "--stdio", "--hostname", "127.0.0.1", "--port"]
        assert kwargs["stdin"] == opencode_service.subprocess.PIPE
        assert kwargs["stdout"] == kwargs["stderr"] == opencode_service.subprocess.DEVNULL
        env = kwargs["env"]
        assert env["OPENCODE_CONFIG_PROJECT_DISABLE"] == "1"
        assert not any(value.startswith("parent-") for value in env.values())
        assert "fixture-provider-key" not in env.values()
        config_path = Path(env["OPENCODE_CONFIG"])
        for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "TMP"):
            assert Path(env[key]).is_relative_to(config_path.parent)
        assert Path(env["XDG_DATA_HOME"]).is_relative_to(root)
        config = config_path.read_text(encoding="utf-8")
        assert "fixture-provider-key" not in config
        assert env["OPENCODE_PASSWORD"] not in config
        assert env["LIGHTHOUSE_OPENCODE_PROXY_KEY"] not in config
        settings = json.loads(config)
        model = settings["providers"]["lighthouse"]["models"][service.model_id]
        assert model["capabilities"] == {"tools": True}
        assert set(settings["mcp"]["servers"]) == {"lighthouse_research"}
        research = settings["mcp"]["servers"]["lighthouse_research"]
        assert research["command"] == [sys.executable, "-I", "-B", "-m", "lighthouse.opencode_research"]
        assert Path(research["cwd"]) == config_path.parent
        assert [policy for policy in settings["policies"] if policy["action"] == "mcp.use"] == [
            {"action": "mcp.use", "resource": "*", "effect": "deny"},
            {"action": "mcp.use", "resource": "lighthouse_research", "effect": "allow"},
        ]
        assert connector.call_args.args == (f"http://127.0.0.1:{args[0][-1]}", env["OPENCODE_PASSWORD"])
        assert connector.return_value.models.call_count == 2
    finally:
        service.shutdown()
        service.shutdown()
    child.stdin.close.assert_called_once()
    child.wait.assert_called_once_with(timeout=2)
    child.terminate.assert_not_called()
    connector.return_value.close.assert_called_once()
    assert not config_path.parent.exists()
    assert Path(env["XDG_DATA_HOME"]).is_dir()


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"reported_pid": 9999}, "did not belong"),
    ({"version": "2.4.0"}, "requires OpenCode 2.5.0"),
])
def test_rejects_different_process_or_version(tmp_path, monkeypatch, kwargs, message):
    service = OpenCodeService(_settings(), state_root=tmp_path)
    child, connector, spawn = _fake_child(monkeypatch, service, tmp_path, **kwargs)
    with pytest.raises(OpenCodeServiceError, match=message):
        service.client()
    child.stdin.close.assert_called_once()
    connector.return_value.close.assert_called_once()
    assert not Path(spawn.call_args.kwargs["env"]["OPENCODE_CONFIG"]).parent.exists()


def test_create_process_access_denied_reports_safe_windows_error(tmp_path, monkeypatch):
    service = OpenCodeService(_settings(), state_root=tmp_path)
    _, connector, spawn = _fake_child(monkeypatch, service, tmp_path)
    failure = PermissionError(13, "private diagnostic with fixture-provider-key", r"C:\private\opencode.exe")
    failure.winerror = 5
    spawn.side_effect = failure
    with pytest.raises(OpenCodeServiceError, match="Windows denied permission") as caught:
        service.client()
    error = caught.value
    assert error.code == "startup_os_error"
    assert (error.stage, error.os_error_kind, error.os_error) == ("create_process", "WinError", 5)
    assert str(error).endswith("(create_process, WinError 5).")
    assert "private" not in str(error)
    assert "fixture-provider-key" not in str(error)
    assert not Path(spawn.call_args.kwargs["env"]["OPENCODE_CONFIG"]).parent.exists()
    connector.assert_not_called()


@pytest.mark.parametrize(("method", "stage", "code"), [
    ("CreateJobObjectW", "job_create", "startup_os_error"),
    ("SetInformationJobObject", "job_limits", "startup_os_error"),
    ("AssignProcessToJobObject", "job_assign", "job_assignment_failed"),
])
def test_windows_job_failures_are_distinct_and_remain_blocking(monkeypatch, method, stage, code):
    kernel = Mock()
    kernel.CreateJobObjectW.return_value = 100
    getattr(kernel, method).return_value = 0
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    with pytest.raises(OpenCodeServiceError) as caught:
        opencode_service._windows_job(Mock(_handle=200))
    assert (caught.value.code, caught.value.stage, caught.value.os_error) == (code, stage, 5)
    if stage != "job_create":
        kernel.CloseHandle.assert_called_once_with(100)
    if stage == "job_assign":
        kernel.AssignProcessToJobObject.assert_called_once_with(100, 200)
    else:
        kernel.AssignProcessToJobObject.assert_not_called()


def test_shutdown_retries_windows_directory_in_use(tmp_path, monkeypatch):
    service = OpenCodeService(_settings(), state_root=tmp_path)
    pending = OSError("directory in use")
    pending.winerror = 145
    temporary = Mock()
    temporary.cleanup.side_effect = [pending, None]
    service._temporary = temporary
    pause = Mock()
    monkeypatch.setattr(opencode_service.time, "sleep", pause)
    service.shutdown()
    service.shutdown()
    assert temporary.cleanup.call_count == 2
    pause.assert_called_once_with(0.05)


def test_model_proxy_scopes_requests_and_sanitizes_errors():
    settings = _settings()
    requests = []

    def upstream(request):
        requests.append(request)
        if json.loads(request.content).get("messages") == ["expired"]:
            return httpx.Response(401, text=settings.model_api_key)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: [DONE]\n\n")

    proxy = opencode_service._ModelProxy(settings)
    proxy.http.close()
    proxy.http = httpx.Client(transport=httpx.MockTransport(upstream), follow_redirects=False, trust_env=False)
    try:
        with httpx.Client(base_url=proxy.origin, trust_env=False) as client:
            route = "/v1/chat/completions"
            body = {"model": settings.model, "messages": []}
            assert client.post(route, json=body).status_code == 401
            headers = {"Authorization": "Bearer " + proxy.token}
            assert client.post("/elsewhere", headers=headers, json=body).status_code == 404
            assert client.post(route, headers=headers, json={"model": "different"}).status_code == 400
            assert not requests
            response = client.post(route, headers=headers, json=body)
            assert response.text == "data: [DONE]\n\n"
            assert response.headers["content-type"] == "text/event-stream"
            request = requests[0]
            assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
            assert request.headers["authorization"] == "Bearer " + settings.model_api_key
            assert json.loads(request.content)["thinking"] == {"type": "disabled"}
            response = client.post(route, headers=headers, json={**body, "messages": ["expired"]})
            assert response.status_code == 401
            assert "lh model-key" in response.text
            assert settings.model_api_key not in response.text
    finally:
        proxy.close()


def test_profile_changes_for_provider_or_model_and_survives_key_rotation(tmp_path):
    original = OpenCodeService(_settings(), state_root=tmp_path).profile_id
    rotated = OpenCodeService(_settings(model_api_key="new-key"), state_root=tmp_path).profile_id
    equivalent = OpenCodeService(
        _settings(model_base_url="https://api.deepseek.com/v1/chat/completions"), state_root=tmp_path,
    ).profile_id
    different = OpenCodeService(_settings(model="different"), state_root=tmp_path).profile_id
    other_provider = OpenCodeService(_settings(model_base_url="http://127.0.0.1:8080/v1"), state_root=tmp_path).profile_id
    assert original == rotated == equivalent
    assert original != different
    assert original != other_provider
