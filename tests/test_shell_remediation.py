from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from linux_mcp_agent import shell_remediation as shell


def test_shell_request_is_proposal_only_and_hash_bound(tmp_path: Path) -> None:
    result = shell.create_shell_request(
        "set -e\nprintf 'approved\\n'\n",
        "Repair the application configuration after inspecting the incident.",
        requests_dir=tmp_path / "requests",
        requested_by="operator",
    )
    assert result["status"] == "pending_approval"
    assert result["executionPerformed"] is False
    assert result["scriptSha256"] == shell._script_digest(result["script"])
    loaded = shell.load_shell_request(
        result["requestId"], tmp_path / "requests",
        expected_owner_uid=os.geteuid(), ttl_seconds=300,
    )
    assert loaded["script"] == result["script"]


def test_shell_request_rejects_modified_script(tmp_path: Path) -> None:
    result = shell.create_shell_request(
        "echo safe",
        "Investigate and repair the application issue.",
        requests_dir=tmp_path / "requests",
    )
    path = tmp_path / "requests" / (result["requestId"] + ".json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["script"] = "echo changed"
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(shell.RemediationError, match="hash"):
        shell.load_shell_request(
            result["requestId"], tmp_path / "requests",
            expected_owner_uid=os.geteuid(), ttl_seconds=300,
        )


def test_shell_executor_runs_only_when_called_and_bounds_output(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        return type("Result", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    monkeypatch.setattr(shell.subprocess, "run", fake_run)
    result = shell.execute_approved_shell("echo ok")
    assert result["status"] == "completed"
    assert calls[0][0][:6] == ["/bin/bash", "--noprofile", "--norc", "-euo", "pipefail", "-c"]
    assert calls[0][1]["shell"] is False
    assert calls[0][1]["cwd"] == "/"
    assert calls[0][1]["env"]["PATH"] == "/usr/sbin:/usr/bin:/sbin:/bin"


def test_shell_proposal_rejects_empty_and_oversized_scripts(tmp_path: Path) -> None:
    with pytest.raises(shell.RemediationError):
        shell.create_shell_request("", "This is a sufficiently long reason.", requests_dir=tmp_path / "a")
    with pytest.raises(shell.RemediationError):
        shell.create_shell_request("x" * 12_001, "This is a sufficiently long reason.", requests_dir=tmp_path / "b")
