from __future__ import annotations

import json
import ssl

import httpx
import pytest

from lighthouse.intensity_provider import IntensityAwareAgentBusProvider
from lighthouse.provider import ModelConnectionError, OpenAICompatibleProvider


@pytest.mark.parametrize("provider_type", [OpenAICompatibleProvider, IntensityAwareAgentBusProvider])
def test_provider_retries_raw_tls_eof_and_reports_a_bounded_failure(provider_type, monkeypatch):
    attempts = []
    monkeypatch.setattr("lighthouse.provider.time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.method)
        raise ssl.SSLEOFError("UNEXPECTED_EOF_WHILE_READING")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = provider_type(
            base_url="https://model.example/v1",
            api_key="test-key",
            model="test-model",
            client=client,
            transport_retries=2,
        )
        with pytest.raises(ModelConnectionError, match="interrupted after 3 attempts"):
            provider.decide(system_prompt="Decide.", state={})
    assert attempts == ["POST", "POST", "POST"]


def test_provider_does_not_retry_an_invalid_tls_certificate(monkeypatch):
    attempts = []
    monkeypatch.setattr("lighthouse.provider.time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.method)
        raise httpx.ConnectError("CERTIFICATE_VERIFY_FAILED", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatibleProvider(
            base_url="https://model.example/v1", api_key="test-key", model="test-model", client=client,
            transport_retries=2,
        )
        with pytest.raises(ModelConnectionError, match="Could not verify the HTTPS certificate"):
            provider.decide(system_prompt="Decide.", state={})
    assert attempts == ["POST"]


def test_intensity_fallback_still_retries_a_disconnected_model_request(monkeypatch):
    attempts = []
    monkeypatch.setattr("lighthouse.provider.time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content).get("reasoning_effort"))
        if len(attempts) == 1:
            return httpx.Response(400)
        if len(attempts) == 2:
            raise httpx.ConnectError("connection closed", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"kind":"final","message":"done"}'}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = IntensityAwareAgentBusProvider(
            base_url="https://model.example/v1", api_key="test-key", model="test-model", client=client,
            transport_retries=1,
        )
        decision = provider.decide(system_prompt="Decide.", state={"work_intensity": {"reasoning_effort": "high"}})
    assert decision.message == "done"
    assert attempts == ["high", None, None]


def test_provider_retries_transport_failure_and_records_exact_usage():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ReadError("unexpected EOF", request=request)
        return httpx.Response(
            200,
            request=request,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"kind":"final","message":"done","reason":"ok"}'
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 18,
                    "total_tokens": 138,
                    "prompt_tokens_details": {"cached_tokens": 40},
                    "completion_tokens_details": {"reasoning_tokens": 4},
                },
            },
        )

    recorded = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(
        base_url="https://model.example/v1",
        api_key="secret",
        model="test-model",
        client=client,
        usage_recorder=recorded.append,
        transport_retries=1,
    )
    decision = provider.decide(
        system_prompt="Decide.",
        state={
            "run": {"id": "run-1", "workspace_id": "workspace-1"},
            "usage_context": {"conversation_id": "conversation-1"},
        },
    )
    assert decision.kind == "final"
    assert calls["count"] == 2
    assert len(recorded) == 1
    assert recorded[0]["input_tokens"] == 120
    assert recorded[0]["output_tokens"] == 18
    assert recorded[0]["cached_input_tokens"] == 40
    assert recorded[0]["reasoning_tokens"] == 4
    assert recorded[0]["total_tokens"] == 138
    assert recorded[0]["estimated"] is False
    assert recorded[0]["run_id"] == "run-1"
    assert recorded[0]["conversation_id"] == "conversation-1"


def test_provider_marks_locally_estimated_usage_when_provider_omits_usage():
    request = httpx.Request("POST", "https://model.example/v1/chat/completions")
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda incoming: httpx.Response(
                200,
                request=incoming,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '{"summary":"ok","findings":[],"complete":true}'
                            }
                        }
                    ]
                },
            )
        )
    )
    recorded = []
    provider = OpenAICompatibleProvider(
        base_url="https://model.example/v1",
        api_key="secret",
        model="test-model",
        client=client,
        usage_recorder=recorded.append,
    )
    provider.distill(kind="specialist_work", payload={"role": "research", "goal": "study"})
    assert recorded[0]["estimated"] is True
    assert recorded[0]["total_tokens"] > 0
    assert recorded[0]["call_kind"] == "agent:research"
