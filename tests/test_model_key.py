from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from prompt_toolkit.history import DummyHistory

from lighthouse import terminal, terminal_v4


@pytest.fixture
def installed_terminal(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config = {
        "url": "http://127.0.0.1:8794",
        "instance_id": "default",
        "model_base_url": "https://api.example.invalid/v1",
        "model": "test-chat",
        "database_enabled": False,
        "database_url": "postgresql://saved.example.invalid/lighthouse",
    }
    terminal.legacy.save_config(config_path, config)
    monkeypatch.setenv("LIGHTHOUSE_CONFIG", str(config_path))
    for name in ("LIGHTHOUSE_URL", "LIGHTHOUSE_INSTANCE_ID", "LIGHTHOUSE_MODEL_API_KEY", "LIGHTHOUSE_MODEL_BASE_URL", "LIGHTHOUSE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(terminal, "keychain_available", lambda: True)
    monkeypatch.setattr(terminal, "control_api_key", lambda: "local-control-key")
    store = {terminal.MODEL_KEY_SERVICE: "old-key"}
    monkeypatch.setattr(terminal, "keychain_get", store.get)
    monkeypatch.setattr(terminal, "keychain_set", store.__setitem__)
    monkeypatch.setattr(terminal, "keychain_delete", lambda service: store.pop(service, None) is not None)
    notices = []
    ui = SimpleNamespace(
        notice=lambda _, message, **kwargs: notices.append(message),
        console=SimpleNamespace(print=lambda text: notices.append(str(text))),
        error=notices.append,
    )
    return SimpleNamespace(config_path=config_path, config=config, store=store, ui=ui, notices=notices)


def test_model_key_rotates_secret_and_reloads_without_writing_config(installed_terminal, monkeypatch):
    mock = installed_terminal
    original_config = mock.config_path.read_bytes()
    runtime_keys = []
    monkeypatch.setattr(terminal, "_masked_key", lambda _: "new-key")
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: runtime_keys.append(mock.store[terminal.MODEL_KEY_SERVICE]))

    assert terminal.model_key(ui=mock.ui) == 0
    assert runtime_keys == ["new-key"]
    assert mock.config_path.read_bytes() == original_config
    assert "new-key" not in " ".join(mock.notices)


@pytest.mark.parametrize("previous", ("old-key", None))
def test_model_key_restores_store_and_restarts_on_reload_failure(installed_terminal, monkeypatch, previous):
    mock = installed_terminal
    if previous is None:
        mock.store.clear()
    runtime_keys = []
    monkeypatch.setattr(terminal, "_masked_key", lambda _: "new-key")

    def reload():
        runtime_keys.append(mock.store.get(terminal.MODEL_KEY_SERVICE))
        if len(runtime_keys) == 1:
            raise terminal.legacy.CLIError("upstream error included new-key")

    monkeypatch.setattr(terminal, "_restart_background_service", reload)
    with pytest.raises(terminal.legacy.CLIError, match="lh doctor") as error:
        terminal.model_key(ui=mock.ui)
    assert "new-key" not in str(error.value)
    assert runtime_keys == ["new-key", previous]
    assert mock.store.get(terminal.MODEL_KEY_SERVICE) == previous


@pytest.mark.parametrize("cancel", (None, KeyboardInterrupt, EOFError))
def test_model_key_canceled_without_mutating_the_store(installed_terminal, monkeypatch, cancel):
    mock = installed_terminal

    def prompt(_):
        if cancel:
            raise cancel()
        return ""

    monkeypatch.setattr(terminal, "_masked_key", prompt)
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: pytest.fail("canceled key restarted service"))
    assert terminal.model_key(ui=mock.ui) == 0
    assert mock.store[terminal.MODEL_KEY_SERVICE] == "old-key"


def test_model_key_respects_explicit_environment_override(installed_terminal, monkeypatch):
    mock = installed_terminal
    monkeypatch.setenv("LIGHTHOUSE_MODEL_API_KEY", "override-secret")
    monkeypatch.setattr(terminal, "_masked_key", lambda _: pytest.fail("override still active"))
    with pytest.raises(terminal.legacy.CLIError, match="LIGHTHOUSE_MODEL_API_KEY takes precedence") as error:
        terminal.model_key(ui=mock.ui)
    assert "override-secret" not in str(error.value)
    assert mock.store[terminal.MODEL_KEY_SERVICE] == "old-key"


def test_key_prompt_masks_input_without_history(monkeypatch):
    terminal_stream = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(terminal, "sys", SimpleNamespace(stdin=terminal_stream, stdout=terminal_stream))

    def masked_prompt(label, **kwargs):
        assert label == "New model key: "
        assert kwargs["is_password"] is True
        assert isinstance(kwargs["history"], DummyHistory)
        assert kwargs["enable_open_in_editor"] is False
        return " new-key "

    monkeypatch.setattr(terminal, "prompt", masked_prompt)
    assert terminal._masked_key("New model key: ") == "new-key"


