from pathlib import Path
from types import SimpleNamespace

import pytest

from lighthouse import database_setup, instance_entry
from lighthouse.cli import load_config, save_config


LOCAL_URL = "http://127.0.0.1:8787"
CANDIDATE = {"database_url": "postgresql://127.0.0.1:55432/lighthouse", "database_managed": True}


def test_status_uses_authenticated_api_without_installing(monkeypatch, capsys):
    requests = []
    monkeypatch.setattr(instance_entry.base_terminal, "_config", lambda: (None, {}))
    monkeypatch.setattr(
        instance_entry.base_terminal, "_client",
        lambda _: SimpleNamespace(
            request=lambda *args: requests.append(args) or {"mode": "basic"},
        ),
    )
    monkeypatch.setattr(instance_entry, "install_database", lambda **_: pytest.fail("status started setup"))

    assert instance_entry.main(["database", "status"]) == 0
    assert requests == [("GET", "/v1/admin/database")]
    assert '"mode": "basic"' in capsys.readouterr().out


def test_external_url_is_only_passed_through_child_environment(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "install-windows-database.ps1").touch()
    monkeypatch.setenv("LIGHTHOUSE_DATABASE_URL", "postgresql://old-host/lh")
    commands = []

    def run(command, **kwargs):
        assert kwargs["capture_stdout"] is False
        commands.append((command, kwargs["env"]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(database_setup, "_run", run)
    dsn = "postgresql://db.example.invalid/lh"
    database_setup._prepare_database(tmp_path, tmp_path / "candidate.json", dsn)
    database_setup._prepare_database(tmp_path, tmp_path / "candidate.json", "")
    assert dsn not in commands[0][0]
    assert commands[0][0][-2:] == ["-Mode", "External"]
    assert commands[0][1]["LIGHTHOUSE_DATABASE_URL"] == dsn
    assert commands[1][0][-2:] == ["-Mode", "Managed"]
    assert "LIGHTHOUSE_DATABASE_URL" not in commands[1][1]


def test_activation_failure_restores_previous_database_and_other_config(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    staging = tmp_path / "stage"
    staging.mkdir()
    before = {"database_mode": "basic"}
    save_config(config, {**before, "model": "existing"})
    monkeypatch.setattr(database_setup, "_health", lambda _: {"runtime_id": "old", "database_mode": "basic"})
    monkeypatch.setattr(database_setup, "_protect", lambda *_: None)
    transitions = []
    monkeypatch.setattr(database_setup, "_stop_service", lambda *_: transitions.append("stop"))

    def start(_, *, mode, previous_runtime):
        transitions.append(mode)
        assert previous_runtime == "old"
        if mode == "postgres":
            assert database_setup._database_config(load_config(config)) == CANDIDATE
            save_config(config, {**load_config(config), "model": "updated"})
            raise database_setup.DatabaseSetupError("PostgreSQL did not start")
        assert load_config(config) == {**before, "model": "updated"}
        return {"runtime_id": "restored", "database_mode": "basic"}

    monkeypatch.setattr(database_setup, "_start_service", start)
    with pytest.raises(database_setup.DatabaseSetupError, match="previous configuration was restored"):
        database_setup._activate_database(config, LOCAL_URL, before, CANDIDATE, staging, "S-1-5-1")
    assert transitions == ["stop", "postgres", "stop", None]


def test_start_waits_for_a_new_runtime_and_required_backend(monkeypatch):
    health_checks = iter([
        {"runtime_id": "old", "database_mode": "postgres"},
        {"runtime_id": "new", "database_mode": "basic"},
    ])
    monkeypatch.setattr(database_setup, "_task", lambda _: SimpleNamespace(returncode=0))
    monkeypatch.setattr(database_setup, "_health", lambda _: next(health_checks))
    monkeypatch.setattr(database_setup.time, "sleep", lambda _: None)
    with pytest.raises(database_setup.DatabaseSetupError, match="restarted in basic mode"):
        database_setup._start_service(LOCAL_URL, mode="postgres", previous_runtime="old")
