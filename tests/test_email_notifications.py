from __future__ import annotations

import smtplib
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from linux_mcp_agent.email_notifications import (
    EmailConfigurationError,
    SMTPSettings,
    process_email_notifications_once,
)
from linux_mcp_agent.incident_monitor import IncidentStore


def make_smtp_settings() -> SMTPSettings:
    return SMTPSettings(
        host="sandbox.smtp.mailtrap.io",
        port=2525,
        username="sandbox-user",
        password="not-a-real-secret",
        sender="Linux Observatory <alerts@example.com>",
        recipients=("operator@example.com",),
        starttls=True,
    )


def make_incident_store(tmp_path: Path, *, summary: str = "The demo service is inactive.") -> tuple[IncidentStore, str]:
    store = IncidentStore(tmp_path / "monitor" / "incidents")
    created = store.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": summary,
        "evidence": {
            "unit": "demo.service",
            "activeState": "inactive",
            "subState": "dead",
            "loadState": "loaded",
            "result": "success",
            "observedAt": "2026-12-21T10:00:00Z",
        },
    }])
    return store, str(created[0]["incidentId"])


def make_app_settings(tmp_path: Path) -> Any:
    return SimpleNamespace(
        monitor_incidents_dir=tmp_path / "monitor" / "incidents",
        allowed_restart_units=(),
        allowed_start_units=("demo.service",),
        allowed_log_cleanup_dirs=(),
        log_cleanup_min_age_days=30,
        monitor_enabled=True,
        monitor_interval_seconds=10,
    )


def install_fake_smtp(monkeypatch: pytest.MonkeyPatch, *, fail_first: bool = False) -> list[EmailMessage]:
    sent: list[EmailMessage] = []

    class FakeSMTP:
        failures_left = 1 if fail_first else 0

        def __init__(self, host: str, port: int, timeout: float) -> None:
            assert host == "sandbox.smtp.mailtrap.io"
            assert port == 2525
            assert timeout > 0

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def ehlo(self) -> None:
            return None

        def starttls(self, *, context: Any) -> None:
            assert context is not None

        def login(self, username: str, password: str) -> None:
            assert username == "sandbox-user"
            assert password == "not-a-real-secret"

        def send_message(self, message: EmailMessage) -> dict[str, Any]:
            if type(self).failures_left:
                type(self).failures_left -= 1
                raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
            sent.append(message)
            return {}

    monkeypatch.setattr("linux_mcp_agent.email_notifications.smtplib.SMTP", FakeSMTP)
    return sent


def test_smtp_configuration_is_opt_in_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALERT_EMAIL_ENABLED", raising=False)
    assert SMTPSettings.from_env() is None

    monkeypatch.setenv("ALERT_EMAIL_ENABLED", "true")
    with pytest.raises(EmailConfigurationError, match="required settings are missing"):
        SMTPSettings.from_env()

    monkeypatch.setenv("SMTP_HOST", "sandbox.smtp.mailtrap.io")
    monkeypatch.setenv("SMTP_PORT", "2525")
    monkeypatch.setenv("SMTP_USERNAME", "sandbox-user")
    monkeypatch.setenv("SMTP_PASSWORD", "sandbox-password")
    monkeypatch.setenv("SMTP_STARTTLS", "false")
    monkeypatch.setenv("ALERT_EMAIL_FROM", "alerts@example.com")
    monkeypatch.setenv("ALERT_EMAIL_RECIPIENTS", "operator@example.com")
    with pytest.raises(EmailConfigurationError, match="transport encryption"):
        SMTPSettings.from_env()

    monkeypatch.setenv("SMTP_STARTTLS", "true")
    monkeypatch.setenv("ALERT_EMAIL_RECIPIENTS", "operator@example.com, admin@example.com")
    config = SMTPSettings.from_env()
    assert config is not None
    assert config.host == "sandbox.smtp.mailtrap.io"
    assert config.recipients == ("operator@example.com", "admin@example.com")
    assert "sandbox-password" not in repr(config)