@pytest.mark.parametrize(
    "term,input_is_tty,output_is_tty",
    [("dumb", True, True), ("unknown", True, True), ("xterm", False, True), ("xterm", True, False)],
)
def test_key_prompt_refuses_unsafe_terminals(monkeypatch, term, input_is_tty, output_is_tty):
    monkeypatch.setenv("TERM", term)
    monkeypatch.setattr(
        terminal,
        "sys",
        SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: input_is_tty),
            stdout=SimpleNamespace(isatty=lambda: output_is_tty),
        ),
    )
    monkeypatch.setattr(terminal, "prompt", lambda *args, **kwargs: pytest.fail("unsafe prompt"))
    with pytest.raises(terminal.legacy.CLIError, match="interactive terminal that can mask"):
        terminal._masked_key("New model key: ")


@pytest.mark.parametrize("cancel", [True, False])
def test_login_uses_masked_key_input_and_keeps_config_if_canceled(installed_terminal, monkeypatch, cancel):
    mock = installed_terminal
    original_config = mock.config_path.read_bytes()
    monkeypatch.setattr(terminal, "control_api_key", lambda: "")
    picks = iter(("1", "1", "1"))
    monkeypatch.setattr("builtins.input", lambda _: next(picks))
    prompts = []
    reloads = []

    def masked_prompt(label):
        prompts.append(label)
        return "" if cancel else "new-model-key"

    monkeypatch.setattr(terminal, "_masked_key", masked_prompt)
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: reloads.append(True))
    assert terminal.login(ui=mock.ui) == 0
    assert len(prompts) == 1
    assert all("shown as *" in label for label in prompts)
    if cancel:
        assert mock.store == {terminal.MODEL_KEY_SERVICE: "old-key"}
        assert mock.config_path.read_bytes() == original_config
        assert reloads == []
    else:
        profile = terminal.legacy.load_config(mock.config_path)
        preset = terminal.MODEL_PROVIDERS[0]
        assert profile["model_base_url"] == preset.base_url
        assert profile["model"] == preset.models[0].model_id
        assert profile["model_key_source"] == "saved"
        assert profile["database_url"] == mock.config["database_url"]
        assert len(mock.store[terminal.CONTROL_KEY_SERVICE]) == 64
        assert mock.store[terminal.model_key_service(preset.base_url)] == "new-model-key"
        assert mock.store[terminal.MODEL_KEY_SERVICE] == "old-key"
        assert reloads == [True]


def test_login_migrates_legacy_key_only_when_current_endpoint_matches(installed_terminal, monkeypatch):
    mock = installed_terminal
    pick_current_custom = str(len(terminal.MODEL_PROVIDERS) + 1)
    picks = iter((pick_current_custom, "1", "1"))
    monkeypatch.setattr("builtins.input", lambda _: next(picks))
    monkeypatch.setattr(terminal, "_masked_key", lambda _: pytest.fail("existing key was not offered"))
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: None)

    assert terminal.login(ui=mock.ui) == 0
    assert mock.store[terminal.model_key_service(mock.config["model_base_url"])] == "old-key"
    assert mock.store[terminal.MODEL_KEY_SERVICE] == "old-key"
    assert terminal.legacy.load_config(mock.config_path)["model_key_source"] == "saved"


def test_login_does_not_migrate_legacy_key_under_endpoint_override(installed_terminal, monkeypatch):
    mock = installed_terminal
    monkeypatch.setenv("LIGHTHOUSE_MODEL_BASE_URL", "https://other.example.invalid/v1")
    pick_custom = str(len(terminal.MODEL_PROVIDERS) + 2)
    picks = iter((pick_custom, mock.config["model_base_url"], "1", mock.config["model"], "1"))
    monkeypatch.setattr("builtins.input", lambda _: next(picks))
    monkeypatch.setattr(terminal, "_masked_key", lambda _: "new-key-for-selected-endpoint")
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: None)

    assert terminal.login(ui=mock.ui) == 0
    assert mock.store[terminal.model_key_service(mock.config["model_base_url"])] == "new-key-for-selected-endpoint"
    assert mock.store[terminal.MODEL_KEY_SERVICE] == "old-key"


