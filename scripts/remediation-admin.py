#!/usr/bin/env python3
"""Root-only approval CLI for human-approved Linux MCP recovery proposals."""

from __future__ import annotations

import argparse
import fcntl
import hmac
import json
import os
import pwd
import stat
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linux_mcp_agent.privileged_approval import require_approved_keycloak_token

from linux_mcp_agent.remediation import (
    RemediationError,
    is_valid_request_id,
    load_remediation_policy,
    load_service_restart_request,
    restart_service_and_verify,
)
from linux_mcp_agent.remediation_actions import (
    cleanup_rotated_logs,
    load_log_cleanup_request,
    load_service_start_request,
    preview_rotated_log_cleanup,
    start_service_and_verify,
)
from linux_mcp_agent.shell_remediation import execute_approved_shell, load_shell_request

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
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise RemediationError(f"Administrator directory is not root-owned or is writable by others: {path}")


def load_context() -> tuple[Any, int]:
    policy = load_remediation_policy(POLICY_FILE, require_root_owned=True)
    service_uid = pwd.getpwnam(SERVICE_USER).pw_uid
    require_root_directory(PROCESSED_DIR)
    require_root_directory(AUDIT_DIR)
    request_dir_stat = REQUESTS_DIR.lstat()
    if (
        not stat.S_ISDIR(request_dir_stat.st_mode)
        or stat.S_ISLNK(request_dir_stat.st_mode)
        or request_dir_stat.st_uid != service_uid
        or stat.S_IMODE(request_dir_stat.st_mode) & 0o077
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
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != 0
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


def audit_record(
    request_id: str,
    action: str,
    target: str,
    outcome: str,
    **details: Any,
) -> dict[str, Any]:
    return {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "requestId": request_id,
        "action": action,
        "target": target,
        "outcome": outcome,
        "actorUid": os.geteuid(),
        **details,
    }


def load_any_request(request_id: str, policy: Any, service_uid: int) -> dict[str, Any]:
    if not is_valid_request_id(request_id):
        raise RemediationError("Invalid remediation request ID")
    if is_processed(request_id):
        raise RemediationError("The remediation request has already been processed")
    loaders: tuple[Callable[[], dict[str, Any]], ...] = (
        lambda: load_service_restart_request(
            request_id,
            REQUESTS_DIR,
            allowed_units=policy.allowed_restart_units,
            expected_owner_uid=service_uid,
            ttl_seconds=policy.request_ttl_seconds,
        ),
        lambda: load_service_start_request(
            request_id,
            REQUESTS_DIR,
            allowed_units=policy.allowed_start_units,
            expected_owner_uid=service_uid,
            ttl_seconds=policy.request_ttl_seconds,
        ),
        lambda: load_log_cleanup_request(
            request_id,
            REQUESTS_DIR,
            allowed_directories=policy.allowed_log_cleanup_dirs,
            minimum_age_days=policy.log_cleanup_min_age_days,
            expected_owner_uid=service_uid,
            ttl_seconds=policy.request_ttl_seconds,
        ),
        lambda: load_shell_request(request_id, REQUESTS_DIR, expected_owner_uid=service_uid, ttl_seconds=policy.request_ttl_seconds),
    )
    for loader in loaders:
        try:
            return loader()
        except (RemediationError, OSError, ValueError):
            continue
    raise RemediationError("The request is invalid, expired, already processed, or no longer allowlisted")


def format_request(request: dict[str, Any]) -> tuple[str, str]:
    action = request["action"]
    if action in {"restart_service", "start_service"}:
        verb = "restart" if action == "restart_service" else "start"
        return verb, request["unit"]
    if action == "run_shell_script":
        return "run approved shell script", "sha256:" + request["scriptSha256"]
    return "cleanup rotated logs", request["directory"]


def list_requests(policy: Any, service_uid: int) -> int:
    shown = 0
    for path in sorted(REQUESTS_DIR.glob("*.json")):
        request_id = path.stem
        if not request_id or is_processed(request_id):
            continue
        try:
            request = load_any_request(request_id, policy, service_uid)
        except (RemediationError, OSError):
            continue
        action, target = format_request(request)
        if request["action"] == "cleanup_rotated_logs":
            details = f"older_than={request['olderThanDays']}d"
        else:
            details = f"expires={request['expiresAt']}"
        print(
            f"{request_id}  {action}  target={target}  {details}  "
            f"requester={request['requestedBy']}"
        )
        shown += 1
    if shown == 0:
        print("No valid unprocessed requests.")
    return 0


def approve_request(request_id: str, policy: Any, service_uid: int) -> int:
    request = load_any_request(request_id, policy, service_uid)
    action = request["action"]
    verb, target = format_request(request)
    print(f"Request:  {request_id}")
    print(f"Action:   {verb}")
    print(f"Target:   {target}")
    print(f"Reason:   {request['reason']}")
    print(f"Asked by: {request['requestedBy']}")
    print(f"Expires:  {request['expiresAt']}")

    if action == "run_shell_script":
        print("SHA-256:  " + request["scriptSha256"])
        print("WARNING: Arbitrary root shell. Review every line before approval.")
        print("--- BEGIN EXACT SCRIPT ---")
        print(request["script"])
        print("--- END EXACT SCRIPT ---")
        confirmation = input("To execute this exact script as root, type RUN " + request["scriptSha256"] + ": ")
    elif action == "cleanup_rotated_logs":
        preview = preview_rotated_log_cleanup(
            request["directory"],
            request["olderThanDays"],
            allowed_directories=policy.allowed_log_cleanup_dirs,
            minimum_age_days=policy.log_cleanup_min_age_days,
            expected_owner_uid=0,
        )
        print(f"Eligible files: {preview['candidateCount']} (limit {policy.max_log_cleanup_files})")
        print(f"Total size:     {preview['totalBytes']} bytes")
        for name in preview["sampleNames"]:
            print(f"  - {name}")
        if preview["candidateCount"] == 0:
            print("No eligible rotated log files; nothing was changed.")
            return 0
        if preview["candidateCount"] > policy.max_log_cleanup_files:
            raise RemediationError("The preview exceeds the administrator file limit; narrow the cleanup scope")
        confirmation = input(
            f"To approve this exact cleanup, type CLEANUP {target} OLDER_THAN {request['olderThanDays']} DAYS: "
        )
    elif action == "start_service":
        confirmation = input(f"To approve this exact action, type START {target}: ")
    else:
        confirmation = input(f"To approve this exact action, type RESTART {target}: ")

    expected = (
        "RUN " + request["scriptSha256"] if action == "run_shell_script"
        else f"CLEANUP {target} OLDER_THAN {request['olderThanDays']} DAYS"
        if action == "cleanup_rotated_logs"
        else f"START {target}" if action == "start_service" else f"RESTART {target}"
    )
    if confirmation != expected:
        print("Approval cancelled; no action was executed.")
        return 2

    claim_request(request_id, "approval_started")
    append_audit(audit_record(request_id, action, target, "approval_started"))

    if action == "run_shell_script":
        result = execute_approved_shell(request["script"])
        append_audit(audit_record(
            request_id, action, target, result["status"],
            scriptSha256=request["scriptSha256"], exitCode=result["exitCode"],
            stdout=result["stdout"], stderr=result["stderr"],
        ))
        print("Shell execution: " + result["status"] + " (exit=" + str(result["exitCode"]) + ")")
        if result["stdout"]:
            print("--- stdout ---\n" + result["stdout"])
        if result["stderr"]:
            print("--- stderr ---\n" + result["stderr"], file=sys.stderr)
        return 0 if result["status"] == "completed" else 1

    if action == "cleanup_rotated_logs":
        result = cleanup_rotated_logs(
            request["directory"],
            request["olderThanDays"],
            allowed_directories=policy.allowed_log_cleanup_dirs,
            minimum_age_days=policy.log_cleanup_min_age_days,
            maximum_files=policy.max_log_cleanup_files,
            expected_owner_uid=0,
        )
        append_audit(
            audit_record(
                request_id,
                action,
                target,
                result["status"],
                deletedFiles=result["deletedFiles"],
                deletedBytes=result["deletedBytes"],
                failedFiles=result["failedFiles"],
            )
        )
        if result["status"] == "cleanup_partial":
            print(
                f"Cleanup was partial: deleted {result['deletedFiles']} files "
                f"({result['deletedBytes']} bytes); {result['failedFiles']} item(s) need inspection."
            )
            return 1
        print(
            f"Cleanup completed: deleted {result['deletedFiles']} rotated log files "
            f"({result['deletedBytes']} bytes)."
        )
        return 0

    if action == "start_service":
        result = start_service_and_verify(
            target,
            allowed_units=policy.allowed_start_units,
        )
    else:
        result = restart_service_and_verify(
            target,
            allowed_units=policy.allowed_restart_units,
        )
    append_audit(audit_record(request_id, action, target, result["status"]))
    if result["verifiedActive"]:
        print(f"Verified: {target} is active.")
        return 0
    print(f"Service action was not verified ({result['status']}). Inspect systemd and the service journal.")
    return 1


def approve_shell_request_noninteractive(
    request_id: str, expected_sha256: str, policy: Any, service_uid: int,
    approval_token: str,
) -> int:
    """Validate the operator token, then delegate execution to the host systemd manager."""
    require_approved_keycloak_token(approval_token)
    if len(expected_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in expected_sha256):
        raise RemediationError("Invalid shell proposal SHA-256")
    request = load_any_request(request_id, policy, service_uid)
    if request.get("action") != "run_shell_script":
        raise RemediationError("This approval endpoint only accepts shell-script proposals")
    if not hmac.compare_digest(request["scriptSha256"], expected_sha256):
        raise RemediationError("The approved SHA-256 does not match the stored script")

    command = [
        "/usr/bin/systemd-run", "--quiet", "--wait", "--pipe", "--collect",
        "--property=Type=oneshot", "--property=TimeoutStartSec=150s",
        sys.executable, str(Path(__file__).resolve()), "execute-shell",
        request_id, expected_sha256,
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, check=False, shell=False, text=True,
            timeout=165,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
        )
    except subprocess.TimeoutExpired:
        raise RemediationError("The host remediation unit timed out; inspect systemd and the remediation audit log.") from None
    except OSError:
        raise RemediationError("Could not start the host-level remediation unit via systemd-run.") from None
    output = completed.stdout.strip()
    try:
        result = json.loads(output)
    except json.JSONDecodeError:
        if completed.returncode != 0:
            detail = completed.stderr.strip()[:500] or "The host remediation unit failed before returning a result."
            print(json.dumps({
                "requestId": request_id, "scriptSha256": expected_sha256,
                "status": "execution_failed", "exitCode": None,
                "stdout": "", "stderr": detail,
            }, ensure_ascii=False))
            return 1
        raise RemediationError("The host remediation unit returned invalid structured output") from None
    if not isinstance(result, dict):
        raise RemediationError("The host remediation unit returned an invalid result")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if completed.returncode == 0 and result.get("status") == "completed" else 1


def execute_shell_request(
    request_id: str, expected_sha256: str, policy: Any, service_uid: int
) -> int:
    """Host-level transient unit claims and executes one exact validated proposal."""
    if len(expected_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in expected_sha256):
        raise RemediationError("Invalid shell proposal SHA-256")
    request = load_any_request(request_id, policy, service_uid)
    if request.get("action") != "run_shell_script":
        raise RemediationError("This request is not a shell-script proposal")
    if not hmac.compare_digest(request["scriptSha256"], expected_sha256):
        raise RemediationError("The shell script hash changed before execution")
    target = "sha256:" + request["scriptSha256"]
    claim_request(request_id, "approval_started")
    append_audit(audit_record(request_id, "run_shell_script", target, "approval_started"))
    result = execute_approved_shell(request["script"])
    append_audit(audit_record(
        request_id, "run_shell_script", target, result["status"],
        scriptSha256=request["scriptSha256"], exitCode=result["exitCode"],
        stdout=result["stdout"], stderr=result["stderr"],
    ))
    print(json.dumps({
        "requestId": request_id,
        "scriptSha256": request["scriptSha256"],
        **result,
    }, ensure_ascii=False))
    return 0 if result["status"] == "completed" else 1


def reject_request(request_id: str, policy: Any, service_uid: int) -> int:
    request = load_any_request(request_id, policy, service_uid)
    action, target = format_request(request)
    print(f"Request: {request_id} — {action} {target}")
    confirmation = input(f"To reject this request, type REJECT {request_id}: ")
    if confirmation != f"REJECT {request_id}":
        print("Rejection cancelled.")
        return 2
    claim_request(request_id, "rejected")
    append_audit(audit_record(request_id, request["action"], target, "rejected"))
    print("Request rejected; no action was executed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Approve or reject bounded Linux MCP recovery proposals (root only)."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="List valid pending recovery proposals")
    approve = commands.add_parser("approve", help="Approve one exact recovery action")
    approve.add_argument("request_id")
    approve_shell = commands.add_parser("approve-shell", help="Execute one exact script approved in the Dashboard")
    approve_shell.add_argument("request_id")
    approve_shell.add_argument("sha256")
    execute_shell = commands.add_parser("execute-shell", help=argparse.SUPPRESS)
    execute_shell.add_argument("request_id")
    execute_shell.add_argument("sha256")
    reject = commands.add_parser("reject", help="Reject one pending recovery proposal")
    reject.add_argument("request_id")
    args = parser.parse_args()

    try:
        require_root()
        policy, service_uid = load_context()
        if args.command == "list":
            return list_requests(policy, service_uid)
        if args.command == "approve":
            return approve_request(args.request_id, policy, service_uid)
        if args.command == "approve-shell":
            approval_token = sys.stdin.read(8193)
            if len(approval_token) > 8192:
                raise RemediationError("Approval token exceeds the allowed size")
            return approve_shell_request_noninteractive(args.request_id, args.sha256, policy, service_uid, approval_token.strip())
        if args.command == "execute-shell":
            return execute_shell_request(args.request_id, args.sha256, policy, service_uid)
        if args.command == "reject":
            return reject_request(args.request_id, policy, service_uid)
        parser.error("Unknown command")
    except (RemediationError, KeyError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
