"""Periodic, bounded host checks with a small persistent incident history.

The monitor only reads telemetry and configured systemd units. It never executes
mutating commands, reads logs, or performs remediation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from linux_mcp_agent.config import Settings
from linux_mcp_agent.diagnostics import get_service_status, get_system_alerts

logger = logging.getLogger(__name__)

_INCIDENT_ID_RE = re.compile(r"[a-f0-9]{32}\Z")
_MAX_HISTORY = 200
_MAX_FINDINGS_PER_CYCLE = 128
_MAX_RECORD_BYTES = 64 * 1024


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat(timespec="milliseconds")


class IncidentStoreError(RuntimeError):
    """Raised when the private incident store is unsafe or unreadable."""


class IncidentStore:
    """Persist bounded incident records in a service-private directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._lock = threading.RLock()

    def _ensure_directory(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            metadata = self.directory.lstat()
        except OSError as exc:
            raise IncidentStoreError("Incident storage is unavailable") from exc
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise IncidentStoreError("Incident storage must be a private directory owned by the MCP service account")

    def _read_record(self, path: Path) -> dict[str, Any] | None:
        try:
            metadata = path.lstat()
            if (
                not stat.S_ISREG(metadata.st_mode)
                or stat.S_ISLNK(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
                or metadata.st_size > _MAX_RECORD_BYTES
            ):
                return None
            raw = path.read_text(encoding="utf-8")
            value = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or value.get("incidentId") != path.stem:
            return None
        if value.get("status") not in {"active", "resolved"}:
            return None
        if not isinstance(value.get("fingerprint"), str):
            return None
        return value

    def _records(self) -> list[dict[str, Any]]:
        self._ensure_directory()
        records: list[dict[str, Any]] = []
        try:
            paths = sorted(self.directory.glob("*.json"))[:_MAX_HISTORY + 32]
        except OSError as exc:
            raise IncidentStoreError("Could not list incident history") from exc
        for path in paths:
            record = self._read_record(path)
            if record is not None:
                records.append(record)
        return records

    def _write(self, record: dict[str, Any]) -> None:
        self._ensure_directory()
        target = self.directory / f"{record['incidentId']}.json"
        descriptor = -1
        temporary_path: Path | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                prefix=".incident-", suffix=".tmp", dir=self.directory
            )
            temporary_path = Path(temporary)
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor = -1
                json.dump(record, stream, ensure_ascii=False, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, target)
            directory_fd = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            raise IncidentStoreError("Could not persist incident state") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _public(record: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in record.items() if key != "fingerprint"}

    def reconcile(
        self,
        findings: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Serialize monitor updates with background analysis metadata writes."""
        with self._lock:
            return self._reconcile_locked(findings, now=now)

    def _reconcile_locked(
        self,
        findings: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Upsert current findings and close incidents that are no longer present."""
        if len(findings) > _MAX_FINDINGS_PER_CYCLE:
            raise IncidentStoreError("Too many findings in one monitoring cycle")
        timestamp = _iso(now)
        records = self._records()
        active_by_fingerprint = {
            str(record["fingerprint"]): record
            for record in records
            if record.get("status") == "active"
        }
        seen: set[str] = set()

        for finding in findings:
            fingerprint = finding.get("fingerprint")
            if not isinstance(fingerprint, str) or not 1 <= len(fingerprint) <= 256:
                continue
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            existing = active_by_fingerprint.get(fingerprint)
            if existing is None:
                import secrets

                record = {
                    "incidentId": secrets.token_hex(16),
                    "fingerprint": fingerprint,
                    "status": "active",
                    "severity": finding.get("severity", "warning"),
                    "category": finding.get("category", "system"),
                    "title": str(finding.get("title", "System alert"))[:160],
                    "summary": str(finding.get("summary", ""))[:1000],
                    "evidence": finding.get("evidence", {}),
                    "firstSeenAt": timestamp,
                    "lastSeenAt": timestamp,
                    "occurrences": 1,
                    "resolvedAt": None,
                }
            else:
                record = dict(existing)
                record["severity"] = finding.get("severity", record["severity"])
                record["title"] = str(finding.get("title", record["title"]))[:160]
                record["summary"] = str(finding.get("summary", record["summary"]))[:1000]
                record["evidence"] = finding.get("evidence", record["evidence"])
                record["lastSeenAt"] = timestamp
                record["occurrences"] = min(int(record.get("occurrences", 1)) + 1, 1_000_000)
                record["resolvedAt"] = None
            self._write(record)

        for fingerprint, record in active_by_fingerprint.items():
            if fingerprint not in seen:
                resolved = dict(record)
                resolved["status"] = "resolved"
                resolved["resolvedAt"] = timestamp
                resolved["lastSeenAt"] = timestamp
                self._write(resolved)

        self._prune()
        return list(self.list_incidents(status="active", limit=50)["incidents"])

    def _prune(self) -> None:
        records = self._records()
        if len(records) <= _MAX_HISTORY:
            return
        resolved = sorted(
            (record for record in records if record.get("status") == "resolved"),
            key=lambda record: str(record.get("resolvedAt", "")),
        )
        for record in resolved[: max(0, len(records) - _MAX_HISTORY)]:
            (self.directory / f"{record['incidentId']}.json").unlink(missing_ok=True)

    def list_incidents(
        self, *, status: str = "active", limit: int = 20
    ) -> dict[str, Any]:
        with self._lock:
            return self._list_incidents_locked(status=status, limit=limit)

    def _list_incidents_locked(
        self, *, status: str = "active", limit: int = 20
    ) -> dict[str, Any]:
        if status not in {"active", "resolved", "all"}:
            raise ValueError("status must be active, resolved or all")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        records = self._records()
        selected = [
            record for record in records
            if status == "all" or record.get("status") == status
        ]
        selected.sort(
            key=lambda record: str(record.get("lastSeenAt", "")),
            reverse=True,
        )
        public = [self._public(record) for record in selected[:limit]]
        return {
            "timestamp": _iso(),
            "status": "ok",
            "filter": status,
            "count": len(public),
            "incidents": public,
        }

    def get_incident(self, incident_id: str) -> dict[str, Any]:
        if not _INCIDENT_ID_RE.fullmatch(incident_id):
            raise ValueError("Invalid incident ID")
        with self._lock:
            self._ensure_directory()
            record = self._read_record(self.directory / f"{incident_id}.json")
            if record is None:
                raise ValueError("Incident was not found or is not readable")
            return self._public(record)

    def update_auto_analysis(self, incident_id: str, analysis: dict[str, Any]) -> None:
        """Atomically attach bounded, secret-free analysis metadata to one incident."""
        if not _INCIDENT_ID_RE.fullmatch(incident_id):
            raise ValueError("Invalid incident ID")
        if analysis.get("status") not in {"complete", "failed"}:
            raise ValueError("Invalid automatic-analysis record")
        status = analysis["status"]
        provider = analysis.get("provider")
        model = analysis.get("model")
        attempts = analysis.get("attempts")
        if (
            not isinstance(provider, str) or len(provider) > 24
            or not isinstance(model, str) or len(model) > 128
            or type(attempts) is not int or not 1 <= attempts <= 3
        ):
            raise ValueError("Invalid automatic-analysis metadata")
        safe: dict[str, Any] = {
            "status": status,
            "provider": provider,
            "model": model,
            "attempts": attempts,
        }
        if status == "complete":
            answer = analysis.get("analysis")
            analyzed_at = analysis.get("analyzedAt")
            if (
                not isinstance(answer, str) or not 1 <= len(answer) <= 4000
                or not isinstance(analyzed_at, str) or len(analyzed_at) > 64
            ):
                raise ValueError("Invalid automatic-analysis result")
            safe.update({"analysis": answer, "analyzedAt": analyzed_at})
            proposed_script = analysis.get("proposedScript")
            if proposed_script is not None:
                if (
                    not isinstance(proposed_script, str)
                    or not proposed_script.strip()
                    or len(proposed_script.encode("utf-8")) > 12_000
                    or "\x00" in proposed_script
                    or any(
                        ord(character) < 32 and character not in "\n\t"
                        for character in proposed_script
                    )
                ):
                    raise ValueError("Invalid automatic shell proposal")
                safe["proposedScript"] = proposed_script
                proposal_kind = analysis.get("proposalKind", "ai")
                if proposal_kind not in {"ai", "diagnostic"}:
                    raise ValueError("Invalid automatic shell proposal kind")
                safe["proposalKind"] = proposal_kind
            remediation_iteration = analysis.get("remediationIteration")
            if remediation_iteration is not None:
                if type(remediation_iteration) is not int or not 1 <= remediation_iteration <= 6:
                    raise ValueError("Invalid remediation iteration")
                safe["remediationIteration"] = remediation_iteration
            last_executed_script = analysis.get("lastExecutedScript")
            if last_executed_script is not None:
                if (
                    not isinstance(last_executed_script, str)
                    or not last_executed_script.strip()
                    or len(last_executed_script.encode("utf-8")) > 12_000
                ):
                    raise ValueError("Invalid last executed shell script")
                safe["lastExecutedScript"] = last_executed_script
            followup_status = analysis.get("followupStatus")
            if followup_status is not None:
                if followup_status not in {"running", "failed", "ready"}:
                    raise ValueError("Invalid remediation follow-up status")
                safe["followupStatus"] = followup_status
            followup_error = analysis.get("followupError")
            if followup_error is not None:
                if not isinstance(followup_error, str) or len(followup_error) > 400:
                    raise ValueError("Invalid remediation follow-up error")
                safe["followupError"] = followup_error
            last_request_id = analysis.get("lastExecutionRequestId")
            if last_request_id is not None:
                if not isinstance(last_request_id, str) or not _INCIDENT_ID_RE.fullmatch(last_request_id):
                    raise ValueError("Invalid last execution request ID")
                safe["lastExecutionRequestId"] = last_request_id
            last_status = analysis.get("lastExecutionStatus")
            if last_status is not None:
                if last_status not in {"completed", "failed", "timed_out", "execution_failed"}:
                    raise ValueError("Invalid last execution status")
                safe["lastExecutionStatus"] = last_status
            if "lastExecutionExitCode" in analysis:
                last_exit_code = analysis.get("lastExecutionExitCode")
                if last_exit_code is not None and type(last_exit_code) is not int:
                    raise ValueError("Invalid last execution exit code")
                safe["lastExecutionExitCode"] = last_exit_code
            last_execution_at = analysis.get("lastExecutionAt")
            if last_execution_at is not None:
                if not isinstance(last_execution_at, str) or len(last_execution_at) > 64:
                    raise ValueError("Invalid last execution timestamp")
                safe["lastExecutionAt"] = last_execution_at
            last_summary = analysis.get("lastExecutionSummary")
            if last_summary is not None:
                if not isinstance(last_summary, str) or len(last_summary) > 1200:
                    raise ValueError("Invalid last execution summary")
                safe["lastExecutionSummary"] = last_summary
            followup_attempts = analysis.get("followupAttempts")
            if followup_attempts is not None:
                if type(followup_attempts) is not int or not 1 <= followup_attempts <= 3:
                    raise ValueError("Invalid remediation follow-up attempt count")
                safe["followupAttempts"] = followup_attempts
            last_execution_result = analysis.get("lastExecutionResult")
            if last_execution_result is not None:
                if not isinstance(last_execution_result, dict):
                    raise ValueError("Invalid last execution result")
                execution_result = cast(dict[str, Any], last_execution_result)
                if set(execution_result) - {"status", "exitCode", "stdout", "stderr", "legacySummary"}:
                    raise ValueError("Unexpected last execution result fields")
                result_status = execution_result.get("status")
                result_exit_code = execution_result.get("exitCode")
                result_stdout = execution_result.get("stdout")
                result_stderr = execution_result.get("stderr")
                if (
                    result_status not in {"completed", "failed", "timed_out", "execution_failed"}
                    or (result_exit_code is not None and type(result_exit_code) is not int)
                    or not isinstance(result_stdout, str) or len(result_stdout) > 5000
                    or not isinstance(result_stderr, str) or len(result_stderr) > 5000
                ):
                    raise ValueError("Invalid last execution result")
                safe_result: dict[str, Any] = {
                    "status": result_status,
                    "exitCode": result_exit_code,
                    "stdout": result_stdout,
                    "stderr": result_stderr,
                }
                legacy_result_summary = execution_result.get("legacySummary")
                if legacy_result_summary is not None:
                    if not isinstance(legacy_result_summary, str) or len(legacy_result_summary) > 1200:
                        raise ValueError("Invalid legacy execution summary")
                    safe_result["legacySummary"] = legacy_result_summary
                safe["lastExecutionResult"] = safe_result
        else:
            error = analysis.get("error")
            retry_at = analysis.get("retryAt", 0)
            if not isinstance(error, str) or len(error) > 400:
                raise ValueError("Invalid automatic-analysis error")
            if type(retry_at) is not int or retry_at < 0:
                raise ValueError("Invalid automatic-analysis retry time")
            safe.update({"error": error, "retryAt": retry_at})
        with self._lock:
            self._ensure_directory()
            path = self.directory / f"{incident_id}.json"
            record = self._read_record(path)
            if record is None:
                raise ValueError("Incident was not found or is not readable")
            record["autoAnalysis"] = safe
            self._write(record)


    def update_email_notification(
        self, incident_id: str, notification: dict[str, Any]
    ) -> None:
        """Atomically persist bounded email-delivery state without SMTP credentials."""
        if not _INCIDENT_ID_RE.fullmatch(incident_id):
            raise ValueError("Invalid incident ID")
        alert_status = notification.get("alertStatus")
        analysis_status = notification.get("analysisStatus")
        if alert_status not in {"pending", "sent", "failed"}:
            raise ValueError("Invalid email alert status")
        if analysis_status not in {"waiting", "pending", "sent", "failed", "not_needed"}:
            raise ValueError("Invalid email analysis status")

        safe: dict[str, Any] = {}
        for key, maximum in (("alertAttempts", 5), ("analysisAttempts", 5)):
            value = notification.get(key, 0)
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(f"Invalid email notification field: {key}")
            safe[key] = value
        for key in ("alertRetryAt", "analysisRetryAt"):
            value = notification.get(key, 0)
            if type(value) is not int or value < 0:
                raise ValueError(f"Invalid email notification field: {key}")
            safe[key] = value
        for key in ("alertSentAt", "analysisSentAt"):
            value = notification.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 64):
                raise ValueError(f"Invalid email notification field: {key}")
            safe[key] = value
        for key in ("alertLastError", "analysisLastError"):
            value = notification.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 240):
                raise ValueError(f"Invalid email notification field: {key}")
            safe[key] = value
        safe["alertStatus"] = alert_status
        safe["analysisStatus"] = analysis_status

        with self._lock:
            self._ensure_directory()
            path = self.directory / f"{incident_id}.json"
            record = self._read_record(path)
            if record is None:
                raise ValueError("Incident was not found or is not readable")
            record["emailNotification"] = safe
            self._write(record)


