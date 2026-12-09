import pytest

from lighthouse.model_presets import MODEL_PROVIDERS, provider_for_url


@pytest.mark.parametrize("provider", MODEL_PROVIDERS, ids=lambda provider: provider.label)
def test_recognize_saved_preset_using_base_or_chat_completion_url(provider):
    assert provider_for_url(provider.base_url) is provider
    assert provider_for_url(f" {provider.base_url}/chat/completions/ ") is provider


def test_recognize_legacy_deepseek_url_and_keep_custom_endpoint_distinct():
    assert provider_for_url("https://api.deepseek.com/v1").label == "DeepSeek"
    assert provider_for_url("https://api.deepseek.com.example.com/v1") is None
    assert provider_for_url("http://localhost:1234/v1") is None
