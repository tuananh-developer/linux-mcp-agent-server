from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import linux_mcp_agent.remediation as remediation


def write_policy(path: Path, *, units: list[str], ttl: int = 300) -> None:
    path.write_text(
        json.dumps(
            {"version": 1, "allowed_restart_units": units, "request_ttl_seconds": ttl}
        ),
        encoding="utf-8",
    )
    path.chmod(0o640)


def test_missing_policy_disables_recovery(tmp_path: Path) -> None:
    policy = remediation.load_remediation_policy(tmp_path / "missing.json")
    assert policy.allowed_restart_units == ()
    assert policy.request_ttl_seconds == 300


def test_dangling_policy_symlink_does_not_disable_recovery(tmp_path: Path) -> None:
    policy_path = tmp_path / "remediation-policy.json"
    policy_path.symlink_to(tmp_path / "missing-target.json")
    with pytest.raises(remediation.RemediationError):
        remediation.load_remediation_policy(policy_path)


def test_loads_exact_restart_allowlist(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    write_policy(path, units=["linux-mcp-agent-recovery-demo.service"], ttl=600)
    policy = remediation.load_remediation_policy(path)
    assert policy.allowed_restart_units == ("linux-mcp-agent-recovery-demo.service",)
    assert policy.request_ttl_seconds == 600


@pytest.mark.parametrize(
    "unit",
    [
        "ssh.service", "sshd.service", "linux-mcp-agent.service", "docker.service",
        "../demo.service", "demo.service;id", "demo",
    ],
)
def test_policy_rejects_unsafe_or_critical_units(tmp_path: Path, unit: str) -> None:
    path = tmp_path / "policy.json"
    write_policy(path, units=[unit])
    with pytest.raises(remediation.RemediationError):
        remediation.load_remediation_policy(path)


def test_policy_rejects_duplicate_or_invalid_ttl(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    write_policy(path, units=["demo.service", "demo.service"])
    with pytest.raises(remediation.RemediationError):
        remediation.load_remediation_policy(path)
    write_policy(path, units=[], ttl=30)
    with pytest.raises(remediation.RemediationError):
        remediation.load_remediation_policy(path)


def test_policy_root_ownership_is_required_for_admin_reads(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    write_policy(path, units=[])
    with pytest.raises(remediation.RemediationError, match="root-owned"):
        remediation.load_remediation_policy(path, require_root_owned=True)


def test_create_request_is_pending_and_never_executes_systemctl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = tmp_path / "requests"
    invoked = False

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal invoked
        invoked = True
        raise AssertionError("MCP request creation must not execute systemctl")

    monkeypatch.setattr(remediation.subprocess, "run", forbidden)
    result = remediation.create_service_restart_request(
        "linux-mcp-agent-recovery-demo.service",
        "The demo web service is unavailable.",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        requests_dir=requests,
        requested_by="test-subject",
    )
    request_path = requests / f"{result['requestId']}.json"
    assert result["status"] == "pending_approval"
    assert result["executionPerformed"] is False
    assert request_path.exists()
    assert stat.S_IMODE(request_path.stat().st_mode) == 0o600
    assert invoked is False


def test_expired_requests_are_pruned_before_enforcing_queue_limit(tmp_path: Path) -> None:
    requests = tmp_path / "requests"
    first = remediation.create_service_restart_request(
        "linux-mcp-agent-recovery-demo.service",
        "The demo service is unavailable.",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        requests_dir=requests,
        ttl_seconds=60,
    )
    first_path = requests / f"{first['requestId']}.json"
    payload = json.loads(first_path.read_text(encoding="utf-8"))
    payload["expiresAt"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    first_path.write_text(json.dumps(payload), encoding="utf-8")
    first_path.chmod(0o600)

    second = remediation.create_service_restart_request(
        "linux-mcp-agent-recovery-demo.service",
        "The demo service is unavailable again.",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        requests_dir=requests,
        ttl_seconds=60,
    )

    assert not first_path.exists()
    assert (requests / f"{second['requestId']}.json").exists()


def test_create_request_rejects_unapproved_service_and_bad_reason(tmp_path: Path) -> None:
    with pytest.raises(remediation.RemediationError, match=r"critical|allowlist"):
        remediation.create_service_restart_request(
            "ssh.service",
            "Restart ssh service now.",
            allowed_units=("ssh.service",),
            requests_dir=tmp_path / "requests",
        )
    with pytest.raises(remediation.RemediationError, match="reason"):
        remediation.create_service_restart_request(
            "linux-mcp-agent-recovery-demo.service",
            "no",
            allowed_units=("linux-mcp-agent-recovery-demo.service",),
            requests_dir=tmp_path / "requests",
        )


def test_request_queue_is_bounded(tmp_path: Path) -> None:
    requests = tmp_path / "requests"
    requests.mkdir(mode=0o700)
    for index in range(remediation.MAX_PENDING_REQUESTS):
        path = requests / f"{index:032x}.json"
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o600)
    with pytest.raises(remediation.RemediationError, match="queue is full"):
        remediation.create_service_restart_request(
            "linux-mcp-agent-recovery-demo.service",
            "The demo service is unavailable.",
            allowed_units=("linux-mcp-agent-recovery-demo.service",),
            requests_dir=requests,
        )


def test_load_request_validates_owner_and_expiry(tmp_path: Path) -> None:
    result = remediation.create_service_restart_request(
        "linux-mcp-agent-recovery-demo.service",
        "The demo service is unavailable.",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        requests_dir=tmp_path / "requests",
    )
    request = remediation.load_service_restart_request(
        result["requestId"],
        tmp_path / "requests",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        expected_owner_uid=os.geteuid(),
        ttl_seconds=300,
    )
    assert request["unit"] == "linux-mcp-agent-recovery-demo.service"
    with pytest.raises(remediation.RemediationError, match="owned"):
        remediation.load_service_restart_request(
            result["requestId"],
            tmp_path / "requests",
            allowed_units=("linux-mcp-agent-recovery-demo.service",),
            expected_owner_uid=os.geteuid() + 1,
            ttl_seconds=300,
        )


def test_load_request_rejects_expired_and_symlinked_files(tmp_path: Path) -> None:
    result = remediation.create_service_restart_request(
        "linux-mcp-agent-recovery-demo.service",
        "The demo service is unavailable.",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        requests_dir=tmp_path / "requests",
        ttl_seconds=60,
    )
    now = datetime.now(UTC) + timedelta(minutes=5)
    with pytest.raises(remediation.RemediationError, match="expired"):
        remediation.load_service_restart_request(
            result["requestId"],
            tmp_path / "requests",
            allowed_units=("linux-mcp-agent-recovery-demo.service",),
            expected_owner_uid=os.geteuid(),
            ttl_seconds=60,
            now=now,
        )
    path = tmp_path / "requests" / f"{result['requestId']}.json"
    target = tmp_path / "target.json"
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(remediation.RemediationError):
        remediation.load_service_restart_request(
            result["requestId"],
            tmp_path / "requests",
            allowed_units=("linux-mcp-agent-recovery-demo.service",),
            expected_owner_uid=os.geteuid(),
            ttl_seconds=60,
        )


def test_restart_executor_uses_fixed_argv_and_verifies_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        return type("Result", (), {"returncode": 0, "stdout": "active\n"})()

    monkeypatch.setattr(remediation.subprocess, "run", fake_run)
    result = remediation.restart_service_and_verify(
        "linux-mcp-agent-recovery-demo.service",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
    )
    assert result["status"] == "verified_active"
    assert result["verifiedActive"] is True
    assert calls[0][0] == [
        "/usr/bin/systemctl", "restart", "linux-mcp-agent-recovery-demo.service",
    ]
    assert calls[0][1]["shell"] is False
    assert calls[1][0] == [
        "/usr/bin/systemctl", "is-active", "linux-mcp-agent-recovery-demo.service",
    ]


def test_loads_expanded_recovery_policy(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "allowed_restart_units": ["demo-restart.service"],
                "allowed_start_units": ["demo-start.service"],
                "allowed_log_cleanup_dirs": ["/var/log/demo-app"],
                "log_cleanup_min_age_days": 45,
                "max_log_cleanup_files": 25,
                "request_ttl_seconds": 600,
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o640)

    policy = remediation.load_remediation_policy(path)
    assert policy.allowed_restart_units == ("demo-restart.service",)
    assert policy.allowed_start_units == ("demo-start.service",)
    assert policy.allowed_log_cleanup_dirs == ("/var/log/demo-app",)
    assert policy.log_cleanup_min_age_days == 45
    assert policy.max_log_cleanup_files == 25


@pytest.mark.parametrize("directory", ["/", "/var/log", "/var/log/journal", "/var/log/journal/system"])
def test_policy_rejects_broad_or_sensitive_log_cleanup_directories(
    tmp_path: Path,
    directory: str,
) -> None:
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "allowed_restart_units": [],
                "allowed_log_cleanup_dirs": [directory],
                "request_ttl_seconds": 300,
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o640)
    with pytest.raises(remediation.RemediationError, match="application directories"):
        remediation.load_remediation_policy(path)


def test_policy_rejects_unsafe_cleanup_limits(tmp_path: Path) -> None:
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "allowed_restart_units": [],
                "allowed_log_cleanup_dirs": ["/var/log/demo-app"],
                "log_cleanup_min_age_days": 2,
                "max_log_cleanup_files": 100,
                "request_ttl_seconds": 300,
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o640)
    with pytest.raises(remediation.RemediationError, match="min_age_days"):
        remediation.load_remediation_policy(path)
