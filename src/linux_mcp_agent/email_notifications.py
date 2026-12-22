"""Asynchronous email alerts for monitored incidents.

Email delivery is an independent worker. It never blocks monitoring or AI triage,
and it never executes remediation. SMTP credentials are read only from the
protected service environment.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, cast

from linux_mcp_agent.autonomous_config import AutoAnalysisConfigError, AutoAnalysisConfigStore
from linux_mcp_agent.config import Settings
from linux_mcp_agent.incident_monitor import IncidentStore
from linux_mcp_agent.remediation_planner import build_remediation_plan

logger = logging.getLogger(__name__)

_RETRY_DELAYS_SECONDS = (60, 300, 900, 3600)
_MAX_DELIVERY_ATTEMPTS = len(_RETRY_DELAYS_SECONDS) + 1
_MAX_EMAIL_TEXT_CHARS = 12_000


class EmailConfigurationError(ValueError):
    """Raised when email delivery is enabled with incomplete SMTP settings."""


@dataclass(frozen=True, slots=True)
class SMTPSettings:
    host: str
    port: int
    username: str
    password: str = field(repr=False)
    sender: str
    recipients: tuple[str, ...]
    starttls: bool = True
    timeout_seconds: float = 15.0

    @classmethod
    def from_env(cls) -> SMTPSettings | None:
        enabled = os.getenv("ALERT_EMAIL_ENABLED", "false").strip().lower()
        if enabled not in {"true", "false"}:
            raise EmailConfigurationError("ALERT_EMAIL_ENABLED must be true or false.")
        if enabled == "false":
            return None

        required = {
            "SMTP_HOST": os.getenv("SMTP_HOST", "").strip(),
            "SMTP_USERNAME": os.getenv("SMTP_USERNAME", "").strip(),
            "SMTP_PASSWORD": os.getenv("SMTP_PASSWORD", ""),
            "ALERT_EMAIL_FROM": os.getenv("ALERT_EMAIL_FROM", "").strip(),
            "ALERT_EMAIL_RECIPIENTS": os.getenv("ALERT_EMAIL_RECIPIENTS", "").strip(),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise EmailConfigurationError(
                "Email alerts are enabled but required settings are missing: "
                + ", ".join(missing)
            )

        try:
            port = int(os.getenv("SMTP_PORT", "587"))
            timeout = float(os.getenv("SMTP_TIMEOUT_SECONDS", "15"))
        except ValueError as exc:
            raise EmailConfigurationError("SMTP_PORT and SMTP_TIMEOUT_SECONDS must be numeric.") from exc
        if not 1 <= port <= 65535 or not 1 <= timeout <= 60:
            raise EmailConfigurationError("SMTP_PORT or SMTP_TIMEOUT_SECONDS is outside the allowed range.")

        sender = required["ALERT_EMAIL_FROM"]
        sender_address = parseaddr(sender)[1]
        recipients = tuple(
            address.strip()
            for address in required["ALERT_EMAIL_RECIPIENTS"].split(",")
            if address.strip()
        )
        if not sender_address or "@" not in sender_address or any(
            character in sender for character in "\r\n"
        ):
            raise EmailConfigurationError("ALERT_EMAIL_FROM must contain a valid sender address.")
        if not recipients or any(
            not parseaddr(address)[1]
            or "@" not in parseaddr(address)[1]
            or any(character in address for character in "\r\n")
            for address in recipients
        ):
            raise EmailConfigurationError("ALERT_EMAIL_RECIPIENTS must contain valid comma-separated addresses.")
        if any(character in required["SMTP_USERNAME"] + required["SMTP_PASSWORD"] for character in "\r\n"):
            raise EmailConfigurationError("SMTP credentials must not contain line breaks.")

        starttls = os.getenv("SMTP_STARTTLS", "true").strip().lower()
        if starttls != "true":
            raise EmailConfigurationError(
                "SMTP_STARTTLS must be true so SMTP credentials are never sent without transport encryption."
            )

        return cls(
            host=required["SMTP_HOST"],
            port=port,
            username=required["SMTP_USERNAME"],
            password=required["SMTP_PASSWORD"],
            sender=sender,
            recipients=recipients,
            starttls=True,
            timeout_seconds=timeout,
        )


def _automatic_analysis_enabled(settings: Settings) -> bool:
    store = AutoAnalysisConfigStore(settings.monitor_incidents_dir.parent / "auto-analysis.json")
    try:
        return store.load() is not None
    except AutoAnalysisConfigError:
        logger.exception("Could not read automatic-analysis settings while preparing email alert")
        # Keep the notification flow alive; the email will say analysis is pending.
        return True


def _safe_evidence(incident: dict[str, Any]) -> list[str]:
    evidence = incident.get("evidence")
    if not isinstance(evidence, dict):
        return []
    labels = {
        "observedAt": "Observed at",
        "metric": "Metric",
        "currentPercent": "Current",
        "thresholdPercent": "Threshold",
        "mountPoint": "Mount point",
        "unit": "Systemd unit",
        "activeState": "Active state",
        "subState": "Sub-state",
        "loadState": "Load state",
        "result": "Systemd result",
        "checkError": "Check error",
    }
    lines: list[str] = []
    for key, label in labels.items():
        value = evidence.get(key)
        if isinstance(value, (str, int, float, bool)) and value != "":
            suffix = "%" if key in {"currentPercent", "thresholdPercent"} else ""
            lines.append(f"{label}: {str(value)[:256]}{suffix}")
    return lines


def _plan_lines(plan: dict[str, Any]) -> list[str]:
    lines = [str(plan.get("diagnosis", "No deterministic diagnosis is available."))[:1000]]
    recommendations_value = plan.get("recommendations", [])
    recommendations = (
        cast(list[object], recommendations_value)
        if isinstance(recommendations_value, list)
        else []
    )
    for index, raw_item in enumerate(recommendations[:5], start=1):
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, Any], raw_item)
        title = str(item.get("title", "Review the incident"))[:300]
        risk = str(item.get("risk", "unknown"))[:32]
        approval = (
            " — requires administrator approval"
            if item.get("requiresApproval") is True
            else ""
        )
        lines.append(f"{index}. {title} (risk: {risk}){approval}")
        reason = item.get("reason")
        if isinstance(reason, str) and reason:
            lines.append(f"   Reason: {reason[:500]}")
        operator_step = item.get("operatorStep")
        if isinstance(operator_step, str) and operator_step:
            lines.append(f"   Operator step: {operator_step[:500]}")
    lines.append("No host changes were made by the monitor, AI triage worker or email worker.")
    return lines

def _build_email(
    settings: SMTPSettings,
    incident: dict[str, Any],
    plan: dict[str, Any],
    *,
    analysis_update: bool = False,
    ai_enabled: bool = True,
) -> EmailMessage:
    incident_id = str(incident.get("incidentId", "unknown"))[:64]
    title = re.sub(r"[\r\n]+", " ", str(incident.get("title", "Linux incident")))[:160]
    severity = str(incident.get("severity", "warning")).upper()[:16]
    state = str(incident.get("status", "active"))[:16]
    subject_prefix = "AI analysis ready" if analysis_update else f"{severity} incident"
    subject = f"[Linux Observatory] {subject_prefix}: {title}"

    plain: list[str] = [
        "Linux Observatory incident notification",
        "",
        f"Incident: {title}",
        f"Severity: {severity}",
        f"Status: {state}",
        f"Incident ID: {incident_id}",
        f"First seen: {str(incident.get('firstSeenAt', 'unknown'))[:64]}",
        f"Occurrences: {str(incident.get('occurrences', 1))[:16]}",
        "",
        "Monitor summary:",
        str(incident.get("summary", "No summary supplied."))[:1000],
        "",
        "Evidence:",
        *(_safe_evidence(incident) or ["No allowlisted evidence fields were recorded."]),
        "",
        "Deterministic remediation plan:",
        *_plan_lines(plan),
        "",
    ]

    auto_analysis_value = incident.get("autoAnalysis")
    auto_analysis = (
        cast(dict[str, Any], auto_analysis_value)
        if isinstance(auto_analysis_value, dict)
        else None
    )
    if auto_analysis is not None and auto_analysis.get("status") == "complete":
        analysis = auto_analysis.get("analysis")
        if isinstance(analysis, str):
            plain.extend([
                "AI automatic analysis:",
                analysis[:4000],
                "",
                f"AI provider/model: {str(auto_analysis.get('provider', 'unknown'))[:32]} / {str(auto_analysis.get('model', 'unknown'))[:128]}",
                f"Analyzed at: {str(auto_analysis.get('analyzedAt', 'unknown'))[:64]}",
                "",
            ])
    elif auto_analysis is not None and auto_analysis.get("status") == "failed":
        plain.extend([
            "AI automatic analysis:",
            "The AI provider has not completed the analysis. The deterministic plan above is available; check the dashboard for retry status.",
            "",
        ])
    elif ai_enabled:
        plain.extend([
            "AI automatic analysis:",
            "Analysis is pending. A follow-up email will be sent when the AI result is ready.",
            "",
        ])
    else:
        plain.extend([
            "AI automatic analysis is not enabled. The deterministic plan above is based on monitor evidence.",
            "",
        ])

    plain.extend([
        "Safety boundary:",
        "This email is advisory. It does not execute service starts/restarts, delete files or run shell commands.",
        "Any mutating recovery action requires explicit operator intent and root-administrator approval.",
    ])
    body = "\n".join(plain)[:_MAX_EMAIL_TEXT_CHARS]

    rows = "".join(
        f"<li>{html.escape(line)}</li>" for line in _safe_evidence(incident)
    ) or "<li>No allowlisted evidence fields were recorded.</li>"
    recommendations_value = plan.get("recommendations", [])
    recommendations = (
        cast(list[object], recommendations_value)
        if isinstance(recommendations_value, list)
        else []
    )
    recommendation_html = ""
    for raw_item in recommendations[:5]:
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, Any], raw_item)
        title_text = html.escape(str(item.get("title", "Review the incident"))[:300])
        reason = html.escape(str(item.get("reason", ""))[:500])
        approval = (
            "<strong>Administrator approval required.</strong>"
            if item.get("requiresApproval") is True
            else "Read-only verification."
        )
        recommendation_html += f"<li><strong>{title_text}</strong><br>{reason}<br>{approval}</li>"
    if not recommendation_html:
        recommendation_html = "<li>No specific recovery action is available.</li>"

    ai_html = ""
    if auto_analysis is not None and auto_analysis.get("status") == "complete":
        answer = auto_analysis.get("analysis")
        if isinstance(answer, str):
            ai_html = (
                "<h2>AI automatic analysis</h2><pre style='white-space:pre-wrap'>"
                + html.escape(answer[:4000])
                + "</pre>"
            )
    elif ai_enabled:
        ai_html = (
            "<h2>AI automatic analysis</h2><p>Analysis is pending or unavailable. "
            "A follow-up email will be sent when the result is ready.</p>"
        )
    else:
        ai_html = "<h2>AI automatic analysis</h2><p>Automatic AI analysis is not enabled.</p>"

    html_body = f"""<!doctype html>
