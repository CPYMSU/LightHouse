"""Curated OpenAI-compatible Chat Completions settings for guided model setup."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPreset:
    label: str
    model_id: str


@dataclass(frozen=True)
class ProviderPreset:
    label: str
    base_url: str
    models: tuple[ModelPreset, ...]
    keys_url: str


MODEL_PROVIDERS = (
    ProviderPreset(
        label="OpenAI",
        base_url="https://api.openai.com/v1",
        # https://developers.openai.com/api/docs/models
        models=(
            ModelPreset("GPT-5.4 mini", "gpt-5.4-mini"),
            ModelPreset("GPT-5.4", "gpt-5.4"),
        ),
        keys_url="https://platform.openai.com/api-keys",
    ),
    ProviderPreset(
        label="DeepSeek",
        base_url="https://api.deepseek.com",
        # https://api-docs.deepseek.com/
        models=(
            ModelPreset("DeepSeek Flash", "deepseek-flash"),
            ModelPreset("DeepSeek V4 Pro", "deepseek-v4-pro"),
        ),
        keys_url="https://platform.deepseek.com/api_keys",
    ),
    ProviderPreset(
        label="Google Gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        # https://aistudio.google.com/docs/openai
        models=(
            ModelPreset("Gemini 4 Hydrogen", "gemini-4-hydrogen"),
            ModelPreset("Gemini 4 Neon", "gemini-4-neon"),
            ModelPreset("Gemini 4 Carbon", "gemini-4-carbon"),
        ),
        keys_url="https://aistudio.google.com/apikey",
    ),
    ProviderPreset(
        label="OpenRouter (Claude)",
        base_url="https://openrouter.ai/api/v1",
        # OpenRouter lists these models with response_format support.
        # https://openrouter.ai/api/v1/models
        models=(
            ModelPreset("Claude Haiku 4.5", "anthropic/claude-haiku-4.5"),
            ModelPreset("Claude Sonnet 5.5", "anthropic/claude-sonnet-5.5"),
            ModelPreset("Claude Opus 5.5", "anthropic/claude-opus-5.5"),
        ),
        keys_url="https://openrouter.ai/keys",
    ),
    ProviderPreset(
        label="Mistral AI",
        base_url="https://api.mistral.ai/openai/v1",
        # https://docs.mistral.ai/inference/conversations/chat-completion
        models=(
            ModelPreset("Mistral Small", "mistral-small-latest"),
            ModelPreset("Mistral Medium", "mistral-medium-latest"),
        ),
        keys_url="https://console.mistral.ai/api-keys",
    ),
)


def provider_for_url(base_url: str) -> ProviderPreset | None:
    """Recognize preset endpoints in previously saved configurations."""
    normalized = base_url.strip().rstrip("/").removesuffix("/chat/completions")
    if normalized == "https://api.deepseek.com/v1":
        normalized = "https://api.deepseek.com"
    return next((provider for provider in MODEL_PROVIDERS if provider.base_url == normalized), None)
