from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import linux_mcp_agent.remediation_actions as actions


def make_old_file(path: Path, *, days: int = 45) -> None:
    path.write_bytes(b"rotated log contents")
    path.chmod(0o600)
    old_time = (datetime.now(UTC) - timedelta(days=days)).timestamp()
    os.utime(path, (old_time, old_time))


def test_service_start_request_is_proposal_only_and_owner_checked(tmp_path: Path) -> None:
    requests_dir = tmp_path / "requests"
    result = actions.create_service_start_request(
        "linux-mcp-agent-recovery-demo.service",
        "The approved recovery demo should be started.",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        requests_dir=requests_dir,
        requested_by="test-subject",
    )

    path = requests_dir / f"{result['requestId']}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert result["action"] == "start_service"
    assert result["status"] == "pending_approval"
    assert result["executionPerformed"] is False
    assert payload["action"] == "start_service"
    assert path.stat().st_mode & 0o777 == 0o600

    loaded = actions.load_service_start_request(
        result["requestId"],
        requests_dir,
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
        expected_owner_uid=os.geteuid(),
        ttl_seconds=300,
    )
    assert loaded["unit"] == "linux-mcp-agent-recovery-demo.service"

    with pytest.raises(actions.RemediationError, match="allowlist"):
        actions.load_service_start_request(
            result["requestId"],
            requests_dir,
            allowed_units=(),
            expected_owner_uid=os.geteuid(),
            ttl_seconds=300,
        )


def test_start_executor_uses_fixed_argv_and_verifies_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        return type("Result", (), {"returncode": 0, "stdout": "active\\n"})()

    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    result = actions.start_service_and_verify(
        "linux-mcp-agent-recovery-demo.service",
        allowed_units=("linux-mcp-agent-recovery-demo.service",),
    )
    assert result["status"] == "verified_active"
    assert result["verifiedActive"] is True
    assert calls[0][0] == [
        "/usr/bin/systemctl", "start", "linux-mcp-agent-recovery-demo.service",
    ]
    assert calls[0][1]["shell"] is False
    assert calls[1][0] == [
        "/usr/bin/systemctl", "is-active", "linux-mcp-agent-recovery-demo.service",
    ]


def test_log_cleanup_request_is_proposal_only_and_policy_checked(tmp_path: Path) -> None:
    directory = str(tmp_path / "application-logs")
    requests_dir = tmp_path / "requests"
    result = actions.create_log_cleanup_request(
        directory,
        45,
        "Remove old rotated logs after reviewing the disk pressure.",
        allowed_directories=(directory,),
        minimum_age_days=30,
        requests_dir=requests_dir,
        requested_by="test-subject",
    )
    path = requests_dir / f"{result['requestId']}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert result["action"] == "cleanup_rotated_logs"
    assert result["executionPerformed"] is False
    assert payload["directory"] == directory
    assert payload["olderThanDays"] == 45

    loaded = actions.load_log_cleanup_request(
        result["requestId"],
        requests_dir,
        allowed_directories=(directory,),
        minimum_age_days=30,
        expected_owner_uid=os.geteuid(),
        ttl_seconds=300,
    )
    assert loaded["directory"] == directory
    with pytest.raises(actions.RemediationError, match="allowlist"):
        actions.load_log_cleanup_request(
            result["requestId"],
            requests_dir,
            allowed_directories=(),
            minimum_age_days=30,
            expected_owner_uid=os.geteuid(),
            ttl_seconds=300,
        )
    with pytest.raises(actions.RemediationError, match="administrator minimum"):
        actions.create_log_cleanup_request(
            directory,
            7,
            "The requested retention window is too short.",
            allowed_directories=(directory,),
            minimum_age_days=30,
            requests_dir=requests_dir,
        )


def test_preview_and_cleanup_touch_only_old_rotated_logs(tmp_path: Path) -> None:
    directory = tmp_path / "application-logs"
    directory.mkdir(mode=0o700)
    old_one = directory / "api.log.1"
    old_two = directory / "worker.log.2.gz"
    active = directory / "api.log"
    unrelated = directory / "notes.txt"
    recent = directory / "recent.log.1"

    for path in (old_one, old_two, active, unrelated, recent):
        path.write_bytes(b"log data")
        path.chmod(0o600)
    make_old_file(old_one)
    make_old_file(old_two)
    make_old_file(active)
    make_old_file(unrelated)
    make_old_file(recent, days=2)
    (directory / "linked.log.1").symlink_to(old_one)

    allowed = (str(directory),)
    preview = actions.preview_rotated_log_cleanup(
        str(directory),
        30,
        allowed_directories=allowed,
        minimum_age_days=30,
        expected_owner_uid=os.geteuid(),
    )
    assert preview["candidateCount"] == 2
    assert preview["sampleNames"] == ["api.log.1", "worker.log.2.gz"]
    assert preview["executionPerformed"] is False

    result = actions.cleanup_rotated_logs(
        str(directory),
        30,
        allowed_directories=allowed,
        minimum_age_days=30,
        maximum_files=2,
        expected_owner_uid=os.geteuid(),
    )
    assert result["deletedFiles"] == 2
    assert result["status"] == "cleanup_completed"
    assert not old_one.exists()
    assert not old_two.exists()
    assert active.exists()
    assert unrelated.exists()
    assert recent.exists()
    assert (directory / "linked.log.1").is_symlink()


def test_cleanup_refuses_more_than_administrator_file_limit(tmp_path: Path) -> None:
    directory = tmp_path / "application-logs"
    directory.mkdir(mode=0o700)
    first = directory / "api.log.1"
    second = directory / "worker.log.1"
    make_old_file(first)
    make_old_file(second)

    with pytest.raises(actions.RemediationError, match="exceeding the administrator limit"):
        actions.cleanup_rotated_logs(
            str(directory),
            30,
            allowed_directories=(str(directory),),
            minimum_age_days=30,
            maximum_files=1,
            expected_owner_uid=os.geteuid(),
        )
    assert first.exists() and second.exists()


def test_cleanup_rejects_symlinked_directory(tmp_path: Path) -> None:
    real = tmp_path / "real-logs"
    real.mkdir(mode=0o700)
    linked = tmp_path / "linked-logs"
    linked.symlink_to(real, target_is_directory=True)

    with pytest.raises(actions.RemediationError, match="symlinked"):
        actions.preview_rotated_log_cleanup(
            str(linked),
            30,
            allowed_directories=(str(linked),),
            minimum_age_days=30,
            expected_owner_uid=os.geteuid(),
        )
