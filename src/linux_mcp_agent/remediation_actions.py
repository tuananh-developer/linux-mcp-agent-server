"""Additional, tightly scoped remediation actions.

All requests are proposals. Only the root-only admin CLI executes them after
an exact interactive confirmation. No model-generated shell commands exist.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from linux_mcp_agent.remediation import (
    MAX_PENDING_REQUESTS,
    RemediationError,
    ensure_private_request_directory,
    is_safe_remediation_text,
    is_valid_request_id,
    prune_expired_requests,
    validate_systemd_service_unit,
)

_MAX_REQUEST_BYTES = 16_384
_ROTATED_LOG_RE = re.compile(r"^.+\.log(?:\.\d+|-\d{8})(?:\.gz)?$")
_MAX_REASON_LENGTH = 500


def _validate_reason(reason: object) -> str:
    if not isinstance(reason, str) or not 8 <= len(reason.strip()) <= _MAX_REASON_LENGTH:
        raise RemediationError("reason must contain 8-500 printable characters")
    if not is_safe_remediation_text(reason):
        raise RemediationError("reason must contain printable characters only")
    return reason.strip()


def _validate_requester(requested_by: object) -> str:
    if not isinstance(requested_by, str) or len(requested_by) > 255 or not is_safe_remediation_text(requested_by):
        raise RemediationError("The requester identity is invalid")
    return requested_by or "unknown"


def _write_pending_request(
    payload: dict[str, Any],
    *,
    requests_dir: Path,
    ttl_seconds: int,
) -> dict[str, Any]:
    if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 1800:
        raise RemediationError("The request lifetime must be between 60 and 1800 seconds")
    ensure_private_request_directory(requests_dir)
    created = datetime.now(UTC)
    prune_expired_requests(requests_dir, now=created)
    if len(list(requests_dir.glob("*.json"))) >= MAX_PENDING_REQUESTS:
        raise RemediationError("The pending remediation queue is full; ask an administrator to review it")

    request_id = secrets.token_hex(16)
    expires = created + timedelta(seconds=ttl_seconds)
    request = {
        "version": 1,
        "requestId": request_id,
        **payload,
        "createdAt": created.isoformat(timespec="seconds"),
        "expiresAt": expires.isoformat(timespec="seconds"),
    }
    path = requests_dir / f"{request_id}.json"
    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            json.dump(request, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise RemediationError("The remediation request could not be saved safely") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    return {
        "requestId": request_id,
        "action": request["action"],
        **{key: value for key, value in payload.items() if key != "action"},
        "createdAt": request["createdAt"],
        "expiresAt": request["expiresAt"],
        "status": "pending_approval",
        "executionPerformed": False,
        "approvalRequired": "A host administrator must approve this request with remediation-admin.py",
    }


def create_service_start_request(
    unit: str,
    reason: str,
    *,
    allowed_units: tuple[str, ...],
    requests_dir: Path,
    ttl_seconds: int = 300,
    requested_by: str = "unknown",
) -> dict[str, Any]:
    """Create a pending start request; this function never invokes systemctl."""
    validated_unit = validate_systemd_service_unit(unit)
    if validated_unit not in allowed_units:
        raise RemediationError("The requested service is not in the administrator start allowlist")
    return _write_pending_request(
        {
            "action": "start_service",
            "unit": validated_unit,
            "reason": _validate_reason(reason),
            "requestedBy": _validate_requester(requested_by),
        },
        requests_dir=requests_dir,
        ttl_seconds=ttl_seconds,
    )


def _validate_cleanup_directory(directory: object, allowed_directories: tuple[str, ...]) -> str:
    if not isinstance(directory, str) or not directory or not Path(directory).is_absolute():
        raise RemediationError("A literal absolute log directory from the administrator allowlist is required")
    path = Path(directory)
    if ".." in path.parts or os.path.normpath(directory) != directory or directory == "/":
        raise RemediationError("The log cleanup directory must be normalized and non-root")
    if directory not in allowed_directories:
        raise RemediationError("The log cleanup directory is not in the administrator allowlist")
    return directory


def _validate_cleanup_age(older_than_days: object, minimum_age_days: int) -> int:
    if (
        isinstance(older_than_days, bool)
        or not isinstance(older_than_days, int)
        or not minimum_age_days <= older_than_days <= 3650
    ):
        raise RemediationError(
            f"older_than_days must be between the administrator minimum ({minimum_age_days}) and 3650"
        )
    return older_than_days


def create_log_cleanup_request(
    directory: str,
    older_than_days: int,
    reason: str,
    *,
    allowed_directories: tuple[str, ...],
    minimum_age_days: int,
    requests_dir: Path,
    ttl_seconds: int = 300,
    requested_by: str = "unknown",
) -> dict[str, Any]:
    """Create a pending request to delete only old, rotated .log files."""
    validated_directory = _validate_cleanup_directory(directory, allowed_directories)
    age_days = _validate_cleanup_age(older_than_days, minimum_age_days)
    return _write_pending_request(
        {
            "action": "cleanup_rotated_logs",
            "directory": validated_directory,
            "olderThanDays": age_days,
            "reason": _validate_reason(reason),
            "requestedBy": _validate_requester(requested_by),
        },
        requests_dir=requests_dir,
        ttl_seconds=ttl_seconds,
    )


def _read_request(
    request_id: str,
    requests_dir: Path,
    *,
    expected_owner_uid: int,
    now: datetime | None,
    ttl_seconds: int,
    expected_keys: set[str],
) -> dict[str, Any]:
    if not is_valid_request_id(request_id):
        raise RemediationError("Invalid remediation request ID")
    path = requests_dir / f"{request_id}.json"
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != expected_owner_uid
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > _MAX_REQUEST_BYTES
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
    except OSError as exc:
        raise RemediationError("The remediation request is missing or cannot be opened safely") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if not isinstance(raw_payload, dict):
        raise RemediationError("The remediation request has an unexpected structure")
    payload = cast(dict[str, object], raw_payload)
    if set(payload) != expected_keys:
        raise RemediationError("The remediation request has an unexpected structure")
    if (
        isinstance(payload.get("version"), bool)
        or payload.get("version") != 1
        or payload.get("requestId") != request_id
    ):
        raise RemediationError("The remediation request identity or version is invalid")
    reason = payload.get("reason")
    requester = payload.get("requestedBy")
    if not isinstance(reason, str) or not 8 <= len(reason) <= _MAX_REASON_LENGTH or not is_safe_remediation_text(reason):
        raise RemediationError("The remediation request reason is invalid")
    if not isinstance(requester, str) or len(requester) > 255 or not is_safe_remediation_text(requester):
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
    if expires <= current:
        raise RemediationError("The remediation request has expired")
    return cast(dict[str, Any], payload)


def load_service_start_request(
    request_id: str,
    requests_dir: Path,
    *,
    allowed_units: tuple[str, ...],
    expected_owner_uid: int,
    ttl_seconds: int,
) -> dict[str, Any]:
    payload = _read_request(
        request_id,
        requests_dir,
        expected_owner_uid=expected_owner_uid,
        now=None,
        ttl_seconds=ttl_seconds,
        expected_keys={
            "version", "requestId", "action", "unit", "reason", "requestedBy", "createdAt", "expiresAt",
        },
    )
    if payload.get("action") != "start_service":
        raise RemediationError("The remediation request action is not a service-start request")
    unit = validate_systemd_service_unit(payload.get("unit"))
    if unit not in allowed_units:
        raise RemediationError("The requested service is no longer in the administrator start allowlist")
    return payload


def load_log_cleanup_request(
    request_id: str,
    requests_dir: Path,
    *,
    allowed_directories: tuple[str, ...],
    minimum_age_days: int,
    expected_owner_uid: int,
    ttl_seconds: int,
) -> dict[str, Any]:
    payload = _read_request(
        request_id,
        requests_dir,
        expected_owner_uid=expected_owner_uid,
        now=None,
        ttl_seconds=ttl_seconds,
        expected_keys={
            "version", "requestId", "action", "directory", "olderThanDays", "reason",
            "requestedBy", "createdAt", "expiresAt",
        },
    )
    if payload.get("action") != "cleanup_rotated_logs":
        raise RemediationError("The remediation request action is not a log-cleanup request")
    payload["directory"] = _validate_cleanup_directory(payload.get("directory"), allowed_directories)
    payload["olderThanDays"] = _validate_cleanup_age(payload.get("olderThanDays"), minimum_age_days)
    return payload


def start_service_and_verify(
    unit: str,
    *,
    allowed_units: tuple[str, ...],
    systemctl_path: str = "/usr/bin/systemctl",
) -> dict[str, Any]:
    """Start one exact approved unit and verify that systemd reports it active."""
    validated_unit = validate_systemd_service_unit(unit)
    if validated_unit not in allowed_units:
        raise RemediationError("The requested service is not in the administrator start allowlist")
    try:
        started = subprocess.run(
            [systemctl_path, "start", validated_unit],
            capture_output=True,
            check=False,
            shell=False,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"unit": validated_unit, "status": "start_failed", "verifiedActive": False}
    if started.returncode != 0:
        return {"unit": validated_unit, "status": "start_failed", "verifiedActive": False}
    try:
        verified = subprocess.run(
            [systemctl_path, "is-active", validated_unit],
            capture_output=True,
            check=False,
            shell=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"unit": validated_unit, "status": "verification_failed", "verifiedActive": False}
    is_active = verified.returncode == 0 and verified.stdout.strip() == "active"
    return {
        "unit": validated_unit,
        "status": "verified_active" if is_active else "verification_failed",
        "verifiedActive": is_active,
    }


def _open_cleanup_directory(directory: str, *, expected_owner_uid: int) -> int:
    path = Path(directory)
    if not path.is_absolute() or ".." in path.parts or os.path.normpath(directory) != directory:
        raise RemediationError("The log cleanup directory path is unsafe")
    try:
        if path.resolve(strict=True) != path:
            raise RemediationError("The log cleanup directory must not contain symlinked path components")
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError as exc:
        raise RemediationError("The approved log cleanup directory cannot be opened safely") from exc
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != expected_owner_uid
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        os.close(descriptor)
        raise RemediationError("The log cleanup directory must be administrator-owned and not writable by others")
    return descriptor


def _find_rotated_logs(
    directory_fd: int,
    *,
    older_than_days: int,
    expected_owner_uid: int,
) -> list[tuple[str, int]]:
    cutoff = datetime.now(UTC).timestamp() - older_than_days * 86_400
    candidates: list[tuple[str, int]] = []
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            if not _ROTATED_LOG_RE.fullmatch(entry.name):
                continue
            try:
                metadata = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError:
                continue
            if (
                stat.S_ISREG(metadata.st_mode)
                and metadata.st_uid == expected_owner_uid
                and not stat.S_IMODE(metadata.st_mode) & 0o022
                and metadata.st_mtime <= cutoff
            ):
                candidates.append((entry.name, metadata.st_size))
    return sorted(candidates)


def preview_rotated_log_cleanup(
    directory: str,
    older_than_days: int,
    *,
    allowed_directories: tuple[str, ...],
    minimum_age_days: int,
    expected_owner_uid: int = 0,
) -> dict[str, Any]:
    """Read-only preview of eligible rotated log files in one exact allowlisted directory."""
    validated_directory = _validate_cleanup_directory(directory, allowed_directories)
    age_days = _validate_cleanup_age(older_than_days, minimum_age_days)
    descriptor = _open_cleanup_directory(
        validated_directory,
        expected_owner_uid=expected_owner_uid,
    )
    try:
        candidates = _find_rotated_logs(
            descriptor,
            older_than_days=age_days,
            expected_owner_uid=expected_owner_uid,
        )
    finally:
        os.close(descriptor)
    return {
        "directory": validated_directory,
        "olderThanDays": age_days,
        "candidateCount": len(candidates),
        "totalBytes": sum(size for _, size in candidates),
        "sampleNames": [name for name, _ in candidates[:10]],
        "executionPerformed": False,
    }


def cleanup_rotated_logs(
    directory: str,
    older_than_days: int,
    *,
    allowed_directories: tuple[str, ...],
    minimum_age_days: int,
    maximum_files: int,
    expected_owner_uid: int = 0,
) -> dict[str, Any]:
    """Delete only bounded, old, root-owned rotated log files from one approved directory."""
    validated_directory = _validate_cleanup_directory(directory, allowed_directories)
    age_days = _validate_cleanup_age(older_than_days, minimum_age_days)
    if type(maximum_files) is not int or not 1 <= maximum_files <= 500:
        raise RemediationError("The administrator log cleanup file limit is invalid")
    descriptor = _open_cleanup_directory(
        validated_directory,
        expected_owner_uid=expected_owner_uid,
    )
    deleted_names: list[str] = []
    failed_names: list[str] = []
    deleted_bytes = 0
    try:
        candidates = _find_rotated_logs(
            descriptor,
            older_than_days=age_days,
            expected_owner_uid=expected_owner_uid,
        )
        if len(candidates) > maximum_files:
            raise RemediationError(
                f"Cleanup contains {len(candidates)} files, exceeding the administrator limit of {maximum_files}"
            )
        for name, size in candidates:
            try:
                os.unlink(name, dir_fd=descriptor)
            except FileNotFoundError:
                # A log rotator may have moved or removed a candidate after preview.
                continue
            except OSError:
                failed_names.append(name)
                continue
            deleted_names.append(name)
            deleted_bytes += size
        try:
            os.fsync(descriptor)
        except OSError:
            failed_names.append("<directory-fsync>")
    finally:
        os.close(descriptor)
    return {
        "directory": validated_directory,
        "olderThanDays": age_days,
        "deletedFiles": len(deleted_names),
        "deletedBytes": deleted_bytes,
        "failedFiles": len(failed_names),
        "sampleDeletedNames": deleted_names[:10],
        "sampleFailures": failed_names[:10],
        "status": "cleanup_partial" if failed_names else "cleanup_completed",
    }
