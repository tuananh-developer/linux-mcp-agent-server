from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from linux_mcp_agent import incident_monitor
from linux_mcp_agent.config import ConfigurationError, Settings
from linux_mcp_agent.incident_monitor import IncidentStore, IncidentStoreError
from linux_mcp_agent.remediation_planner import build_remediation_plan


def test_incident_store_creates_updates_and_resolves_incidents(tmp_path: Path) -> None:
    store = IncidentStore(tmp_path / "incidents")
    start = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
    finding = {
        "fingerprint": "threshold:cpu:",
        "severity": "warning",
        "category": "cpu_threshold",
        "title": "CPU usage above configured threshold",
        "summary": "CPU crossed its configured threshold.",
        "evidence": {
            "observedAt": start.isoformat(),
            "metric": "cpu",
            "currentPercent": 91.0,
            "thresholdPercent": 85.0,
        },
    }

    created = store.reconcile([finding], now=start)
    assert len(created) == 1
    incident_id = str(created[0]["incidentId"])
    assert created[0]["status"] == "active"
    assert created[0]["occurrences"] == 1

    updated = store.reconcile([finding], now=start + timedelta(minutes=1))
    assert len(updated) == 1
    assert updated[0]["incidentId"] == incident_id
    assert updated[0]["occurrences"] == 2

    resolved = store.reconcile([], now=start + timedelta(minutes=2))
    assert resolved == []
    history = store.list_incidents(status="all", limit=10)
    assert history["count"] == 1
    assert history["incidents"][0]["status"] == "resolved"
    assert store.get_incident(incident_id)["resolvedAt"] is not None


def test_incident_store_deduplicates_same_finding_in_a_cycle(tmp_path: Path) -> None:
    store = IncidentStore(tmp_path / "incidents")
    finding = {
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo unavailable",
        "summary": "Demo service is not active.",
        "evidence": {"unit": "demo.service"},
    }
    active = store.reconcile([finding, finding])
    assert len(active) == 1
    assert active[0]["occurrences"] == 1


def test_incident_store_fails_closed_for_non_private_directory(tmp_path: Path) -> None:
    directory = tmp_path / "incidents"
    directory.mkdir(mode=0o700)
    directory.chmod(0o755)
    with pytest.raises(IncidentStoreError, match="private directory"):
        IncidentStore(directory).list_incidents()


def test_incident_id_is_validated_before_file_access(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="incident ID"):
        IncidentStore(tmp_path / "incidents").get_incident("../../etc/passwd")


