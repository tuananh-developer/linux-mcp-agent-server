"""Independent Keycloak authorization for the privileged remediation CLI."""
from __future__ import annotations

import base64
import json
import os
import shlex
import stat
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote_plus, urlencode
from urllib.request import ProxyHandler, Request, build_opener

from linux_mcp_agent.auth_claims import validate_introspection_payload
from linux_mcp_agent.remediation import RemediationError

_ENV_FILE = Path("/etc/linux-mcp-agent/server.env")
_APPROVER_SUBJECTS_KEY = "MCP_REMEDIATION_APPROVER_SUBJECTS"


def _read_service_environment() -> dict[str, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(_ENV_FILE, flags)
    except OSError as exc:
        raise RemediationError("Cannot read the protected MCP service environment") from exc
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_mode & 0o022
            or metadata.st_size > 65_536
        ):
            raise RemediationError("The MCP service environment file is not safely protected")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            lines = stream.readlines()
    finally:
        if fd >= 0:
            os.close(fd)

    wanted = {
        "KEYCLOAK_ISSUER_URL",
        "MCP_INTROSPECTION_URL",
        "MCP_INTROSPECTION_CLIENT_ID",
        "MCP_INTROSPECTION_CLIENT_SECRET",
        "MCP_REQUIRED_AUDIENCE",
        "MCP_REQUIRED_SCOPE",
        _APPROVER_SUBJECTS_KEY,
    }
    values: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if key not in wanted:
            continue
        try:
            parts = shlex.split(raw_value, comments=True, posix=True)
        except ValueError:
            raise RemediationError("The MCP service environment has invalid quoting") from None
        if key == _APPROVER_SUBJECTS_KEY and not parts:
            values[key] = ""
            continue
        if len(parts) != 1:
            raise RemediationError("The MCP service environment contains an invalid authorization setting")
        values[key] = parts[0]
    required = wanted - {_APPROVER_SUBJECTS_KEY}
    if required - values.keys() or not all(values.get(key, "") for key in required):
        raise RemediationError("The MCP service environment lacks Keycloak approval settings")
    values.setdefault(_APPROVER_SUBJECTS_KEY, "")
    return values


def require_approved_keycloak_token(token: str) -> None:
    """Re-introspect the caller token as root; never trust app-supplied scope claims."""
    if not 1 <= len(token) <= 8192 or not token.isascii():
        raise RemediationError("A valid Keycloak access token is required for shell approval")
    config = _read_service_environment()
    # OAuth 2.0 client_secret_basic form-encodes each component before Base64.
    # Keep this identical to KeycloakIntrospectionVerifier in auth.py; client IDs
    # may be URIs containing ':' and '/' (e.g. https://mcp.home.arpa/mcp).
    credentials = (
        f"{quote_plus(config['MCP_INTROSPECTION_CLIENT_ID'], safe='')}:"
        f"{quote_plus(config['MCP_INTROSPECTION_CLIENT_SECRET'], safe='')}"
    ).encode("ascii")
    basic = base64.b64encode(credentials).decode("ascii")
    body = urlencode({"token": token, "token_type_hint": "access_token"}).encode("ascii")
    request = Request(
        config["MCP_INTROSPECTION_URL"],
        data=body,
        headers={
            "Authorization": "Basic " + basic,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=3.0) as response:
            payload = json.loads(response.read(65_536).decode("utf-8"))
    except Exception:
        raise RemediationError("Keycloak could not validate the shell-approval token") from None
    if not isinstance(payload, dict) or not all(isinstance(key, str) for key in payload):
        raise RemediationError("Keycloak returned an invalid token-introspection response")
    payload = cast(dict[str, Any], payload)
    claims = validate_introspection_payload(
        payload,
        issuer=config["KEYCLOAK_ISSUER_URL"],
        audience=config["MCP_REQUIRED_AUDIENCE"],
        required_scope=config["MCP_REQUIRED_SCOPE"],
    )
    approvers = {item.strip() for item in config[_APPROVER_SUBJECTS_KEY].split(",") if item.strip()}
    subject = claims.get("subject") if claims is not None else None
    if claims is None or not subject or subject not in approvers:
        raise RemediationError(
            "The Keycloak identity is not on MCP_REMEDIATION_APPROVER_SUBJECTS"
        )
