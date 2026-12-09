from __future__ import annotations

from pathlib import Path

import pytest

from lighthouse import terminal


class FakeClient:
    def __init__(self):
        self.targets = []
        self.workspaces = []

    def request(self, method, path, payload=None):
        if method == "GET" and path == "/v1/targets":
            return {"items": self.targets}
        if method == "GET" and path == "/v1/workspaces":
            return {"items": self.workspaces}
        if method == "POST" and path == "/v1/targets":
            value = {"id": f"target-{len(self.targets) + 1}", **payload}
            self.targets.append(value)
            return value
        if method == "POST" and path == "/v1/workspaces":
            value = {"id": "workspace-1", **payload}
            self.workspaces.append(value)
            return value
        raise AssertionError((method, path, payload))


def test_ensure_workspace_binds_macos_system_and_desktop(tmp_path, monkeypatch):
    config = {}
    client = FakeClient()
    monkeypatch.setattr(terminal, "_save", lambda value: None)
    monkeypatch.setattr(terminal, "_host_platform", lambda: "macos")

    workspace = terminal.ensure_workspace(client, config, Path(tmp_path))

    assert workspace == "workspace-1"
    assert config["workspace"] == "workspace-1"
    assert config["project_path"] == str(tmp_path.resolve())
    assert config["mode"] == "auto"
    assert [item["kind"] for item in client.targets] == ["system", "desktop"]
    assert client.targets[0]["config"]["platform"] == "macos"
    assert client.targets[0]["config"]["allowed_roots"] == [str(tmp_path.resolve())]
    assert client.targets[1]["config"]["allowed_schemes"] == ["http", "https", "file"]
    assert client.workspaces[0]["system_target_id"] == "target-1"
    assert client.workspaces[0]["desktop_target_id"] == "target-2"


def test_ensure_workspace_builds_windows_powershell_targets(tmp_path, monkeypatch):
    config = {}
    client = FakeClient()
    monkeypatch.setattr(terminal, "_save", lambda value: None)
    monkeypatch.setattr(terminal, "_host_platform", lambda: "windows")

    terminal.ensure_workspace(client, config, Path(tmp_path))

    system = client.targets[0]["config"]
    desktop = client.targets[1]["config"]
    assert system["platform"] == "windows"
    assert system["shell"] == "powershell.exe"
    assert desktop["platform"] == "windows"
    assert "msedge.exe" in desktop["allowed_apps"]
    assert config["platform"] == "windows"


def test_simultaneous_first_open_reuses_matching_workspace_bindings(tmp_path, monkeypatch):
    class RacingClient(FakeClient):
        def request(self, method, path, payload=None):
            result = super().request(method, path, payload)
            if method == "POST":
                raise terminal.legacy.CLIError("The other window registered this binding first")
            return result

    client = RacingClient()
    monkeypatch.setattr(terminal, "_save", lambda value: None)
    monkeypatch.setattr(terminal, "_host_platform", lambda: "windows")
    first, second = {}, {}

    assert terminal.ensure_workspace(client, first, tmp_path) == "workspace-1"
    assert terminal.ensure_workspace(client, second, tmp_path) == "workspace-1"
    assert len(client.targets) == 2
    assert len(client.workspaces) == 1
    assert first["system_target"] == second["system_target"]


def test_simultaneous_first_open_does_not_adopt_a_conflicting_binding(tmp_path, monkeypatch):
    class RacingClient(FakeClient):
        def request(self, method, path, payload=None):
            result = super().request(method, path, payload)
            if method == "POST":
                result["config"] = {**result["config"], "allowed_roots": [str(tmp_path.parent)]}
                raise terminal.legacy.CLIError("Workspace target name conflicts")
            return result

    monkeypatch.setattr(terminal, "_save", lambda value: None)
    monkeypatch.setattr(terminal, "_host_platform", lambda: "windows")
    with pytest.raises(terminal.legacy.CLIError, match="Workspace target name conflicts"):
        terminal.ensure_workspace(RacingClient(), {}, tmp_path)


def test_project_test_command_detects_python(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    assert terminal._project_test_command(tmp_path) == "python -m pytest -q"
