"""Loopback HTTP client for the OpenCode v2.5.0 protocol."""

from __future__ import annotations

from ipaddress import ip_address
from pathlib import Path
import re
from typing import Any, Literal, Self

import httpx


class OpenCodeClientError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _loopback_url(base_url: str) -> httpx.URL:
    try:
        url = httpx.URL(base_url)
        if (
            url.scheme == "http"
            and ip_address(url.host).is_loopback
            and not (url.userinfo or url.query or url.fragment)
            and url.path == "/"
        ):
            return url
    except (httpx.InvalidURL, ValueError):
        pass
    raise ValueError("The OpenCode API URL must be a loopback HTTP origin.")


def _route_id(value: str, prefix: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", value):
        raise ValueError("Invalid OpenCode identifier.")
    return value


class OpenCodeClient:
    def __init__(
        self,
        base_url: str,
        password: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        url = _loopback_url(base_url)
        if not password.strip():
            raise ValueError("The OpenCode loopback server password is required.")
        self._http = httpx.Client(
            base_url=url,
            auth=httpx.BasicAuth("opencode", password),
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(8, connect=2),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, action: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.TimeoutException:
            raise OpenCodeClientError(f"OpenCode timed out while trying to {action}.") from None
        except httpx.RequestError:
            raise OpenCodeClientError(f"Could not reach OpenCode to {action}.") from None
        if not response.is_success:
            raise OpenCodeClientError(
                f"OpenCode could not {action} (HTTP {response.status_code}).",
                status_code=response.status_code,
            )
        return response

    @staticmethod
    def _result(
        response: httpx.Response, action: str, *, items: bool = False, wrapped: bool = True,
    ) -> Any:
        try:
            value = response.json()
        except ValueError:
            raise OpenCodeClientError(f"OpenCode returned invalid JSON while trying to {action}.") from None
        if wrapped:
            value = value.get("data") if isinstance(value, dict) else None
        if items and isinstance(value, list) and all(isinstance(item, dict) for item in value):
            return value
        if not items and isinstance(value, dict):
            return value
        raise OpenCodeClientError(f"OpenCode returned unexpected data while trying to {action}.")

    def info(self) -> dict[str, Any]:
        action = "read server info"
        response = self._request("GET", "/api/info", action)
        info = self._result(response, action, wrapped=False)
        if not isinstance(info.get("version"), str) or type(info.get("pid")) is not int:
            raise OpenCodeClientError("OpenCode returned incomplete server info.")
        return info

    def health(self) -> dict[str, Any]:
        return self.info()

    def models(self) -> list[dict[str, Any]]:
        action = "read the model catalog"
        return self._result(self._request("GET", "/api/model", action), action, items=True)

    def create_session(
        self,
        cwd: str | Path,
        title: str,
        permissions: list[dict[str, Any]] | None = None,
        *,
        provider_id: str | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        directory = Path(cwd)
        if not directory.is_absolute():
            raise ValueError("The OpenCode workspace must be an absolute path.")
        if (provider_id is None) != (model_id is None):
            raise ValueError("Specify both an OpenCode provider and model.")
        payload: dict[str, Any] = {"title": title, "location": {"directory": str(directory)}}
        if permissions is not None:
            payload["permissions"] = permissions
        if provider_id is not None:
            if not provider_id.strip() or not (model_id or "").strip():
                raise ValueError("The OpenCode provider and model must be nonempty.")
            payload["model"] = {"providerID": provider_id, "id": model_id}
        action = "create the session"
        return self._result(self._request("POST", "/api/session", action, json=payload), action)

    def session(self, session_id: str) -> dict[str, Any]:
        session_id = _route_id(session_id, "ses")
        action = "read the session"
        value = self._result(self._request("GET", f"/api/session/{session_id}", action), action)
        if value.get("id") != session_id:
            raise OpenCodeClientError("OpenCode returned a different session.")
        return value

    def update_session_permissions(self, session_id: str, permissions: list[dict[str, Any]]) -> None:
        session_id = _route_id(session_id, "ses")
        self._request(
            "PATCH", f"/api/session/{session_id}", "update the session permissions",
            json={"permissions": permissions},
        )

    def active_sessions(self) -> dict[str, Any]:
        action = "list active sessions"
        return self._result(self._request("GET", "/api/session/active", action), action)

    def messages(self, session_id: str) -> list[dict[str, Any]]:
        """Return the most recent page of delivered messages, oldest first."""
        session_id = _route_id(session_id, "ses")
        action = "read the session messages"
        response = self._request(
            "GET", f"/api/session/{session_id}/message", action,
            params={"limit": 200, "order": "desc"},
        )
        return list(reversed(self._result(response, action, items=True)))

    def prompt(
        self, session_id: str, text: str, *, resume: bool = True, message_id: str | None = None,
    ) -> dict[str, Any]:
        """Queue a message. The response does not wait for model execution."""
        session_id = _route_id(session_id, "ses")
        action = "queue the session prompt"
        payload: dict[str, Any] = {"text": text, "resume": resume}
        if message_id is not None:
            payload["id"] = _route_id(message_id, "msg_")
        response = self._request(
            "POST", f"/api/session/{session_id}/prompt", action,
            json=payload,
        )
        return self._result(response, action)

    def queued_messages(self, session_id: str) -> list[dict[str, Any]]:
        session_id = _route_id(session_id, "ses")
        action = "read the session inbox"
        response = self._request("GET", f"/api/session/{session_id}/inbox", action)
        return self._result(response, action, items=True)

    def cancel_queued_message(self, session_id: str, message_id: str) -> None:
        session_id = _route_id(session_id, "ses")
        message_id = _route_id(message_id, "msg_")
        response = self._request(
            "DELETE", f"/api/session/{session_id}/inbox/{message_id}", "cancel the queued message",
        )
        if response.status_code != 204:
            raise OpenCodeClientError("OpenCode did not acknowledge the inbox cancellation.")

    def permissions(self, session_id: str) -> list[dict[str, Any]]:
        session_id = _route_id(session_id, "ses")
        action = "list the session's permission requests"
        response = self._request("GET", f"/api/session/{session_id}/permission", action)
        requests = self._result(response, action, items=True)
        if any(request.get("sessionID") != session_id for request in requests):
            raise OpenCodeClientError("OpenCode returned a permission request for a different session.")
        return requests

    def reply_permission(
        self, session_id: str, request_id: str, reply: Literal["once", "reject"],
    ) -> None:
        session_id = _route_id(session_id, "ses")
        request_id = _route_id(request_id, "per")
        if reply not in ("once", "reject"):
            raise ValueError("The OpenCode permission reply must be once or reject.")
        response = self._request(
            "POST", f"/api/session/{session_id}/permission/{request_id}/reply",
            "reply to the permission request", json={"decision": reply},
        )
        if response.status_code != 204:
            raise OpenCodeClientError("OpenCode did not confirm the permission reply.")

    def abort(self, session_id: str) -> bool:
        session_id = _route_id(session_id, "ses")
        action = "interrupt the session"
        response = self._request("POST", f"/api/session/{session_id}/interrupt", action)
        interrupted = self._result(response, action, wrapped=False).get("interrupted")
        if not isinstance(interrupted, bool):
            raise OpenCodeClientError("OpenCode did not report whether it interrupted the session.")
        return interrupted