def test_new_incident_sends_one_alert_and_one_ai_follow_up(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, incident_id = make_incident_store(tmp_path, summary="<script>alert('x')</script>")
    settings = make_app_settings(tmp_path)

    # The owner has enabled automatic AI analysis, so the first email reports that
    # analysis is pending. The result is sent later as one follow-up message.
    from linux_mcp_agent.autonomous_config import AutoAnalysisConfigStore

    AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json").enable(
        "subject-a", "openrouter", "openrouter/free"
    )
    sent = install_fake_smtp(monkeypatch)
    smtp_settings = make_smtp_settings()

    process_email_notifications_once(settings, store, smtp_settings, now=100)
    assert len(sent) == 1
    first_plain = sent[0].get_body(preferencelist=("plain",))
    first_html_part = sent[0].get_body(preferencelist=("html",))
    assert first_plain is not None
    assert first_html_part is not None
    first_text = first_plain.get_content()
    assert "AI automatic analysis" in first_text
    assert "Analysis is pending" in first_text
    first_html = first_html_part.get_content()
    assert "<script>" not in first_html
    assert "&lt;script&gt;" in first_html

    # The worker does not repeat an alert just because the monitor sees the
    # same finding on another cycle.
    process_email_notifications_once(settings, store, smtp_settings, now=110)
    assert len(sent) == 1

    store.update_auto_analysis(incident_id, {
        "status": "complete",
        "provider": "openrouter",
        "model": "openrouter/free",
        "analysis": "Service demo.service is inactive; ask an administrator to start it.",
        "analyzedAt": "2026-12-21T10:01:00Z",
        "attempts": 1,
    })
    process_email_notifications_once(settings, store, smtp_settings, now=120)
    assert len(sent) == 2
    update_plain = sent[1].get_body(preferencelist=("plain",))
    assert update_plain is not None
    update_text = update_plain.get_content()
    assert "AI automatic analysis" in update_text
    assert "ask an administrator to start it" in update_text

    state = store.get_incident(incident_id)["emailNotification"]
    assert state["alertStatus"] == "sent"
    assert state["analysisStatus"] == "sent"
    assert state["alertAttempts"] == 1
    assert state["analysisAttempts"] == 1

    process_email_notifications_once(settings, store, smtp_settings, now=130)
    assert len(sent) == 2
    record_path = tmp_path / "monitor" / "incidents" / f"{incident_id}.json"
    assert "not-a-real-secret" not in record_path.read_text(encoding="utf-8")


def test_email_smtp_failure_retries_with_backoff_and_does_not_duplicate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, incident_id = make_incident_store(tmp_path)
    settings = make_app_settings(tmp_path)
    sent = install_fake_smtp(monkeypatch, fail_first=True)
    smtp_settings = make_smtp_settings()

    process_email_notifications_once(settings, store, smtp_settings, now=100)
    state = store.get_incident(incident_id)["emailNotification"]
    assert state["alertStatus"] == "failed"
    assert state["alertAttempts"] == 1
    assert state["alertRetryAt"] == 160
    assert state["alertLastError"] == "SMTPServerDisconnected: Connection unexpectedly closed"
    assert sent == []

    process_email_notifications_once(settings, store, smtp_settings, now=120)
    assert sent == []

    process_email_notifications_once(settings, store, smtp_settings, now=160)
    assert len(sent) == 1
    state = store.get_incident(incident_id)["emailNotification"]
    assert state["alertStatus"] == "sent"
    assert state["alertAttempts"] == 2


def test_resolved_incident_without_prior_notification_is_not_backfilled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, _incident_id = make_incident_store(tmp_path)
    store.reconcile([])
    sent = install_fake_smtp(monkeypatch)
    process_email_notifications_once(make_app_settings(tmp_path), store, make_smtp_settings(), now=100)
    assert sent == []

def test_email_worker_sends_at_most_one_message_per_cycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store, _first_incident_id = make_incident_store(tmp_path)
    store.reconcile([
        {
            "fingerprint": "threshold:memory:",
            "severity": "warning",
            "category": "memory_threshold",
            "title": "Memory above threshold",
            "summary": "Configured memory threshold exceeded.",
            "evidence": {"metric": "memory", "currentPercent": 95, "thresholdPercent": 90},
        },
        {
            "fingerprint": "threshold:disk:/var",
            "severity": "warning",
            "category": "disk_threshold",
            "title": "Disk usage above threshold on /var",
            "summary": "Configured disk threshold exceeded.",
            "evidence": {
                "metric": "disk",
                "mountPoint": "/var",
                "currentPercent": 92,
                "thresholdPercent": 85,
            },
        },
    ])
    sent = install_fake_smtp(monkeypatch)
    settings = make_app_settings(tmp_path)
    smtp_settings = make_smtp_settings()

    process_email_notifications_once(settings, store, smtp_settings, now=100)
    assert len(sent) == 1

    process_email_notifications_once(settings, store, smtp_settings, now=110)
    assert len(sent) == 2

    process_email_notifications_once(settings, store, smtp_settings, now=120)
    # Both active incidents have now been delivered; no duplicate is sent.
    assert len(sent) == 2

