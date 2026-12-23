from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, cast

import pytest

import linux_mcp_agent.log_reader as log_reader
from linux_mcp_agent.log_reader import (
    LogReadError,
    LogSource,
    load_log_sources,
    read_allowed_log,
    run_journalctl_bounded,
    search_allowed_logs,
)


def test_load_log_sources(tmp_path: Path) -> None:
    config = tmp_path / "logs.json"
    config.write_text(json.dumps({"ssh": {"unit": "ssh.service"}}), encoding="utf-8")
    assert load_log_sources(config) == {"ssh": LogSource(kind="journald", unit="ssh.service")}


def test_load_log_sources_rejects_non_service_unit(tmp_path: Path) -> None:
    config = tmp_path / "logs.json"
    config.write_text(json.dumps({"ssh": {"unit": "../../etc/passwd"}}), encoding="utf-8")
    with pytest.raises(LogReadError):
        load_log_sources(config)


def test_read_allowed_log_uses_fixed_argv_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = json.dumps({
        "__REALTIME_TIMESTAMP": "1793520000000000",
        "PRIORITY": "6",
        "MESSAGE": "Authorization: Bearer abc.def.ghi password=hunter2 api_key=abcd1234 service started",
    })
    captured: dict[str, Any] = {}

    def fake_which(_path: str) -> str:
        return "/usr/bin/journalctl"

    def fake_run(args: list[str], **kwargs: Any) -> tuple[str, bool, int]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return output + "\n", False, 0

    monkeypatch.setattr("linux_mcp_agent.log_reader.shutil.which", fake_which)
    monkeypatch.setattr("linux_mcp_agent.log_reader.run_journalctl_bounded", fake_run)
    result = read_allowed_log("ssh", 5, sources={"ssh": "ssh.service"})

    assert captured["args"] == [
        "/usr/bin/journalctl",
        "--no-pager",
        "--output=json",
        "--output-fields=__REALTIME_TIMESTAMP,PRIORITY,MESSAGE",
        "--unit",
        "ssh.service",
        "--lines",
        "5",
    ]
    assert captured["kwargs"]["max_output_bytes"] == 65536
    assert "[REDACTED]" in result["content"][0]["message"]
    assert "hunter2" not in result["content"][0]["message"]
    assert "abcd1234" not in result["content"][0]["message"]


def test_read_allowed_log_rejects_unknown_alias() -> None:
    with pytest.raises(PermissionError):
        read_allowed_log("../../etc/passwd", 5, sources={"ssh": "ssh.service"})


def test_read_allowed_log_rejects_out_of_range_lines() -> None:
    with pytest.raises(ValueError):
        read_allowed_log("ssh", 201, sources={"ssh": "ssh.service"})
    with pytest.raises(ValueError):
        read_allowed_log("ssh", True, sources={"ssh": "ssh.service"})


def test_read_allowed_log_redacts_json_secrets_basic_auth_and_url_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = json.dumps({
        "__REALTIME_TIMESTAMP": "1793520000000000",
        "PRIORITY": "6",
        "MESSAGE": (
            'Authorization: Basic dXNlcjpwYXNz "client_secret": "s3cr3t" '
            "https://admin:topsecret@auth.home.arpa/realms/linux-agent"
        ),
    })

    def fake_which(_path: str) -> str:
        return "/usr/bin/journalctl"

    def fake_run(args: list[str], **kwargs: Any) -> tuple[str, bool, int]:
        del args, kwargs
        return output + "\n", False, 0

    monkeypatch.setattr("linux_mcp_agent.log_reader.shutil.which", fake_which)
    monkeypatch.setattr("linux_mcp_agent.log_reader.run_journalctl_bounded", fake_run)
    result = read_allowed_log("ssh", 5, sources={"ssh": "ssh.service"})
    msg = result["content"][0]["message"]
    assert "dXNlcjpwYXNz" not in msg
    assert "s3cr3t" not in msg
    assert "topsecret" not in msg
    assert msg.count("[REDACTED]") == 3


def test_read_allowed_log_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_which(_path: str) -> str:
        return "/usr/bin/journalctl"

    def timeout(*_args: Any, **_kwargs: Any) -> tuple[str, bool, int]:
        raise TimeoutError("Journal query exceeded its configured time limit")

    monkeypatch.setattr("linux_mcp_agent.log_reader.shutil.which", fake_which)
    monkeypatch.setattr("linux_mcp_agent.log_reader.run_journalctl_bounded", timeout)
    with pytest.raises(TimeoutError):
        read_allowed_log("ssh", 5, sources={"ssh": "ssh.service"})


def test_bounded_process_reader_caps_output() -> None:
    output, truncated, return_code = run_journalctl_bounded(
        [
            sys.executable,
            "-c",
            "import time; print('x' * 10000, flush=True); time.sleep(5)",
        ],
        timeout_seconds=2.0,
        max_output_bytes=128,
    )

    assert len(output.encode("utf-8")) <= 129
    assert truncated is True
    assert return_code != 0