<html><body style="font-family:Arial,sans-serif;color:#172033;line-height:1.5">
<h1>Linux Observatory</h1>
<p><strong>{html.escape(severity)}</strong> · {html.escape(state)}</p>
<h2>{html.escape(title)}</h2>
<p>{html.escape(str(incident.get("summary", ""))[:1000])}</p>
<p><strong>Incident ID:</strong> {html.escape(incident_id)}<br>
<strong>First seen:</strong> {html.escape(str(incident.get("firstSeenAt", "unknown"))[:64])}<br>
<strong>Occurrences:</strong> {html.escape(str(incident.get("occurrences", 1))[:16])}</p>
<h2>Evidence</h2><ul>{rows}</ul>
<h2>Deterministic remediation plan</h2>
<p>{html.escape(str(plan.get("diagnosis", ""))[:1000])}</p>
<ol>{recommendation_html}</ol>
{ai_html}
<hr>
<p><strong>Safety:</strong> This email is advisory. It does not execute service starts/restarts,
delete files or run shell commands. Mutating recovery requires explicit operator intent and
root-administrator approval.</p>
</body></html>"""

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.sender
    message["To"] = ", ".join(settings.recipients)
    message.set_content(body)
    message.add_alternative(html_body, subtype="html")
    return message


def _send_email(settings: SMTPSettings, message: EmailMessage) -> None:
    with smtplib.SMTP(settings.host, settings.port, timeout=settings.timeout_seconds) as client:
        client.ehlo()
        if settings.starttls:
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
        client.login(settings.username, settings.password)
        refused = client.send_message(message)
        if refused:
            raise RuntimeError(f"SMTP refused {len(refused)} recipient(s).")


def _safe_delivery_error(exc: Exception, settings: SMTPSettings) -> str:
    """Keep SMTP diagnostics useful without ever persisting credentials."""
    message = f"{type(exc).__name__}: {exc}"
    for secret in (settings.username, settings.password):
        if secret:
            message = message.replace(secret, "[redacted]")
    return re.sub(r"\s+", " ", message).strip()[:240]


def _retry_at(attempts: int, now: int) -> int:
    if attempts >= _MAX_DELIVERY_ATTEMPTS:
        return 0
    return now + _RETRY_DELAYS_SECONDS[min(attempts - 1, len(_RETRY_DELAYS_SECONDS) - 1)]


def process_email_notifications_once(
    settings: Settings,
    store: IncidentStore,
    smtp_settings: SMTPSettings,
    *,
    now: int | None = None,
) -> None:
    """Send due incident alerts and, when needed, a follow-up with completed AI analysis."""
    timestamp = int(time.time()) if now is None else now
    ai_enabled = _automatic_analysis_enabled(settings)
    incidents_value = store.list_incidents(status="all", limit=50)["incidents"]
    incidents = cast(list[dict[str, Any]], incidents_value)

    for incident in incidents:
        incident_id = incident.get("incidentId")
        if not isinstance(incident_id, str):
            continue
        raw_state = incident.get("emailNotification")
        state: dict[str, Any] | None = (
            cast(dict[str, Any], raw_state).copy()
            if isinstance(raw_state, dict)
            else None
        )

        # Do not backfill emails for old resolved incidents when SMTP is enabled.
        if state is None:
            if incident.get("status") != "active":
                continue
            analysis_value = incident.get("autoAnalysis")
            analysis_ready = (
                isinstance(analysis_value, dict)
                and cast(dict[str, Any], analysis_value).get("status") == "complete"
            )
            state = {
                "alertStatus": "pending",
                "alertAttempts": 0,
                "alertRetryAt": 0,
                "alertSentAt": None,
                "alertLastError": None,
                "analysisStatus": "not_needed" if (not ai_enabled or analysis_ready) else "waiting",
                "analysisAttempts": 0,
                "analysisRetryAt": 0,
                "analysisSentAt": None,
                "analysisLastError": None,
            }
            store.update_email_notification(incident_id, state)

        alert_status = state.get("alertStatus")
        alert_attempts = state.get("alertAttempts", 0)
        alert_retry_at = state.get("alertRetryAt", 0)
        if (
            alert_status in {"pending", "failed"}
            and type(alert_attempts) is int
            and alert_attempts < _MAX_DELIVERY_ATTEMPTS
            and type(alert_retry_at) is int
            and alert_retry_at <= timestamp
        ):
            attempts = alert_attempts + 1
            state["alertStatus"] = "pending"
            state["alertAttempts"] = attempts
            store.update_email_notification(incident_id, state)
            try:
                plan = build_remediation_plan(
                    incident,
                    allowed_restart_units=settings.allowed_restart_units,
                    allowed_start_units=settings.allowed_start_units,
                    allowed_log_cleanup_dirs=settings.allowed_log_cleanup_dirs,
                    log_cleanup_min_age_days=settings.log_cleanup_min_age_days,
                )
                analysis_value = incident.get("autoAnalysis")
                included = (
                    isinstance(analysis_value, dict)
                    and cast(dict[str, Any], analysis_value).get("status") == "complete"
                )
                message = _build_email(
                    smtp_settings, incident, plan, ai_enabled=ai_enabled
                )
                _send_email(smtp_settings, message)
                state["alertStatus"] = "sent"
                state["alertSentAt"] = datetime.now(UTC).isoformat(timespec="seconds")
                state["alertRetryAt"] = 0
                state["alertLastError"] = None
                if included:
                    state["analysisStatus"] = "not_needed"
                logger.info("Sent incident email alert for incident %s", incident_id)
            except Exception as exc:
                state["alertStatus"] = "failed"
                state["alertRetryAt"] = _retry_at(attempts, timestamp)
                state["alertLastError"] = _safe_delivery_error(exc, smtp_settings)
                logger.warning(
                    "Incident email alert failed for incident %s: %s",
                    incident_id,
                    state["alertLastError"],
                )
            store.update_email_notification(incident_id, state)
            # Limit each worker cycle to one SMTP attempt. This prevents a backlog
            # of active incidents from bursting into providers such as Mailtrap.
            return

        # The first alert is immediate. If AI is still running, send one separate
        # update when it completes (or reports terminal failure after bounded retries).
        if state.get("alertStatus") != "sent" or state.get("analysisStatus") not in {"waiting", "pending", "failed"}:
            continue
        analysis_value = incident.get("autoAnalysis")
        analysis = (
            cast(dict[str, Any], analysis_value)
            if isinstance(analysis_value, dict)
            else None
        )
        analysis_complete = analysis is not None and analysis.get("status") == "complete"
        analysis_terminal_failure = (
            analysis is not None
            and analysis.get("status") == "failed"
            and analysis.get("attempts") == 3
            and analysis.get("retryAt", 0) == 0
        )
        if not analysis_complete and not analysis_terminal_failure:
            continue

        analysis_status = state.get("analysisStatus")
        analysis_attempts = state.get("analysisAttempts", 0)
        analysis_retry_at = state.get("analysisRetryAt", 0)
        if (
            analysis_status in {"waiting", "pending", "failed"}
            and type(analysis_attempts) is int
            and analysis_attempts < _MAX_DELIVERY_ATTEMPTS
            and type(analysis_retry_at) is int
            and analysis_retry_at <= timestamp
        ):
            attempts = analysis_attempts + 1
            state["analysisStatus"] = "pending"
            state["analysisAttempts"] = attempts
            store.update_email_notification(incident_id, state)
            try:
                plan = build_remediation_plan(
                    incident,
                    allowed_restart_units=settings.allowed_restart_units,
                    allowed_start_units=settings.allowed_start_units,
                    allowed_log_cleanup_dirs=settings.allowed_log_cleanup_dirs,
                    log_cleanup_min_age_days=settings.log_cleanup_min_age_days,
                )
                message = _build_email(
                    smtp_settings,
                    incident,
                    plan,
                    analysis_update=True,
                    ai_enabled=ai_enabled,
                )
                _send_email(smtp_settings, message)
                state["analysisStatus"] = "sent"
                state["analysisSentAt"] = datetime.now(UTC).isoformat(timespec="seconds")
                state["analysisRetryAt"] = 0
                state["analysisLastError"] = None
                logger.info("Sent AI-analysis email update for incident %s", incident_id)
            except Exception as exc:
                state["analysisStatus"] = "failed"
                state["analysisRetryAt"] = _retry_at(attempts, timestamp)
                state["analysisLastError"] = _safe_delivery_error(exc, smtp_settings)
                logger.warning(
                    "AI-analysis email update failed for incident %s: %s",
                    incident_id,
                    state["analysisLastError"],
                )
            store.update_email_notification(incident_id, state)
            # Follow-up messages are subject to the same per-cycle delivery limit.
            return


async def email_notification_loop(settings: Settings, store: IncidentStore) -> None:
    """Run email delivery independently from monitoring and AI inference."""
    if not settings.monitor_enabled:
        logger.info("Email notification worker is idle because monitoring is disabled")
        return
    try:
        smtp_settings = SMTPSettings.from_env()
    except EmailConfigurationError as exc:
        logger.error("Email notification worker is not configured: %s", exc)
        return
    if smtp_settings is None:
        logger.info("Email notifications are disabled")
        return

    logger.info(
        "Email notification worker started (smtp_host=%s, smtp_port=%s)",
        smtp_settings.host,
        smtp_settings.port,
    )
    interval = max(10, min(settings.monitor_interval_seconds, 30))
    while True:
        try:
            await asyncio.to_thread(
                process_email_notifications_once, settings, store, smtp_settings
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Email notification cycle failed")
        await asyncio.sleep(interval)