def collect_findings(settings: Settings) -> list[dict[str, Any]]:
    """Collect only configured threshold alerts and explicitly monitored services."""
    findings: list[dict[str, Any]] = []
    alerts = get_system_alerts(
        settings.allowed_disk_paths,
        cpu_threshold_percent=settings.cpu_warning_threshold_percent,
        memory_threshold_percent=settings.memory_warning_threshold_percent,
        disk_threshold_percent=settings.disk_warning_threshold_percent,
    )
    for alert in alerts.get("alerts", []):
        if not isinstance(alert, dict):
            continue
        metric = alert.get("metric")
        if metric not in {"cpu", "memory", "disk"}:
            continue
        mount_point = alert.get("mountPoint")
        fingerprint = f"threshold:{metric}:{mount_point if isinstance(mount_point, str) else ''}"
        current = alert.get("currentPercent")
        threshold = alert.get("thresholdPercent")
        evidence: dict[str, Any] = {
            "observedAt": alerts.get("timestamp"),
            "metric": metric,
            "currentPercent": current,
            "thresholdPercent": threshold,
        }
        if isinstance(mount_point, str):
            evidence["mountPoint"] = mount_point[:256]
        severity = (
            "critical"
            if isinstance(current, (int, float)) and current >= 95
            else "warning"
        )
        message = alert.get("message")
        if not isinstance(message, str):
            message = "Configured system threshold exceeded"
        findings.append(
            {
                "fingerprint": fingerprint,
                "severity": severity,
                "category": f"{metric}_threshold",
                "title": f"{metric.capitalize()} usage above configured threshold",
                "summary": message[:1000],
                "evidence": evidence,
            }
        )

    for unit in settings.monitored_systemd_units:
        try:
            service = get_service_status(
                unit, settings.allowed_systemd_units, settings.systemctl_path
            )
            if service.get("activeState") == "active" and service.get("loadState") == "loaded":
                continue
            evidence = {
                "observedAt": service.get("timestamp"),
                "unit": unit,
                "activeState": service.get("activeState"),
                "subState": service.get("subState"),
                "loadState": service.get("loadState"),
                "result": service.get("result"),
            }
            summary = f"Monitored service {unit} is not active"
        except (RuntimeError, ValueError) as exc:
            evidence = {"unit": unit, "checkError": str(exc)[:240]}
            findings.append(
                {
                    "fingerprint": f"service:{unit}",
                    "severity": "warning",
                    "category": "service_check_failed",
                    "title": f"Could not check monitored service: {unit}",
                    "summary": f"Monitoring could not verify service {unit}; this is not proof that the service is down.",
                    "evidence": evidence,
                }
            )
            continue
        findings.append(
            {
                "fingerprint": f"service:{unit}",
                "severity": "critical",
                "category": "service_unavailable",
                "title": f"Monitored service unavailable: {unit}",
                "summary": summary,
                "evidence": evidence,
            }
        )
    return findings


def run_monitor_cycle(settings: Settings, store: IncidentStore) -> list[dict[str, Any]]:
    """Run one read-only monitoring cycle and reconcile the incident store."""
    return store.reconcile(collect_findings(settings))


async def monitor_loop(settings: Settings, store: IncidentStore | None = None) -> None:
    """Run periodic checks for the lifetime of the ASGI application."""
    if not settings.monitor_enabled:
        logger.info("Background incident monitoring is disabled")
        return
    store = store or IncidentStore(settings.monitor_incidents_dir)
    logger.info(
        "Starting incident monitor (interval=%ss, monitored_services=%s)",
        settings.monitor_interval_seconds,
        len(settings.monitored_systemd_units),
    )
    while True:
        try:
            await asyncio.to_thread(run_monitor_cycle, settings, store)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Incident monitoring cycle failed")
        await asyncio.sleep(settings.monitor_interval_seconds)