def test_login_reuses_only_the_selected_endpoints_saved_key(installed_terminal, monkeypatch):
    mock = installed_terminal
    chosen, other = terminal.MODEL_PROVIDERS[:2]
    service = terminal.model_key_service(chosen.base_url)
    other_service = terminal.model_key_service(other.base_url)
    mock.store.update({service: "matching-key", other_service: "other-key"})
    picks = iter(("1", "1", "1"))
    monkeypatch.setattr("builtins.input", lambda _: next(picks))
    monkeypatch.setattr(terminal, "_masked_key", lambda _: pytest.fail("matching key was not offered"))
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: None)

    assert terminal.login(ui=mock.ui) == 0
    assert mock.store[service] == "matching-key"
    assert mock.store[other_service] == "other-key"


def test_login_restores_profile_and_keys_when_service_reload_fails(installed_terminal, monkeypatch):
    mock = installed_terminal
    preset = terminal.MODEL_PROVIDERS[0]
    service = terminal.model_key_service(preset.base_url)
    mock.store[service] = "previous-scoped-key"
    picks = iter(("1", "1", "2"))
    monkeypatch.setattr("builtins.input", lambda _: next(picks))
    monkeypatch.setattr(terminal, "_masked_key", lambda _: "replacement-key")
    restarts = []

    def restart():
        current = terminal.legacy.load_config(mock.config_path)
        restarts.append((current["model_base_url"], mock.store[service]))
        if len(restarts) == 1:
            terminal.legacy.save_config(mock.config_path, {**current, "workspace": "changed"})
            raise terminal.legacy.CLIError("replacement-key appeared in native error")

    monkeypatch.setattr(terminal, "_restart_background_service", restart)
    with pytest.raises(terminal.legacy.CLIError, match="previous model settings were restored") as error:
        terminal.login(ui=mock.ui)
    assert "replacement-key" not in str(error.value)
    assert restarts == [(preset.base_url, "replacement-key"), (mock.config["model_base_url"], "previous-scoped-key")]
    assert terminal.legacy.load_config(mock.config_path) == {**mock.config, "workspace": "changed"}


def test_terminal_save_preserves_model_changed_by_another_terminal(installed_terminal):
    mock = installed_terminal
    profile = {
        "model_base_url": terminal.MODEL_PROVIDERS[0].base_url,
        "model": terminal.MODEL_PROVIDERS[0].models[0].model_id,
        "model_key_source": "saved",
        "model_json_mode": False,
    }
    terminal.legacy.save_config(mock.config_path, {**mock.config, **profile})
    terminal._save({**mock.config, "workspace": "new-workspace"})
    assert terminal.legacy.load_config(mock.config_path) == {**mock.config, **profile, "workspace": "new-workspace"}


def test_saved_profile_rotates_and_removes_only_its_endpoint_key(installed_terminal, monkeypatch):
    mock = installed_terminal
    preset, other = terminal.MODEL_PROVIDERS[:2]
    scoped = terminal.model_key_service(preset.base_url)
    other_scoped = terminal.model_key_service(other.base_url)
    terminal.legacy.save_config(mock.config_path, {
        **mock.config, "model_base_url": preset.base_url, "model_key_source": "saved",
    })
    mock.store.update({scoped: "previous-key", other_scoped: "other-key"})
    monkeypatch.setenv("LIGHTHOUSE_MODEL_API_KEY", "unused-environment-key")
    monkeypatch.setattr(terminal, "_masked_key", lambda _: "new-key")
    reloaded = []
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: reloaded.append(mock.store.get(scoped)))

    assert terminal.model_key(ui=mock.ui) == 0
    assert terminal.logout(ui=mock.ui) == 0
    assert reloaded == ["new-key", None]
    assert mock.store == {terminal.MODEL_KEY_SERVICE: "old-key", other_scoped: "other-key"}


@pytest.mark.parametrize(("slash_command", "command_handler"), [("/model-key", "model_key"), ("/login", "login")])
def test_interactive_credential_failure_leaves_prompt_open(monkeypatch, slash_command, command_handler):
    lines = iter([slash_command, "/exit"])
    errors = []
    ui = SimpleNamespace(prompt=lambda **kwargs: next(lines), session=lambda _: None, busy=lambda _: nullcontext(), error=errors.append)
    monkeypatch.setattr(terminal_v4, "ObservatoryTerminal", lambda **kwargs: ui)
    monkeypatch.setattr(terminal, "_config", lambda: (None, {}))
    for method in ("_save", "_client", "ensure_workspace", "_redraw"):
        monkeypatch.setattr(terminal, method, lambda *args: None)
    for method in ("_auto_command", "_observe_command", "_intensity_command"):
        monkeypatch.setattr(terminal_v4, method, lambda *args, **kwargs: None)
    monkeypatch.setattr(terminal_v4.durable, "_scan_memory", lambda *args: None)

    def fail(**kwargs):
        raise terminal.legacy.CLIError("Service reload failed.")

    monkeypatch.setattr(terminal, command_handler, fail)
    assert terminal_v4.interactive() == 0
    assert errors == ["Service reload failed."]
