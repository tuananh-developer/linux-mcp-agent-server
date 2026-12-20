from __future__ import annotations

from typing import Any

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
