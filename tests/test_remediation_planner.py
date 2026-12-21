from __future__ import annotations

import pytest

from linux_mcp_agent.remediation_planner import build_remediation_plan


@pytest.mark.parametrize(
    ("category", "expected_tool"),
    [
        ("cpu_threshold", "list_processes"),
        ("memory_threshold", "list_processes"),
        ("disk_threshold", None),
        ("unknown", "get_system_metrics"),
    ],
)
def test_planner_returns_bounded_recommendations(
    category: str,
    expected_tool: str | None,
) -> None:
    plan = build_remediation_plan(
        {
            "incidentId": "a" * 32,
            "status": "active",
            "category": category,
            "evidence": {"mountPoint": "/"},
        }
    )
    assert plan["status"] == "plan_only"
    assert plan["executionPerformed"] is False
    assert len(plan["recommendations"]) == 1
    assert plan["recommendations"][0]["tool"] == expected_tool
    assert plan["rollbackPlan"]


def test_planner_rejects_invalid_incident() -> None:
    with pytest.raises(ValueError, match="Invalid incident"):
        build_remediation_plan({"incidentId": "../bad", "status": "pending", "category": "cpu", "evidence": {}})


def test_failed_service_check_plan_only_recommends_retry() -> None:
    plan = build_remediation_plan(
        {
            "incidentId": "c" * 32,
            "status": "active",
            "category": "service_check_failed",
            "evidence": {"unit": "demo.service", "checkError": "systemctl timed out"},
        },
        allowed_restart_units=("demo.service",),
    )
    recommendation = plan["recommendations"][0]
    assert recommendation["tool"] == "get_service_status"
    assert recommendation["requiresApproval"] is False
    assert plan["executionPerformed"] is False


def test_resolved_incident_does_not_offer_mutating_action() -> None:
    plan = build_remediation_plan(
        {
            "incidentId": "b" * 32,
            "status": "resolved",
            "category": "service_unavailable",
            "evidence": {"unit": "demo.service"},
        },
        allowed_restart_units=("demo.service",),
    )
    assert plan["recommendations"][0]["id"] == "verify_recovery"
    assert plan["recommendations"][0]["requiresApproval"] is False


def test_disk_plan_offers_read_only_preview_for_allowlisted_log_directory() -> None:
    plan = build_remediation_plan(
        {
            "incidentId": "d" * 32,
            "status": "active",
            "category": "disk_threshold",
            "evidence": {"mountPoint": "/var"},
        },
        allowed_log_cleanup_dirs=("/var/log/demo-app",),
        log_cleanup_min_age_days=45,
    )
    recommendation = plan["recommendations"][0]
    assert recommendation["tool"] == "preview_rotated_log_cleanup"
    assert recommendation["arguments"] == {
        "directory": "/var/log/demo-app",
        "older_than_days": 45,
    }
    assert recommendation["requiresApproval"] is False
    assert plan["executionPerformed"] is False


def test_unavailable_service_prefers_explicitly_allowlisted_start() -> None:
    plan = build_remediation_plan(
        {
            "incidentId": "e" * 32,
            "status": "active",
            "category": "service_unavailable",
            "evidence": {"unit": "demo.service"},
        },
        allowed_restart_units=("demo.service",),
        allowed_start_units=("demo.service",),
    )
    recommendation = plan["recommendations"][0]
    assert recommendation["tool"] == "request_service_start"
    assert recommendation["requiresApproval"] is True
