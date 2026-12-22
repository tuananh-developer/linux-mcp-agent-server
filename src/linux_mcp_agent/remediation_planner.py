"""Deterministic, evidence-bound remediation plans for known incident types.

The planner returns bounded recommendations, not shell commands. It never
executes remediation and does not turn model-generated text into an action.
"""

from __future__ import annotations

from typing import Any


def build_remediation_plan(
    incident: dict[str, Any],
    *,
    allowed_restart_units: tuple[str, ...] = (),
    allowed_start_units: tuple[str, ...] = (),
    allowed_log_cleanup_dirs: tuple[str, ...] = (),
    log_cleanup_min_age_days: int = 30,
) -> dict[str, Any]:
    """Build a small, explainable plan from one stored incident."""
    incident_id = incident.get("incidentId")
    status = incident.get("status")
    category = incident.get("category")
    evidence = incident.get("evidence")
    if not isinstance(incident_id, str) or status not in {"active", "resolved"}:
        raise ValueError("Invalid incident record")
    if not isinstance(category, str) or not isinstance(evidence, dict):
        raise ValueError("Incident is missing diagnosis evidence")

    recommendations: list[dict[str, Any]] = []
    verification_steps: list[str] = []
    diagnosis = "The monitor detected an observation that needs operator review."
    confidence = "low"

    if category == "cpu_threshold":
        diagnosis = "CPU usage crossed the administrator-configured warning threshold."
        confidence = "high"
        recommendations.append(
            {
                "id": "inspect_cpu_processes",
                "title": "Identify the processes consuming the most CPU",
                "risk": "low",
                "requiresApproval": False,
                "tool": "list_processes",
                "arguments": {"limit": 10, "sort_by": "cpu"},
                "reason": "This gathers read-only process evidence before changing anything.",
            }
        )
        verification_steps.append("Recheck CPU metrics and compare them with the configured threshold.")
    elif category == "memory_threshold":
        diagnosis = "Memory usage crossed the administrator-configured warning threshold."
        confidence = "high"
        recommendations.append(
            {
                "id": "inspect_memory_processes",
                "title": "Identify the processes using the most memory",
                "risk": "low",
                "requiresApproval": False,
                "tool": "list_processes",
                "arguments": {"limit": 10, "sort_by": "memory"},
                "reason": "This gathers read-only process evidence; do not kill a process based only on its memory use.",
            }
        )
        verification_steps.append("Recheck memory metrics after investigating the largest consumers.")
    elif category == "disk_threshold":
        mount_point = evidence.get("mountPoint")
        diagnosis = "A configured filesystem crossed its disk-usage threshold."
        confidence = "high"
        cleanup_directory = next(
            (
                directory
                for directory in allowed_log_cleanup_dirs
                if isinstance(mount_point, str)
                and mount_point
                and (
                    mount_point == "/"
                    or directory == mount_point
                    or directory.startswith(mount_point.rstrip("/") + "/")
                )
            ),
            None,
        )
        if cleanup_directory is not None:
            recommendations.append(
                {
                    "id": "preview_allowlisted_rotated_logs",
                    "title": "Preview old rotated logs in an administrator-approved directory",
                    "risk": "low",
                    "requiresApproval": False,
                    "tool": "preview_rotated_log_cleanup",
                    "arguments": {
                        "directory": cleanup_directory,
                        "older_than_days": log_cleanup_min_age_days,
                    },
                    "reason": (
                        "This directory is on the affected filesystem. The preview is read-only "
                        "and reports eligible rotated log files. It does not delete anything; "
                        "any cleanup needs explicit user intent and a separate administrator approval."
                    ),
                }
            )
        else:
            recommendations.append(
                {
                    "id": "inspect_disk_consumers",
                    "title": "Inspect the largest directories on the affected filesystem",
                    "risk": "low",
                    "requiresApproval": False,
                    "tool": None,
                    "arguments": {},
                    "operatorStep": (
                        f"Inspect usage under {mount_point} and review retention policies. "
                        "Do not delete files until their owner and purpose are known."
                        if isinstance(mount_point, str)
                        else "Inspect the affected filesystem and review retention policies before deleting anything."
                    ),
                    "reason": "No log-cleanup directory is allowlisted. The monitor reports capacity only and cannot identify safe files to remove.",
                }
            )
        verification_steps.append("Recheck filesystem usage after any operator-approved cleanup.")
    elif category == "service_check_failed":
        unit = evidence.get("unit")
        diagnosis = "The monitor could not verify the configured service state; this does not establish that the service is down."
        confidence = "low"
        recommendations.append(
            {
                "id": "retry_service_status_check",
                "title": f"Retry the read-only status check for {unit or 'the monitored service'}",
                "risk": "low",
                "requiresApproval": False,
                "tool": "get_service_status",
                "arguments": {"unit": unit} if isinstance(unit, str) else {},
                "reason": "The monitoring check itself failed. Confirm that systemd is reachable before treating this as a service outage.",
            }
        )
        verification_steps.append("Retry get_service_status and confirm the service's load and active state.")
    elif category == "service_unavailable":
        unit = evidence.get("unit")
        diagnosis = "An explicitly monitored systemd service is not reported as active."
        confidence = "medium"
        if isinstance(unit, str) and unit in allowed_start_units:
            recommendations.append(
                {
                    "id": "request_allowlisted_start",
                    "title": f"Request an administrator-approved start of {unit}",
                    "risk": "medium",
                    "requiresApproval": True,
                    "tool": "request_service_start",
                    "arguments": {
                        "unit": unit,
                        "reason": f"Monitoring recorded this service as unavailable: {unit}",
                    },
                    "reason": "The service is reported unavailable. This creates a start proposal only; a root administrator must review and approve it.",
                }
            )
        elif isinstance(unit, str) and unit in allowed_restart_units:
            recommendations.append(
                {
                    "id": "request_allowlisted_restart",
                    "title": f"Request an administrator-approved restart of {unit}",
                    "risk": "medium",
                    "requiresApproval": True,
                    "tool": "request_service_restart",
                    "arguments": {
                        "unit": unit,
                        "reason": f"Monitoring recorded this service as unavailable: {unit}",
                    },
                    "reason": "This creates a pending request only. A root administrator must review and approve it.",
                }
            )
        else:
            recommendations.append(
                {
                    "id": "inspect_service_failure",
                    "title": f"Inspect the service status and its approved operational runbook: {unit or 'unknown service'}",
                    "risk": "low",
                    "requiresApproval": False,
                    "tool": "get_service_status",
                    "arguments": {"unit": unit} if isinstance(unit, str) else {},
                    "reason": "The service is not restart-allowlisted, so this plan does not offer a restart action.",
                }
            )
        verification_steps.append("Use get_service_status to verify the service reports active after any approved action.")
    else:
        recommendations.append(
            {
                "id": "collect_read_only_diagnostics",
                "title": "Collect current system metrics and active incidents",
                "risk": "low",
                "requiresApproval": False,
                "tool": "get_system_metrics",
                "arguments": {},
                "reason": "The planner has no specific action catalog for this incident category.",
            }
        )

    if status == "resolved":
        recommendations = [
            {
                "id": "verify_recovery",
                "title": "Confirm the incident remains resolved",
                "risk": "low",
                "requiresApproval": False,
                "tool": "get_active_incidents",
                "arguments": {"status": "all", "limit": 10},
                "reason": "The monitor has stopped observing this condition; verify it does not recur.",
            }
        ]
        diagnosis = "This incident is marked resolved by the monitor; verify that the condition has not returned."

    return {
        "incidentId": incident_id,
        "status": "plan_only",
        "diagnosis": diagnosis,
        "confidence": confidence,
        "evidence": evidence,
        "recommendations": recommendations,
        "verificationSteps": verification_steps,
        "rollbackPlan": [
            "No changes have been made by this planner.",
            "Approved service starts/restarts remain administrator actions; follow the service-specific runbook if the outcome is worse.",
            "Rotated-log cleanup is destructive and has no automatic rollback; only explicitly allowlisted old rotated logs can be considered.",
        ],
        "executionPerformed": False,
    }
