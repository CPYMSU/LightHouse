from __future__ import annotations

from base64 import b64encode
import json

import httpx
import pytest

from lighthouse.opencode_client import OpenCodeClient, OpenCodeClientError


ORIGIN = "http://127.0.0.1:49123"
PASSWORD = "test-local-service-password"


def test_client_uses_pinned_v2_routes_and_payloads(tmp_path):
    requests = []
    session = {"id": "ses_test", "title": "Demo", "location": {"directory": str(tmp_path)}}
    pending = {"id": "per_demo", "sessionID": "ses_test", "action": "edit", "resources": ["note.txt"]}
    role_rule = {"action": "edit", "resource": "*", "effect": "ask"}
    expected_auth = "Basic " + b64encode(f"opencode:{PASSWORD}".encode()).decode()
    responses = iter([
        (200, {"version": "2.5.0", "pid": 123}),
        (200, {"data": session}),
        (200, {"data": session}),
        (200, {"data": session}),
        (200, {"data": {"ses_test": {"type": "running"}}}),
        (200, {"data": {"id": "msg_demo", "type": "user"}}),
        (200, {"data": [{"type": "assistant"}, {"type": "user"}], "cursor": {}}),
        (200, {"data": [{"id": "msg_demo"}]}),
        (204, None),
        (200, {"data": [pending]}),
        (204, None),
        (204, None),
        (200, {"interrupted": True}),
    ])

    def respond(request):
        assert request.headers["authorization"] == expected_auth
        assert request.headers["accept"] == "application/json"
        requests.append((
            request.method, request.url.path,
            json.loads(request.content) if request.content else None,
            dict(request.url.params),
        ))
        status, data = next(responses)
        return httpx.Response(status) if data is None else httpx.Response(status, json=data)

    with OpenCodeClient(ORIGIN, PASSWORD, transport=httpx.MockTransport(respond)) as client:
        assert client.health()["version"] == "2.5.0"
        assert client.create_session(
            tmp_path, "Demo", [role_rule], provider_id="example", model_id="example/model",
        ) == session
        assert client.session("ses_test") == session
        assert client.update_session_permissions("ses_test", [role_rule]) is None
        assert client.active_sessions() == {"ses_test": {"type": "running"}}
        assert client.prompt(
            "ses_test", "hello", resume=False, message_id="msg_demo",
        ) == {"id": "msg_demo", "type": "user"}
        assert client.messages("ses_test") == [{"type": "user"}, {"type": "assistant"}]
        assert client.queued_messages("ses_test") == [{"id": "msg_demo"}]
        assert client.cancel_queued_message("ses_test", "msg_demo") is None
        assert client.permissions("ses_test") == [pending]
        assert client.reply_permission("ses_test", "per_demo", "once") is None
        assert client.reply_permission("ses_test", "per_demo", "reject") is None
        assert client.abort("ses_test") is True

    assert requests == [
        ("GET", "/api/info", None, {}),
        ("POST", "/api/session", {
            "title": "Demo", "location": {"directory": str(tmp_path)},
            "permissions": [role_rule], "model": {"providerID": "example", "id": "example/model"},
        }, {}),
        ("GET", "/api/session/ses_test", None, {}),
        ("PATCH", "/api/session/ses_test", {"permissions": [role_rule]}, {}),
        ("GET", "/api/session/active", None, {}),
        ("POST", "/api/session/ses_test/prompt", {"text": "hello", "resume": False, "id": "msg_demo"}, {}),
        ("GET", "/api/session/ses_test/message", None, {"limit": "200", "order": "desc"}),
        ("GET", "/api/session/ses_test/inbox", None, {}),
        ("DELETE", "/api/session/ses_test/inbox/msg_demo", None, {}),
        ("GET", "/api/session/ses_test/permission", None, {}),
        ("POST", "/api/session/ses_test/permission/per_demo/reply", {"decision": "once"}, {}),
        ("POST", "/api/session/ses_test/permission/per_demo/reply", {"decision": "reject"}, {}),
        ("POST", "/api/session/ses_test/interrupt", None, {}),
    ]


@pytest.mark.parametrize("url", [
    "http://example.invalid",
    "http://localhost:49123",
    "http://127.0.0.1.example.invalid",
    "http://127.0.0.1/api",
    "http://127.0.0.1/?query=1",
    "http://127.0.0.1/#fragment",
    "http://user:other-password@127.0.0.1:49123",
])
def test_non_loopback_origins_are_rejected_without_leaking_url(url):
    with pytest.raises(ValueError, match="loopback HTTP origin") as error:
        OpenCodeClient(url, PASSWORD)
    assert "other-password" not in str(error.value)
    assert PASSWORD not in str(error.value)


def test_client_rejects_bad_ids_broad_approvals_and_incomplete_model_refs(tmp_path):
    def unexpected(request):
        pytest.fail("The invalid input must be rejected before making an API request.")

    with OpenCodeClient(ORIGIN, PASSWORD, transport=httpx.MockTransport(unexpected)) as client:
        with pytest.raises(ValueError, match="identifier"):
            client.session("ses_test/../../info")
        with pytest.raises(ValueError, match="identifier"):
            client.reply_permission("ses_test", "per_%2Fother", "once")
        with pytest.raises(ValueError, match="once or reject"):
            client.reply_permission("ses_test", "per_test", "always")
        with pytest.raises(ValueError, match="both"):
            client.create_session(tmp_path, "Demo", provider_id="example")


def test_redirect_is_never_followed_and_http_errors_do_not_echo_secrets():
    requests = []

    def redirect(request):
        requests.append(request.url.host)
        return httpx.Response(
            307, headers={"Location": "https://example.invalid"},
            text=f"This response echoes {PASSWORD}.",
        )

    with OpenCodeClient(ORIGIN, PASSWORD, transport=httpx.MockTransport(redirect)) as client:
        with pytest.raises(OpenCodeClientError, match="HTTP 307") as error:
            client.info()
    assert requests == ["127.0.0.1"]
    assert error.value.status_code == 307
    assert PASSWORD not in str(error.value)
    assert "example.invalid" not in str(error.value)


def test_timeout_and_malformed_responses_have_sanitized_messages():
    def timeout(request):
        raise httpx.ReadTimeout(f"Secret: {PASSWORD}", request=request)

    with OpenCodeClient(ORIGIN, PASSWORD, transport=httpx.MockTransport(timeout)) as client:
        with pytest.raises(OpenCodeClientError, match="timed out") as error:
            client.info()
    assert PASSWORD not in str(error.value)

    def malformed(request):
        return httpx.Response(200, text=f"<html>{PASSWORD}</html>")

    with OpenCodeClient(ORIGIN, PASSWORD, transport=httpx.MockTransport(malformed)) as client:
        with pytest.raises(OpenCodeClientError, match="invalid JSON") as error:
            client.info()
    assert PASSWORD not in str(error.value)


def test_client_rejects_permission_response_for_another_session():
    def respond(request):
        return httpx.Response(200, json={"data": [{"id": "per_demo", "sessionID": "ses_other"}]})

    with OpenCodeClient(ORIGIN, PASSWORD, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(OpenCodeClientError, match="different session"):
            client.permissions("ses_test")
