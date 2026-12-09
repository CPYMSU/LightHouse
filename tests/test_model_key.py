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
    for name in ("LIGHTHOUSE_URL", "LIGHTHOUSE_INSTANCE_ID", "LIGHTHOUSE_MODEL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(terminal, "keychain_available", lambda: True)
    store = {terminal.MODEL_KEY_SERVICE: "old-key"}
    monkeypatch.setattr(terminal, "keychain_get", store.get)
    monkeypatch.setattr(terminal, "keychain_set", store.__setitem__)
    monkeypatch.setattr(terminal, "keychain_delete", lambda service: store.pop(service, None) is not None)
    notices = []
    ui = SimpleNamespace(notice=lambda _, message, **kwargs: notices.append(message))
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
    monkeypatch.setattr("builtins.input", lambda _: "")
    prompts = []
    reloads = []

    def masked_prompt(label):
        prompts.append(label)
        if label.startswith("LightHouse control key"):
            return "new-control-key"
        return "" if cancel else "new-model-key"

    monkeypatch.setattr(terminal, "_masked_key", masked_prompt)
    monkeypatch.setattr(terminal, "_restart_background_service", lambda: reloads.append(True))
    assert terminal.login(ui=mock.ui) == 0
    assert len(prompts) == 2
    assert all("shown as *" in label for label in prompts)
    if cancel:
        assert mock.store == {terminal.MODEL_KEY_SERVICE: "old-key"}
        assert mock.config_path.read_bytes() == original_config
        assert reloads == []
    else:
        assert mock.store[terminal.CONTROL_KEY_SERVICE] == "new-control-key"
        assert mock.store[terminal.MODEL_KEY_SERVICE] == "new-model-key"
        assert reloads == [True]


def test_interactive_model_key_reports_errors_and_leaves_prompt_open(monkeypatch):
    lines = iter(["/model-key", "/exit"])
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

    monkeypatch.setattr(terminal, "model_key", fail)
    assert terminal_v4.interactive() == 0
    assert errors == ["Service reload failed."]
