"""Pending, human-approved service recovery requests."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\.service$")
_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_POLICY_BYTES = 16_384
_MAX_REQUEST_BYTES = 16_384
MAX_PENDING_REQUESTS = 32
_PROTECTED_UNITS = frozenset(
    {
        "ssh.service", "sshd.service", "linux-mcp-agent.service",
        "systemd-journald.service", "systemd-logind.service", "dbus.service",
        "polkit.service", "docker.service", "containerd.service",
        "systemd-networkd.service", "NetworkManager.service", "networking.service",
    }
)


class RemediationError(ValueError):
    """Safe-to-display service recovery validation error."""


@dataclass(frozen=True, slots=True)
class RemediationPolicy:
    allowed_restart_units: tuple[str, ...]
    request_ttl_seconds: int = 300
    allowed_start_units: tuple[str, ...] = ()
    allowed_log_cleanup_dirs: tuple[str, ...] = ()
    log_cleanup_min_age_days: int = 30
    max_log_cleanup_files: int = 100


def _safe_text(value: str) -> bool:
    return all(ord(character) >= 32 and ord(character) != 127 for character in value)


def _validate_unit(unit: object) -> str:
    if not isinstance(unit, str) or not _UNIT_RE.fullmatch(unit):
        raise RemediationError("A literal systemd .service unit name is required")
    if unit in _PROTECTED_UNITS:
        raise RemediationError("This critical system service is never restartable through remediation")
    return unit


def _read_json_file(path: Path, *, max_bytes: int, require_root_owned: bool = False) -> object:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RemediationError("The remediation policy or request file cannot be opened safely") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise RemediationError("The remediation file must be a small regular file")
        if require_root_owned and (
            metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) & 0o022
        ):
            raise RemediationError("The remediation policy must be root-owned and not group/world-writable")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise RemediationError("The remediation file exceeds its size limit")
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise RemediationError("The remediation file is not valid JSON") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def load_remediation_policy(path: Path, *, require_root_owned: bool = False) -> RemediationPolicy:
    """Load the administrator-owned restart allowlist; absence means disabled."""
    try:
        payload = _read_json_file(path, max_bytes=_MAX_POLICY_BYTES, require_root_owned=require_root_owned)
    except RemediationError:
        if not require_root_owned and not path.exists() and not path.is_symlink():
            return RemediationPolicy(())
        raise
    if not isinstance(payload, dict):
        raise RemediationError("The remediation policy has an unexpected structure")
    policy_payload = cast(dict[str, object], payload)
    required_keys = {"version", "allowed_restart_units", "request_ttl_seconds"}
    optional_keys = {
        "allowed_start_units",
        "allowed_log_cleanup_dirs",
        "log_cleanup_min_age_days",
        "max_log_cleanup_files",
    }
    if not required_keys.issubset(policy_payload) or not set(policy_payload).issubset(
        required_keys | optional_keys
    ):
        raise RemediationError("The remediation policy has an unexpected structure")

    version = policy_payload.get("version")
    raw_units = policy_payload.get("allowed_restart_units")
    raw_start_units = policy_payload.get("allowed_start_units", [])
    raw_cleanup_dirs = policy_payload.get("allowed_log_cleanup_dirs", [])
    ttl = policy_payload.get("request_ttl_seconds")
    minimum_age = policy_payload.get("log_cleanup_min_age_days", 30)
    maximum_files = policy_payload.get("max_log_cleanup_files", 100)
    if isinstance(version, bool) or version != 1:
        raise RemediationError("Unsupported remediation policy version")

    def validate_units(value: object, name: str) -> tuple[str, ...]:
        if not isinstance(value, list):
            raise RemediationError(f"{name} must be a unique list of at most 20 services")
        raw_items = cast(list[object], value)
        if len(raw_items) > 20:
            raise RemediationError(f"{name} must be a unique list of at most 20 services")
        validated: list[str] = []
        for item in raw_items:
            if not isinstance(item, str):
                raise RemediationError(f"{name} must contain only service names")
            _validate_unit(item)
            validated.append(item)
        if len(set(validated)) != len(validated):
            raise RemediationError(f"{name} must not contain duplicates")
        return tuple(validated)

    restart_units = validate_units(raw_units, "allowed_restart_units")
    start_units = validate_units(raw_start_units, "allowed_start_units")

    if not isinstance(raw_cleanup_dirs, list):
        raise RemediationError("allowed_log_cleanup_dirs must be a list of at most 10 exact directories")
    raw_directory_items = cast(list[object], raw_cleanup_dirs)
    if len(raw_directory_items) > 10:
        raise RemediationError("allowed_log_cleanup_dirs must be a list of at most 10 exact directories")
    cleanup_dirs: list[str] = []
    for raw_directory in raw_directory_items:
        if not isinstance(raw_directory, str) or not Path(raw_directory).is_absolute():
            raise RemediationError("allowed_log_cleanup_dirs must contain absolute directory paths")
        directory_path = Path(raw_directory)
        if (
            raw_directory == "/var/log"
            or not raw_directory.startswith("/var/log/")
            or raw_directory == "/var/log/journal"
            or raw_directory.startswith("/var/log/journal/")
            or ".." in directory_path.parts
            or os.path.normpath(raw_directory) != raw_directory
        ):
            raise RemediationError(
                "allowed_log_cleanup_dirs must be exact normalized application directories below /var/log"
            )
        if raw_directory in cleanup_dirs:
            raise RemediationError("allowed_log_cleanup_dirs must not contain duplicates")
        cleanup_dirs.append(raw_directory)

    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 60 <= ttl <= 1800:
        raise RemediationError("request_ttl_seconds must be an integer between 60 and 1800")
    if (
        isinstance(minimum_age, bool)
        or not isinstance(minimum_age, int)
        or not 7 <= minimum_age <= 3650
    ):
        raise RemediationError("log_cleanup_min_age_days must be between 7 and 3650")
    if (
        isinstance(maximum_files, bool)
        or not isinstance(maximum_files, int)
        or not 1 <= maximum_files <= 500
    ):
        raise RemediationError("max_log_cleanup_files must be between 1 and 500")
    return RemediationPolicy(
        restart_units,
        ttl,
        start_units,
        tuple(cleanup_dirs),
        minimum_age,
        maximum_files,
    )


def _ensure_private_request_directory(path: Path) -> None:
    if not path.is_absolute():
        raise RemediationError("The remediation request directory must be an absolute path")
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        metadata = path.lstat()
    except OSError as exc:
        raise RemediationError("The remediation request directory is unavailable") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077
    ):
        raise RemediationError("The remediation request directory must be private to the MCP service account")


def ensure_private_request_directory(path: Path) -> None:
    """Public wrapper for creating or validating the private request directory."""
    _ensure_private_request_directory(path)


def prune_expired_requests(requests_dir: Path, *, now: datetime) -> None:
    """Public wrapper for pruning only expired, correctly-owned request files."""
    _prune_expired_requests(requests_dir, now=now)


def is_valid_request_id(value: str) -> bool:
    """Return whether a request identifier has the required opaque hex format."""
    return _REQUEST_ID_RE.fullmatch(value) is not None


def is_safe_remediation_text(value: str) -> bool:
    """Validate printable text used in recovery proposal metadata."""
    return _safe_text(value)


def validate_systemd_service_unit(value: object) -> str:
    """Validate a literal non-protected systemd service unit."""
    return _validate_unit(value)


def _prune_expired_requests(requests_dir: Path, *, now: datetime) -> None:
    """Remove only expired, private request files owned by this MCP service account."""
    for path in requests_dir.glob("*.json"):
        if not _REQUEST_ID_RE.fullmatch(path.stem):
            continue
        descriptor = -1
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size > _MAX_REQUEST_BYTES
            ):
                continue
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                payload = json.loads(stream.read(_MAX_REQUEST_BYTES + 1))
            if not isinstance(payload, dict):
                continue
            expiry_raw = payload.get("expiresAt")
            if not isinstance(expiry_raw, str):
                continue
            expiry = datetime.fromisoformat(expiry_raw)
            if expiry.tzinfo is not None and expiry <= now:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            continue
        finally:
            if descriptor >= 0:
                os.close(descriptor)


def create_service_restart_request(
    unit: str,
    reason: str,
    *,
    allowed_units: tuple[str, ...],
    requests_dir: Path,
    ttl_seconds: int = 300,
    requested_by: str = "unknown",
) -> dict[str, Any]:
    """Create a bounded pending request. This function never runs systemctl."""
    validated_unit = _validate_unit(unit)
    if validated_unit not in allowed_units:
        raise RemediationError("The requested service is not in the administrator restart allowlist")
    if not 8 <= len(reason.strip()) <= 500 or not _safe_text(reason):
        raise RemediationError("reason must contain 8-500 printable characters")
    if len(requested_by) > 255 or not _safe_text(requested_by):
        raise RemediationError("The requester identity is invalid")
    if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 1800:
        raise RemediationError("The request lifetime must be between 60 and 1800 seconds")
    _ensure_private_request_directory(requests_dir)
    created = datetime.now(UTC)
    _prune_expired_requests(requests_dir, now=created)
    if len(list(requests_dir.glob("*.json"))) >= MAX_PENDING_REQUESTS:
        raise RemediationError("The pending remediation queue is full; ask an administrator to review it")

    expires = created + timedelta(seconds=ttl_seconds)
    request_id = secrets.token_hex(16)
    request = {
        "version": 1,
        "requestId": request_id,
        "action": "restart_service",
        "unit": validated_unit,
        "reason": reason.strip(),
        "requestedBy": requested_by or "unknown",
        "createdAt": created.isoformat(timespec="seconds"),
        "expiresAt": expires.isoformat(timespec="seconds"),
    }
    path = requests_dir / f"{request_id}.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(request, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise RemediationError("The remediation request could not be saved safely") from exc
    return {
        "requestId": request_id,
        "action": "restart_service",
        "unit": validated_unit,
        "reason": request["reason"],
        "requestedBy": request["requestedBy"],
        "createdAt": request["createdAt"],
        "expiresAt": request["expiresAt"],
        "status": "pending_approval",
        "executionPerformed": False,
        "approvalRequired": "A host administrator must approve this request with remediation-admin.py",
    }


def load_service_restart_request(
    request_id: str,
    requests_dir: Path,
    *,
    allowed_units: tuple[str, ...],
    expected_owner_uid: int,
    ttl_seconds: int,
    now: datetime | None = None,
    allow_expired: bool = False,
) -> dict[str, Any]:
    """Read one request without following symlinks and validate its full schema."""
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise RemediationError("Invalid remediation request ID")
    path = requests_dir / f"{request_id}.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RemediationError("The remediation request is missing or cannot be opened safely") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != expected_owner_uid
            or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_size > _MAX_REQUEST_BYTES
        ):
            raise RemediationError("The request must be a private regular file owned by the MCP service account")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            raw = stream.read(_MAX_REQUEST_BYTES + 1)
        if len(raw) > _MAX_REQUEST_BYTES:
            raise RemediationError("The remediation request exceeds its size limit")
        try:
            raw_payload: object = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise RemediationError("The remediation request is not valid JSON") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if not isinstance(raw_payload, dict):
        raise RemediationError("The remediation request has an unexpected structure")
    payload = cast(dict[str, object], raw_payload)
    expected_keys = {
        "version", "requestId", "action", "unit", "reason", "requestedBy", "createdAt", "expiresAt",
    }
    if set(payload) != expected_keys:
        raise RemediationError("The remediation request has an unexpected structure")
    if (
        isinstance(payload.get("version"), bool) or payload.get("version") != 1
        or payload.get("requestId") != request_id or payload.get("action") != "restart_service"
    ):
        raise RemediationError("The remediation request identity or action is invalid")
    unit = _validate_unit(payload.get("unit"))
    if unit not in allowed_units:
        raise RemediationError("The requested service is no longer in the administrator restart allowlist")
    reason = payload.get("reason")
    requester = payload.get("requestedBy")
    if not isinstance(reason, str) or not 8 <= len(reason) <= 500 or not _safe_text(reason):
        raise RemediationError("The remediation request reason is invalid")
    if not isinstance(requester, str) or len(requester) > 255 or not _safe_text(requester):
        raise RemediationError("The remediation requester identity is invalid")
    created_raw = payload.get("createdAt")
    expires_raw = payload.get("expiresAt")
    if not isinstance(created_raw, str) or not isinstance(expires_raw, str):
        raise RemediationError("The remediation request timestamps are invalid")
    try:
        created = datetime.fromisoformat(created_raw)
        expires = datetime.fromisoformat(expires_raw)
    except ValueError:
        raise RemediationError("The remediation request timestamps are invalid") from None
    if created.tzinfo is None or expires.tzinfo is None:
        raise RemediationError("The remediation request timestamps must include a timezone")
    current = now or datetime.now(UTC)
    if created > current + timedelta(seconds=30) or expires <= created:
        raise RemediationError("The remediation request timestamps are inconsistent")
    if expires - created > timedelta(seconds=ttl_seconds + 5):
        raise RemediationError("The remediation request lifetime exceeds the administrator policy")
    if not allow_expired and expires <= current:
        raise RemediationError("The remediation request has expired")
    return payload


def restart_service_and_verify(
    unit: str,
    *,
    allowed_units: tuple[str, ...],
    systemctl_path: str = "/usr/bin/systemctl",
) -> dict[str, Any]:
    """Restart one exact approved unit and verify that systemd reports it active."""
    validated_unit = _validate_unit(unit)
    if validated_unit not in allowed_units:
        raise RemediationError("The requested service is not in the administrator restart allowlist")
    try:
        restarted = subprocess.run(
            [systemctl_path, "restart", validated_unit],
            capture_output=True, check=False, shell=False, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"unit": validated_unit, "status": "restart_failed", "verifiedActive": False}
    if restarted.returncode != 0:
        return {"unit": validated_unit, "status": "restart_failed", "verifiedActive": False}
    try:
        verified = subprocess.run(
            [systemctl_path, "is-active", validated_unit],
            capture_output=True, check=False, shell=False, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"unit": validated_unit, "status": "verification_failed", "verifiedActive": False}
    is_active = verified.returncode == 0 and verified.stdout.strip() == "active"
    return {
        "unit": validated_unit,
        "status": "verified_active" if is_active else "verification_failed",
        "verifiedActive": is_active,
    }
