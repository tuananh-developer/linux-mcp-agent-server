"""Deterministic, read-only analysis for bounded OpenSSH journal entries."""

from __future__ import annotations

import ipaddress
import re
from collections import Counter, defaultdict
from typing import Any, cast

_IP_TOKEN = r"(?:\[[0-9a-fA-F:]+\]|(?:\d{1,3}\.){3}\d{1,3}|[0-9a-fA-F:]{2,})"
_REMOTE_IP_PATTERNS = (
    re.compile(rf"\b(?:from\s+|rhost=)({_IP_TOKEN})", re.IGNORECASE),
    re.compile(
        rf"\b(?:Connection closed by|Disconnected from)"
        rf"(?:\s+(?:authenticating\s+)?user\s+\S+)?\s+({_IP_TOKEN})\s+port\b",
        re.IGNORECASE,
    ),
)
_EVENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("accepted_password", re.compile(r"\bAccepted password for\b", re.IGNORECASE)),
    ("accepted_publickey", re.compile(r"\bAccepted publickey for\b", re.IGNORECASE)),
    ("failed_password", re.compile(r"\bFailed password for\b", re.IGNORECASE)),
    ("failed_publickey", re.compile(r"\bFailed publickey for\b", re.IGNORECASE)),
    ("invalid_user", re.compile(r"\bInvalid user\b", re.IGNORECASE)),
    (
        "authentication_error",
        re.compile(r"\b(authentication failure|maximum authentication attempts exceeded|PAM .*authentication failure)\b", re.IGNORECASE),
    ),
    (
        "connection_closed",
        re.compile(r"\b(Connection closed|Disconnected from)\b", re.IGNORECASE),
    ),
    (
        "preauth_or_protocol",
        re.compile(r"\b(Did not receive identification string|Unable to negotiate|no matching .* found)\b", re.IGNORECASE),
    ),
)
_FAILURE_EVENTS = {
    "failed_password",
    "failed_publickey",
    "invalid_user",
    "authentication_error",
}
_SUCCESS_EVENTS = {"accepted_password", "accepted_publickey"}
_SUSPICIOUS_FAILURE_THRESHOLD = 5
_MAX_SAMPLE_EVENTS = 12
_MAX_MESSAGE_CHARS = 320


def _classify(message: str) -> str:
    for event, pattern in _EVENT_PATTERNS:
        if pattern.search(message):
            return event
    return "other"


def _source_ip(message: str) -> str | None:
    """Return a remote peer IP only when the log uses an explicit peer marker.

    Do not treat listener bind addresses such as 0.0.0.0 or :: as client IPs.
    """
    for pattern in _REMOTE_IP_PATTERNS:
        for match in pattern.finditer(message):
            candidate = match.group(1).strip("[]")
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
    return None


def analyze_ssh_log_entries(
    journal_result: dict[str, Any],
    *,
    suspicious_failure_threshold: int = _SUSPICIOUS_FAILURE_THRESHOLD,
) -> dict[str, Any]:
    """Summarize allowlisted SSH journal entries without taking host actions."""
    if (
        type(suspicious_failure_threshold) is not int
        or not 1 <= suspicious_failure_threshold <= 100
    ):
        raise ValueError("suspicious_failure_threshold must be between 1 and 100")

    raw_entries = journal_result.get("content")
    if not isinstance(raw_entries, list):
        raise ValueError("SSH journal result has no entry list")

    entries = cast(list[Any], raw_entries[:200])
    counts: Counter[str] = Counter()
    sources: dict[str, Counter[str]] = defaultdict(Counter)
    samples: list[dict[str, Any]] = []
    timestamps: list[str] = []

    for raw_entry in entries:
        if not isinstance(raw_entry, dict):
            continue
        entry = cast(dict[str, Any], raw_entry)
        message = entry.get("message")
        if not isinstance(message, str) or not message.strip():
            continue

        event = _classify(message)
        counts[event] += 1
        source_ip = _source_ip(message)
        if source_ip is not None:
            sources[source_ip][event] += 1
            sources[source_ip]["total"] += 1

        timestamp = entry.get("timestamp")
        if isinstance(timestamp, str) and timestamp:
            timestamps.append(timestamp)

        if len(samples) < _MAX_SAMPLE_EVENTS and event != "other":
            samples.append(
                {
                    "timestamp": timestamp if isinstance(timestamp, str) else None,
                    "event": event,
                    "sourceIp": source_ip,
                    "message": message[:_MAX_MESSAGE_CHARS],
                }
            )

    failed = sum(counts[event] for event in _FAILURE_EVENTS)
    successful = sum(counts[event] for event in _SUCCESS_EVENTS)
    source_rows = [
        {
            "ip": address,
            "totalEvents": values["total"],
            "failedAttempts": sum(values[event] for event in _FAILURE_EVENTS),
            "successfulLogins": sum(values[event] for event in _SUCCESS_EVENTS),
        }
        for address, values in sources.items()
    ]
    source_rows.sort(
        key=lambda item: (
            int(cast(int, item["failedAttempts"])),
            int(cast(int, item["totalEvents"])),
        ),
        reverse=True,
    )
    noisy_sources = [
        {
            **item,
            "reason": (
                f"{item['failedAttempts']} failed authentication events in the returned log sample "
                f"(heuristic threshold: {suspicious_failure_threshold})."
            ),
        }
        for item in source_rows
        if int(cast(int, item["failedAttempts"])) >= suspicious_failure_threshold
    ]

    unit = journal_result.get("unit", "ssh.service")
    result_status = journal_result.get("status")
    truncated = journal_result.get("truncated") is True
    if not entries:
        status = "empty"
    elif truncated or result_status == "partial":
        status = "partial"
    else:
        status = "ok"

    return {
        "status": status,
        "sourceType": "systemd-journal",
        "unit": unit,
        "linesReturned": len(entries),
        "linesAnalyzed": sum(counts.values()),
        "truncated": truncated,
        "timeRange": {
            "from": min(timestamps) if timestamps else None,
            "to": max(timestamps) if timestamps else None,
        },
        "eventCounts": {
            "failedPassword": counts["failed_password"],
            "failedPublicKey": counts["failed_publickey"],
            "invalidUser": counts["invalid_user"],
            "authenticationErrors": counts["authentication_error"],
            "acceptedPassword": counts["accepted_password"],
            "acceptedPublicKey": counts["accepted_publickey"],
            "connectionClosed": counts["connection_closed"],
            "preauthOrProtocol": counts["preauth_or_protocol"],
            "other": counts["other"],
        },
        "failedAuthenticationEvents": failed,
        "successfulLogins": successful,
        "uniqueSourceIps": len(sources),
        "topSourceIps": source_rows[:10],
        "potentiallyNoisySources": noisy_sources[:10],
        "sampleEvents": samples,
        "notes": [
            "Counts describe only the returned, bounded SSH journal sample; they are not a complete security audit.",
            "A source IP with repeated failures is a heuristic for review, not proof of malicious activity.",
            "Successful logins are listed separately; verify whether they are expected before taking action.",
            "The analyzer is read-only and never blocks IP addresses or changes SSH configuration.",
        ],
    }
