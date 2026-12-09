import httpx
import pytest

from lighthouse.intensity_provider import IntensityAwareAgentBusProvider
from lighthouse.provider import AgentProtocolError, OpenAICompatibleProvider, parse_decision


def test_parse_tool_decision_is_strict():
    decision = parse_decision(
        {
            "kind": "tool",
            "capability": "system.git.status.v1",
            "arguments": {},
            "reason": "inspect",
        }
    )
    assert decision.capability == "system.git.status.v1"


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"kind": "tool", "capability": "x", "arguments": []},
        {"kind": "final", "message": ""},
        {"kind": "unknown"},
    ],
)
def test_invalid_decisions_fail_closed(value):
    with pytest.raises(AgentProtocolError):
        parse_decision(value)


def test_openai_compatible_provider_parses_json_response():
    def handler(request):
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"kind":"final","message":"done","reason":"verified"}'
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider(
        base_url="https://model.example/v1",
        api_key="secret",
        model="test",
        client=client,
    )
    decision = provider.decide(system_prompt="system", state={"task": "x"})
    assert decision.kind == "final"
    assert decision.message == "done"


@pytest.mark.parametrize("provider_class", [OpenAICompatibleProvider, IntensityAwareAgentBusProvider])
def test_provider_401_describes_key_change_without_echoing_the_response(provider_class):
    requests = []
    key = "test-provider-secret"

    def handler(request):
        requests.append(request)
        authorization = request.headers["Authorization"]
        return httpx.Response(401, json={"error": {"message": f"Rejected credential {authorization}"}})

    with httpx.Client(
        transport=httpx.MockTransport(handler), headers={"Authorization": f"Bearer {key}"}
    ) as client:
        provider = provider_class(
            base_url="https://model.example/v1",
            api_key=key,
            model="test",
            client=client,
        )
        with pytest.raises(RuntimeError, match="HTTP 401") as error:
            provider.decide(
                system_prompt="system",
                state={"work_intensity": {"reasoning_effort": "high"}},
            )

    assert len(requests) == 1
    message = str(error.value)
    assert "`lh model-key`" in message
    assert "`/model-key`" in message
    assert "`lh login`" in message
    assert "LIGHTHOUSE_MODEL_API_KEY" in message
    assert key not in message
    assert "Rejected credential" not in message
