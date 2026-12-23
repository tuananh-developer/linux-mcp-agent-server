from __future__ import annotations

from typing import Any

import pytest

from linux_mcp_agent.ssh_log_analysis import analyze_ssh_log_entries


def entry(message: str, timestamp: str = "2026-12-23T08:00:00+00:00") -> dict[str, Any]:
    return {"timestamp": timestamp, "priority": 6, "message": message}


def test_analyzes_authentication_events_and_groups_source_ips() -> None:
    result = analyze_ssh_log_entries(
        {
            "status": "ok",
            "unit": "ssh.service",
            "truncated": False,
            "content": [
                entry("Failed password for invalid user admin from 203.0.113.8 port 41952 ssh2"),
                entry("Invalid user guest from 203.0.113.8 port 41953"),
                entry("Failed publickey for root from 2001:db8::9 port 22 ssh2"),
                entry("Accepted publickey for deploy from 203.0.113.9 port 22 ssh2"),
                entry("Connection closed by authenticating user deploy 203.0.113.9 port 22 [preauth]"),
            ],
        },
        suspicious_failure_threshold=2,
    )

    assert result["status"] == "ok"
    assert result["unit"] == "ssh.service"
    assert result["linesAnalyzed"] == 5
    assert result["failedAuthenticationEvents"] == 3
    assert result["successfulLogins"] == 1
    assert result["eventCounts"]["failedPassword"] == 1
    assert result["eventCounts"]["invalidUser"] == 1
    assert result["eventCounts"]["failedPublicKey"] == 1
    assert result["eventCounts"]["acceptedPublicKey"] == 1
    assert result["uniqueSourceIps"] == 3
    assert result["topSourceIps"][0]["ip"] == "203.0.113.8"
    assert result["topSourceIps"][0]["failedAttempts"] == 2
    assert result["potentiallyNoisySources"][0]["ip"] == "203.0.113.8"
    assert "not proof" in result["notes"][1]


def test_ignores_listener_bind_addresses_as_source_ips() -> None:
    result = analyze_ssh_log_entries(
        {
            "status": "ok",
            "unit": "ssh.service",
            "truncated": False,
            "content": [
                entry("Server listening on 0.0.0.0 port 22."),
                entry("Server listening on :: port 22."),
                entry("Server listening on 127.0.0.1 port 2222."),
            ],
        }
    )

    assert result["uniqueSourceIps"] == 0
    assert result["topSourceIps"] == []


def test_extracts_remote_ips_only_from_explicit_peer_fields() -> None:
    result = analyze_ssh_log_entries(
        {
            "status": "ok",
            "unit": "ssh.service",
            "truncated": False,
            "content": [
                entry("pam_unix(sshd:auth): authentication failure; rhost=192.0.2.21 user=admin"),
                entry("Connection closed by authenticating user deploy 2001:db8::21 port 22 [preauth]"),
                entry("Server listening on 0.0.0.0 port 22."),
            ],
        }
    )

    assert result["uniqueSourceIps"] == 2
    assert {row["ip"] for row in result["topSourceIps"]} == {"192.0.2.21", "2001:db8::21"}


def test_empty_journal_is_not_reported_as_clean_security_state() -> None:
    result = analyze_ssh_log_entries(
        {"status": "ok", "unit": "ssh.service", "truncated": False, "content": []}
    )

    assert result["status"] == "empty"
    assert result["linesAnalyzed"] == 0
    assert result["failedAuthenticationEvents"] == 0
    assert result["timeRange"] == {"from": None, "to": None}
    assert result["sampleEvents"] == []


def test_preserves_partial_status_when_source_was_truncated() -> None:
    result = analyze_ssh_log_entries(
        {
            "status": "partial",
            "unit": "ssh.service",
            "truncated": True,
            "content": [entry("Failed password for root from 192.0.2.44 port 22 ssh2")],
        }
    )

    assert result["status"] == "partial"
    assert result["truncated"] is True
    assert result["failedAuthenticationEvents"] == 1


def test_only_returns_bounded_sample_events_and_source_ips() -> None:
    entries = [
        entry(f"Failed password for user{i} from 192.0.2.{i + 1} port 22 ssh2")
        for i in range(25)
    ]
    result = analyze_ssh_log_entries(
        {"status": "ok", "unit": "ssh.service", "truncated": False, "content": entries}
    )

    assert result["linesReturned"] == 25
    assert len(result["sampleEvents"]) == 12
    assert len(result["topSourceIps"]) == 10


@pytest.mark.parametrize("threshold", [0, 101, True])
def test_rejects_invalid_suspicious_failure_threshold(threshold: int) -> None:
    with pytest.raises(ValueError, match="suspicious_failure_threshold"):
        analyze_ssh_log_entries(
            {"content": []}, suspicious_failure_threshold=threshold
        )


def test_rejects_missing_entry_list() -> None:
    with pytest.raises(ValueError, match="entry list"):
        analyze_ssh_log_entries({})
