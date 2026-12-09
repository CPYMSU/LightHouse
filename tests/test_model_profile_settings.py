import pytest

from lighthouse import config
from lighthouse.secrets import canonical_model_base_url, model_key_service


def test_saved_profile_uses_its_own_endpoint_and_key(monkeypatch):
    endpoint = "https://api.example.test/v1"
    local = {
        "model_key_source": "saved",
        "model_base_url": endpoint,
        "model": "new-model",
        "model_json_mode": False,
    }
    monkeypatch.setattr(config, "local_config", lambda: local)
    monkeypatch.setattr(config, "control_api_key", lambda: "control-credential-for-test")
    keys = {model_key_service(endpoint): "saved-key"}
    monkeypatch.setattr(config, "keychain_get", keys.get)
    monkeypatch.setattr(config, "model_api_key", lambda: "previous-key")
    monkeypatch.setenv("LIGHTHOUSE_MODEL_BASE_URL", "https://previous.example.test")
    monkeypatch.setenv("LIGHTHOUSE_MODEL", "previous-model")
    monkeypatch.setenv("LIGHTHOUSE_MODEL_JSON_MODE", "1")

    settings = config.Settings.from_env()
    assert (settings.model_base_url, settings.model, settings.model_api_key) == (
        endpoint, "new-model", "saved-key",
    )
    assert settings.model_json_mode is False

    keys.clear()
    assert config.Settings.from_env().model_api_key == ""

    local.pop("model_key_source")
    settings = config.Settings.from_env()
    assert settings.model_base_url == "https://previous.example.test"
    assert settings.model_api_key == "previous-key"
    assert settings.model_json_mode is True


@pytest.mark.parametrize("invalid", ["ftp://host", "https://user@host", "https://host?q=a", "https://host#x", "https://host:bad"])
def test_model_api_url_rejects_invalid_or_credential_bearing_urls(invalid):
    with pytest.raises(ValueError):
        canonical_model_base_url(invalid)


def test_saved_key_identity_preserves_endpoint_path():
    assert model_key_service("HTTPS://EXAMPLE.TEST:443/v1/") == model_key_service("https://example.test/v1")
    assert model_key_service("https://example.test/v1") != model_key_service("https://example.test/v2")