def test_monitor_settings_validate_interval_and_monitored_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ALLOWED_SYSTEMD_UNITS", "demo.service")
    monkeypatch.setenv("MONITORED_SYSTEMD_UNITS", "demo.service")
    monkeypatch.setenv("MONITOR_INCIDENTS_DIR", str(tmp_path / "incidents"))
    monkeypatch.setenv("MCP_REMEDIATION_APPROVER_SUBJECTS", "operator-subject,second-subject")
    settings = Settings.from_env()
    assert settings.remediation_approver_subjects == ("operator-subject", "second-subject")
    assert settings.monitor_enabled is True
    assert settings.monitor_interval_seconds == 60
    assert settings.monitored_systemd_units == ("demo.service",)
    assert settings.monitor_incidents_dir == tmp_path / "incidents"

    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "5")
    with pytest.raises(ConfigurationError, match="MONITOR_INTERVAL_SECONDS"):
        Settings.from_env()

    monkeypatch.setenv("MONITOR_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("MONITORED_SYSTEMD_UNITS", "ssh.service")
    with pytest.raises(ConfigurationError, match="MONITORED_SYSTEMD_UNITS"):
        Settings.from_env()


def test_collect_findings_uses_thresholds_and_only_configured_services(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ALLOWED_SYSTEMD_UNITS", "demo.service")
    monkeypatch.setenv("MONITORED_SYSTEMD_UNITS", "demo.service")
    monkeypatch.setenv("MONITOR_INCIDENTS_DIR", str(tmp_path / "incidents"))
    settings = Settings.from_env()

    def fake_system_alerts(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "timestamp": "2026-12-20T08:00:00Z",
            "alerts": [
                {
                    "metric": "cpu",
                    "currentPercent": 96.0,
                    "thresholdPercent": 85.0,
                    "message": "CPU threshold exceeded",
                },
            ],
        }

    def fake_service_status(
        unit: str, *_args: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        return {
            "unit": unit,
            "timestamp": "2026-12-20T08:00:00Z",
            "loadState": "loaded",
            "activeState": "inactive",
            "subState": "dead",
            "result": "exit-code",
        }

    monkeypatch.setattr(incident_monitor, "get_system_alerts", fake_system_alerts)
    monkeypatch.setattr(incident_monitor, "get_service_status", fake_service_status)

    findings = incident_monitor.collect_findings(settings)
    assert {item["category"] for item in findings} == {
        "cpu_threshold",
        "service_unavailable",
    }
    cpu = next(item for item in findings if item["category"] == "cpu_threshold")
    assert cpu["severity"] == "critical"
    service = next(item for item in findings if item["category"] == "service_unavailable")
    assert service["evidence"]["unit"] == "demo.service"


def test_service_status_command_error_is_not_reported_as_outage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ALLOWED_SYSTEMD_UNITS", "demo.service")
    monkeypatch.setenv("MONITORED_SYSTEMD_UNITS", "demo.service")
    monkeypatch.setenv("MONITOR_INCIDENTS_DIR", str(tmp_path / "incidents"))
    settings = Settings.from_env()
    def fake_empty_alerts(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"timestamp": "2026-12-20T08:00:00Z", "alerts": []}

    monkeypatch.setattr(incident_monitor, "get_system_alerts", fake_empty_alerts)

    def unavailable(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("systemctl timed out")

    monkeypatch.setattr(incident_monitor, "get_service_status", unavailable)
    findings = incident_monitor.collect_findings(settings)
    assert len(findings) == 1
    assert findings[0]["category"] == "service_check_failed"
    assert findings[0]["severity"] == "warning"
    assert findings[0]["fingerprint"] == "service:demo.service"
    assert "not proof" in findings[0]["summary"]


def test_planner_returns_read_only_cpu_steps_and_no_execution(tmp_path: Path) -> None:
    store = IncidentStore(tmp_path / "incidents")
    finding = {
        "fingerprint": "threshold:cpu:",
        "severity": "warning",
        "category": "cpu_threshold",
        "title": "CPU high",
        "summary": "CPU threshold exceeded",
        "evidence": {"metric": "cpu", "currentPercent": 91, "thresholdPercent": 85},
    }
    incident = store.reconcile([finding])[0]
    plan = build_remediation_plan(incident)
    assert plan["status"] == "plan_only"
    assert plan["executionPerformed"] is False
    assert plan["recommendations"][0]["tool"] == "list_processes"
    assert plan["recommendations"][0]["arguments"]["sort_by"] == "cpu"
    assert plan["recommendations"][0]["requiresApproval"] is False


def test_planner_requires_allowlisted_unit_for_restart_recommendation(
    tmp_path: Path,
) -> None:
    store = IncidentStore(tmp_path / "incidents")
    finding = {
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Service unavailable",
        "summary": "The service is inactive",
        "evidence": {"unit": "demo.service", "activeState": "inactive"},
    }
    incident = store.reconcile([finding])[0]

    denied = build_remediation_plan(incident, allowed_restart_units=())
    assert denied["recommendations"][0]["tool"] == "get_service_status"
    assert denied["recommendations"][0]["requiresApproval"] is False

    allowed = build_remediation_plan(
        incident, allowed_restart_units=("demo.service",)
    )
    recommendation = allowed["recommendations"][0]
    assert recommendation["tool"] == "request_service_restart"
    assert recommendation["arguments"]["unit"] == "demo.service"
    assert recommendation["requiresApproval"] is True
    assert allowed["executionPerformed"] is False