def test_bounded_process_reader_enforces_timeout() -> None:
    with pytest.raises(TimeoutError):
        run_journalctl_bounded(
            [sys.executable, "-c", "import time; time.sleep(1)"],
            timeout_seconds=0.05,
            max_output_bytes=128,
        )




def test_read_allowed_log_handles_out_of_range_journal_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = json.dumps({
        "__REALTIME_TIMESTAMP": "99999999999999999999",
        "PRIORITY": "6",
        "MESSAGE": "service still started",
    })

    def fake_which(_path: str) -> str:
        return "/usr/bin/journalctl"

    def fake_journalctl(
        _args: list[str],
        *,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> tuple[str, bool, int]:
        return output + "\n", False, 0

    monkeypatch.setattr(log_reader.shutil, "which", cast(Any, fake_which))
    monkeypatch.setattr(
        log_reader,
        "run_journalctl_bounded",
        cast(Any, fake_journalctl),
    )

    result = read_allowed_log("ssh", 5, sources={"ssh": "ssh.service"})

    assert result["content"][0]["timestamp"] is None
    assert result["content"][0]["message"] == "service still started"


def test_load_log_sources_accepts_global_journal_and_file_aliases(tmp_path: Path) -> None:
    config = tmp_path / "logs.json"
    config.write_text(json.dumps({
        "system": {"type": "journald"},
        "auth": {"type": "file", "path": "/var/log/auth.log"},
    }), encoding="utf-8")
    assert load_log_sources(config) == {
        "system": LogSource(kind="journald"),
        "auth": LogSource(kind="file", path="/var/log/auth.log"),
    }


def test_load_log_sources_rejects_file_path_traversal(tmp_path: Path) -> None:
    config = tmp_path / "logs.json"
    config.write_text(json.dumps({
        "secrets": {"type": "file", "path": "/var/log/../../etc/shadow"},
    }), encoding="utf-8")
    with pytest.raises(LogReadError):
        load_log_sources(config)


def test_read_allowed_log_tails_file_and_redacts_secrets(tmp_path: Path) -> None:
    log_file = tmp_path / "application.log"
    log_file.write_text(
        "service started\nrequest failed password=hunter2\nAuthorization: Bearer abc.def.ghi\n",
        encoding="utf-8",
    )
    result = read_allowed_log(
        "application",
        10,
        sources={"application": LogSource(kind="file", path=str(log_file))},
    )
    messages = [entry["message"] for entry in result["content"]]
    assert result["sourceType"] == "file"
    assert any("service started" in message for message in messages)
    assert all("hunter2" not in message and "abc.def.ghi" not in message for message in messages)


def test_read_allowed_log_does_not_follow_file_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "target.log"
    target.write_text("do not follow\n", encoding="utf-8")
    link = tmp_path / "alias.log"
    link.symlink_to(target)
    with pytest.raises(LogReadError):
        read_allowed_log(
            "app",
            10,
            sources={"app": LogSource(kind="file", path=str(link))},
        )


def test_read_allowed_log_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "application.pipe"
    os.mkfifo(fifo)
    with pytest.raises(LogReadError, match="regular file"):
        read_allowed_log(
            "application",
            10,
            sources={"application": LogSource(kind="file", path=str(fifo))},
        )


def test_search_allowed_logs_searches_multiple_aliases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    journal_line = json.dumps({
        "__REALTIME_TIMESTAMP": "1793520000000000",
        "PRIORITY": "3",
        "MESSAGE": "Failed password for test from 192.0.2.10",
    })
    app_log = tmp_path / "app.log"
    app_log.write_text("worker started\nrequest failed with timeout\n", encoding="utf-8")

    def fake_which(_path: str) -> str:
        return "/usr/bin/journalctl"

    def fake_journalctl(
        _args: list[str],
        *,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> tuple[str, bool, int]:
        del timeout_seconds, max_output_bytes
        return journal_line + "\n", False, 0

    monkeypatch.setattr("linux_mcp_agent.log_reader.shutil.which", fake_which)
    monkeypatch.setattr(
        "linux_mcp_agent.log_reader.run_journalctl_bounded",
        fake_journalctl,
    )

    result = search_allowed_logs(
        None,
        "failed",
        20,
        sources={
            "ssh": "ssh.service",
            "application": LogSource(kind="file", path=str(app_log)),
        },
    )
    assert result["sourcesSearched"] == ["application", "ssh"]
    assert result["matchesReturned"] == 2
    assert {entry["alias"] for entry in result["matches"]} == {"application", "ssh"}
    assert result["status"] == "ok"


def test_search_allowed_logs_rejects_unknown_alias_and_unbounded_inputs() -> None:
    with pytest.raises(PermissionError):
        search_allowed_logs(
            ["not-allowed"],
            None,
            10,
            sources={"ssh": "ssh.service"},
        )
    with pytest.raises(ValueError):
        search_allowed_logs(None, None, 201, sources={"ssh": "ssh.service"})
