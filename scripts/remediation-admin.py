#!/usr/bin/env python3
"""Root-only approval CLI for pending Linux MCP service restart requests."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linux_mcp_agent.remediation import (  # noqa: E402
    RemediationError,
    load_remediation_policy,
    load_service_restart_request,
    restart_service_and_verify,
)

POLICY_FILE = Path("/etc/linux-mcp-agent/remediation-policy.json")
REQUESTS_DIR = Path("/var/lib/linux-mcp-agent/remediation/requests")
PROCESSED_DIR = Path("/var/lib/linux-mcp-agent-admin/processed")
AUDIT_DIR = Path("/var/log/linux-mcp-agent")
AUDIT_FILE = AUDIT_DIR / "remediation.jsonl"
SERVICE_USER = "linux-mcp-agent"


def require_root() -> None:
    if os.geteuid() != 0:
        raise RemediationError("This command must be run as root, normally through sudo")


def require_root_directory(path: Path) -> None:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise RemediationError(f"Required administrator directory is missing: {path}") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise RemediationError(f"Administrator directory is not root-owned or is writable by others: {path}")


def load_context() -> tuple[Any, int]:
    policy = load_remediation_policy(POLICY_FILE, require_root_owned=True)
    service_uid = pwd.getpwnam(SERVICE_USER).pw_uid
    require_root_directory(PROCESSED_DIR)
    require_root_directory(AUDIT_DIR)
    request_dir_stat = REQUESTS_DIR.lstat()
    if (
        not stat.S_ISDIR(request_dir_stat.st_mode) or stat.S_ISLNK(request_dir_stat.st_mode)
        or request_dir_stat.st_uid != service_uid or stat.S_IMODE(request_dir_stat.st_mode) & 0o077
    ):
        raise RemediationError("The request directory is not private to the MCP service account")
    return policy, service_uid


def is_processed(request_id: str) -> bool:
    return (PROCESSED_DIR / f"{request_id}.json").exists()


def claim_request(request_id: str, outcome: str) -> None:
    marker = PROCESSED_DIR / f"{request_id}.json"
    descriptor = os.open(
        marker,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(
            {"requestId": request_id, "outcome": outcome, "claimedAt": datetime.now(UTC).isoformat()},
            stream,
        )
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def append_audit(record: dict[str, Any]) -> None:
    descriptor = os.open(
        AUDIT_FILE,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) & 0o022
        ):
            raise RemediationError("The remediation audit log is not protected")
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            descriptor = -1
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def audit_record(request_id: str, unit: str, outcome: str) -> dict[str, Any]:
    return {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "requestId": request_id,
        "action": "restart_service",
        "unit": unit,
        "outcome": outcome,
        "actorUid": os.geteuid(),
    }


def load_request(
    request_id: str,
    policy: Any,
    service_uid: int,
    *,
    allow_expired: bool = False,
) -> dict[str, Any]:
    return load_service_restart_request(
        request_id,
        REQUESTS_DIR,
        allowed_units=policy.allowed_restart_units,
        expected_owner_uid=service_uid,
        ttl_seconds=policy.request_ttl_seconds,
        allow_expired=allow_expired,
    )


def list_requests(policy: Any, service_uid: int) -> int:
    shown = 0
    for path in sorted(REQUESTS_DIR.glob("*.json")):
        request_id = path.stem
        if is_processed(request_id):
            continue
        try:
            request = load_request(request_id, policy, service_uid, allow_expired=True)
        except (RemediationError, OSError):
            continue
        print(
            f"{request_id}  {request['unit']}  expires={request['expiresAt']}  "
            f"requester={request['requestedBy']}"
        )
        shown += 1
    if shown == 0:
        print("No unprocessed requests.")
    return 0


def approve_request(request_id: str, policy: Any, service_uid: int) -> int:
    request = load_request(request_id, policy, service_uid)
    print(f"Request:  {request_id}")
    print(f"Action:   restart {request['unit']}")
    print(f"Reason:   {request['reason']}")
    print(f"Asked by: {request['requestedBy']}")
    print(f"Expires:  {request['expiresAt']}")
    confirmation = input(f"To approve this exact action, type RESTART {request['unit']}: ")
    if confirmation != f"RESTART {request['unit']}":
        print("Approval cancelled; no service action was executed.")
        return 2

    claim_request(request_id, "approval_started")
    append_audit(audit_record(request_id, request["unit"], "approval_started"))
    result = restart_service_and_verify(request["unit"], allowed_units=policy.allowed_restart_units)
    append_audit(audit_record(request_id, request["unit"], result["status"]))
    if result["verifiedActive"]:
        print(f"Verified: {request['unit']} is active.")
        return 0
    print(f"Restart was not verified ({result['status']}). Inspect systemd and the service journal.")
    return 1


def reject_request(request_id: str, policy: Any, service_uid: int) -> int:
    request = load_request(request_id, policy, service_uid, allow_expired=True)
    print(f"Request: {request_id} — restart {request['unit']}")
    confirmation = input(f"To reject this request, type REJECT {request_id}: ")
    if confirmation != f"REJECT {request_id}":
        print("Rejection cancelled.")
        return 2
    claim_request(request_id, "rejected")
    append_audit(audit_record(request_id, request["unit"], "rejected"))
    print("Request rejected; no service action was executed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Approve or reject Linux MCP service-recovery proposals (root only)."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List pending service-restart proposals")
    approve = commands.add_parser("approve", help="Approve one exact service restart")
    approve.add_argument("request_id")
    reject = commands.add_parser("reject", help="Reject one pending proposal")
    reject.add_argument("request_id")
    args = parser.parse_args()

    try:
        require_root()
        policy, service_uid = load_context()
        if args.command == "list":
            return list_requests(policy, service_uid)
        if args.command == "approve":
            return approve_request(args.request_id, policy, service_uid)
        if args.command == "reject":
            return reject_request(args.request_id, policy, service_uid)
        parser.error("Unknown command")
    except (RemediationError, KeyError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
