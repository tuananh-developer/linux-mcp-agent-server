from __future__ import annotations

import base64
import json
import time
from typing import Any

import pytest

from linux_mcp_agent import privileged_approval


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


class FakeOpener:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.request_url = ""
        self.timeout = 0.0
        self.last_request_headers: dict[str, str] = {}

    def open(self, request: Any, timeout: float) -> FakeResponse:
        self.request_url = request.full_url
        self.timeout = timeout
        self.last_request_headers = dict(request.header_items())
        return FakeResponse(self.payload)


def patch_fake_opener(monkeypatch: pytest.MonkeyPatch, opener: FakeOpener) -> None:
    def fake_build_opener(*_args: object, **_kwargs: object) -> FakeOpener:
        return opener

    monkeypatch.setattr(privileged_approval, "build_opener", fake_build_opener)


def approval_config() -> dict[str, str]:
    return {
        "KEYCLOAK_ISSUER_URL": "https://auth.example/realms/linux-agent",
        "MCP_INTROSPECTION_URL": "http://127.0.0.1:8080/realms/linux-agent/protocol/openid-connect/token/introspect",
        "MCP_INTROSPECTION_CLIENT_ID": "https://mcp.home.arpa/mcp",
        "MCP_INTROSPECTION_CLIENT_SECRET": "test-secret",
        "MCP_REQUIRED_AUDIENCE": "https://mcp.example/mcp",
        "MCP_REQUIRED_SCOPE": "mcp.read",
        "MCP_REMEDIATION_APPROVER_SUBJECTS": "trusted-user,second-user",
    }


def approval_payload(subject: str = "trusted-user") -> dict[str, Any]:
    return {
        "active": True,
        "iss": "https://auth.example/realms/linux-agent",
        "exp": time.time() + 300,
        "aud": ["https://mcp.example/mcp"],
        "scope": "mcp.read",
        "client_id": "linux-observatory-browser",
        "sub": subject,
    }


def test_root_approval_reintrospects_and_accepts_allowlisted_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = FakeOpener(approval_payload())
    monkeypatch.setattr(privileged_approval, "_read_service_environment", approval_config)
    patch_fake_opener(monkeypatch, opener)

    privileged_approval.require_approved_keycloak_token("opaque-access-token")

    assert opener.request_url == approval_config()["MCP_INTROSPECTION_URL"]
    assert opener.timeout == 3.0
    authorization = opener.last_request_headers["Authorization"]
    scheme, encoded = authorization.split(" ", 1)
    assert scheme == "Basic"
    assert base64.b64decode(encoded).decode("ascii") == (
        "https%3A%2F%2Fmcp.home.arpa%2Fmcp:test-secret"
    )


def test_root_approval_rejects_a_valid_but_non_allowlisted_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = FakeOpener(approval_payload(subject="ordinary-user"))
    monkeypatch.setattr(privileged_approval, "_read_service_environment", approval_config)
    patch_fake_opener(monkeypatch, opener)

    with pytest.raises(privileged_approval.RemediationError, match="not on MCP_REMEDIATION_APPROVER_SUBJECTS"):
        privileged_approval.require_approved_keycloak_token("opaque-access-token")


def test_root_approval_rejects_inactive_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = approval_payload()
    payload["active"] = False
    opener = FakeOpener(payload)
    monkeypatch.setattr(privileged_approval, "_read_service_environment", approval_config)
    patch_fake_opener(monkeypatch, opener)

    with pytest.raises(privileged_approval.RemediationError, match="not on MCP_REMEDIATION_APPROVER_SUBJECTS"):
        privileged_approval.require_approved_keycloak_token("opaque-access-token")


def test_root_approval_rejects_wrong_audience_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = approval_payload()
    payload["aud"] = ["https://wrong.example/mcp"]
    opener = FakeOpener(payload)
    monkeypatch.setattr(privileged_approval, "_read_service_environment", approval_config)
    patch_fake_opener(monkeypatch, opener)

    with pytest.raises(privileged_approval.RemediationError, match="not on MCP_REMEDIATION_APPROVER_SUBJECTS"):
        privileged_approval.require_approved_keycloak_token("opaque-access-token")
