"""Human-approved, content-addressed arbitrary shell remediation proposals.

The unprivileged MCP process may only create a private proposal. The root-only
administrator CLI validates its owner, expiry and SHA-256 before showing the
exact script and requiring an interactive confirmation. Nothing runs at
proposal-creation time.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import selectors
import signal
import stat
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast

from linux_mcp_agent.remediation import (
    MAX_PENDING_REQUESTS,
    RemediationError,
    ensure_private_request_directory,
    is_safe_remediation_text,
    is_valid_request_id,
    prune_expired_requests,
)

_MAX_SCRIPT_BYTES = 12_000
_MAX_REASON = 800
_MAX_OUTPUT = 12_000
_MAX_TIMEOUT = 180


def shell_script_digest(script: str) -> str:
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


def _valid_script(script: str) -> bool:
    return all(character in "\n\t" or (ord(character) >= 32 and ord(character) != 127) for character in script)


def create_shell_request(
    script: str,
    reason: str,
    *,
    requests_dir: Path,
    ttl_seconds: int = 300,
    requested_by: str = "unknown",
) -> dict[str, Any]:
    """Persist an exact proposed script. This function never executes it."""
    if not script.strip():
        raise RemediationError("A non-empty shell script is required")
    encoded = script.encode("utf-8")
    if len(encoded) > _MAX_SCRIPT_BYTES or "\x00" in script or not _valid_script(script):
        raise RemediationError("The shell script is invalid or exceeds the 12 KB limit")
    if not 8 <= len(reason.strip()) <= _MAX_REASON or not is_safe_remediation_text(reason):
        raise RemediationError("The remediation reason must contain 8-800 printable characters")
    if len(requested_by) > 255 or not is_safe_remediation_text(requested_by):
        raise RemediationError("The requester identity is invalid")
    if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 1800:
        raise RemediationError("The request lifetime must be between 60 and 1800 seconds")
    ensure_private_request_directory(requests_dir)
    now = datetime.now(UTC)
    prune_expired_requests(requests_dir, now=now)
    if len(list(requests_dir.glob("*.json"))) >= MAX_PENDING_REQUESTS:
        raise RemediationError("The pending remediation queue is full")
    request_id = secrets.token_hex(16)
    digest = shell_script_digest(script)
    created = now.isoformat(timespec="seconds")
    expires = (now + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
    payload = {
        "version": 1, "requestId": request_id, "action": "run_shell_script",
        "script": script, "scriptSha256": digest, "reason": reason.strip(),
        "requestedBy": requested_by or "unknown", "createdAt": created, "expiresAt": expires,
    }
    path = requests_dir / f"{request_id}.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise RemediationError("The shell proposal could not be saved safely") from exc
    return {
        "requestId": request_id, "action": "run_shell_script", "reason": payload["reason"],
        "requestedBy": payload["requestedBy"], "createdAt": created, "expiresAt": expires,
        "script": script, "scriptSha256": digest, "status": "pending_approval",
        "executionPerformed": False,
        "approvalRequired": "Root administrator must inspect this exact script and approve it interactively.",
    }


def load_shell_request(
    request_id: str, requests_dir: Path, *, expected_owner_uid: int,
    ttl_seconds: int, now: datetime | None = None,
) -> dict[str, Any]:
    if not is_valid_request_id(request_id):
        raise RemediationError("Invalid remediation request ID")
    path = requests_dir / f"{request_id}.json"
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise RemediationError("The shell proposal is missing or unsafe") from exc
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != expected_owner_uid or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_size > 20_000:
            raise RemediationError("The shell proposal must be a private regular file owned by the MCP service account")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            value = json.load(stream)
    finally:
        if fd >= 0:
            os.close(fd)
    expected = {"version","requestId","action","script","scriptSha256","reason","requestedBy","createdAt","expiresAt"}
    if not isinstance(value, dict):
        raise RemediationError("The shell proposal structure is invalid")
    payload = cast(dict[str, Any], value)
    if set(payload) != expected or payload.get("version") != 1 or payload.get("requestId") != request_id or payload.get("action") != "run_shell_script":
        raise RemediationError("The shell proposal structure is invalid")
    script, digest = payload.get("script"), payload.get("scriptSha256")
    reason, requester = payload.get("reason"), payload.get("requestedBy")
    if not isinstance(script, str) or not script.strip() or len(script.encode("utf-8")) > _MAX_SCRIPT_BYTES or "\x00" in script or not _valid_script(script):
        raise RemediationError("The proposed shell script is invalid")
    if not isinstance(digest, str) or digest != shell_script_digest(script):
        raise RemediationError("The shell script hash does not match; approval is invalid")
    if not isinstance(reason, str) or not 8 <= len(reason) <= _MAX_REASON or not is_safe_remediation_text(reason):
        raise RemediationError("The shell proposal reason is invalid")
    if not isinstance(requester, str) or len(requester) > 255 or not is_safe_remediation_text(requester):
        raise RemediationError("The shell proposal requester is invalid")
    try:
        created_raw, expires_raw = payload.get("createdAt"), payload.get("expiresAt")
        if not isinstance(created_raw, str) or not isinstance(expires_raw, str):
            raise ValueError("Invalid timestamp type")
        created, expires = datetime.fromisoformat(created_raw), datetime.fromisoformat(expires_raw)
    except (TypeError, ValueError):
        raise RemediationError("The shell proposal timestamps are invalid") from None
    current = now or datetime.now(UTC)
    if created.tzinfo is None or expires.tzinfo is None or created > current + timedelta(seconds=30) or expires <= created or expires - created > timedelta(seconds=ttl_seconds + 5) or expires <= current:
        raise RemediationError("The shell proposal is expired or has invalid timestamps")
    return payload


def execute_approved_shell(script: str, *, timeout_seconds: int = 120) -> dict[str, Any]:
    """Run the exact reviewed script with bounded output and process-group timeout."""
    if not script.strip() or len(script.encode("utf-8")) > _MAX_SCRIPT_BYTES or "\x00" in script or not _valid_script(script):
        raise RemediationError("The approved shell script is invalid")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= _MAX_TIMEOUT:
        raise RemediationError("The shell execution timeout is invalid")
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"}
    try:
        process = subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", script],
            cwd="/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=False, start_new_session=True,
        )
    except OSError:
        return {"status": "execution_failed", "exitCode": None, "stdout": "", "stderr": "Could not start /bin/bash"}

    selector = selectors.DefaultSelector()
    captured = {"stdout": bytearray(), "stderr": bytearray()}
    streams = (("stdout", process.stdout), ("stderr", process.stderr))
    for name, stream in streams:
        if stream is not None:
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, data=name)

    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    drain_deadline: float | None = None
    try:
        while selector.get_map():
            now = time.monotonic()
            if not timed_out and now >= deadline:
                timed_out = True
                drain_deadline = now + 1.5
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            if timed_out and drain_deadline is not None and now >= drain_deadline:
                for key in list(selector.get_map().values()):
                    stream = cast(BinaryIO, key.fileobj)
                    selector.unregister(stream)
                    stream.close()
                break

            for key, _ in selector.select(timeout=0.05):
                stream = cast(BinaryIO, key.fileobj)
                try:
                    chunk = os.read(stream.fileno(), 4096)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                    continue
                output = captured[key.data]
                remaining = _MAX_OUTPUT - len(output)
                if remaining > 0:
                    output.extend(chunk[:remaining])
    finally:
        selector.close()
        for _name, stream in streams:
            if stream is not None and not stream.closed:
                stream.close()

    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.kill()
        process.wait()

    stdout = bytes(captured["stdout"]).decode("utf-8", "replace")
    stderr = bytes(captured["stderr"]).decode("utf-8", "replace")
    if timed_out:
        return {"status": "timed_out", "exitCode": None, "stdout": stdout, "stderr": stderr}
    return {
        "status": "completed" if process.returncode == 0 else "failed",
        "exitCode": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }
