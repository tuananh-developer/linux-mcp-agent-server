from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from linux_mcp_agent import autonomous_analysis
from linux_mcp_agent.autonomous_analysis import analyze_one_pending_incident
from linux_mcp_agent.autonomous_config import AutoAnalysisConfigError, AutoAnalysisConfigStore
from linux_mcp_agent.config import Settings
from linux_mcp_agent.credential_vault import CredentialVault
from linux_mcp_agent.incident_monitor import IncidentStore
from linux_mcp_agent.provider_gateway import ProviderGateway


def test_automatic_analysis_config_accepts_groq(tmp_path: Path) -> None:
    store = AutoAnalysisConfigStore(tmp_path / "state" / "auto-analysis.json")
    enabled = store.enable("keycloak-subject", "groq", "openai/gpt-oss-20b")
    assert enabled["enabled"] is True
    assert enabled["provider"] == "groq"
    assert enabled["model"] == "openai/gpt-oss-20b"


def test_automatic_analysis_config_is_private_and_contains_no_api_key(tmp_path: Path) -> None:
    path = tmp_path / "state" / "auto-analysis.json"
    store = AutoAnalysisConfigStore(path)

    enabled = store.enable("keycloak-subject", "openrouter", "openrouter/free")
    assert enabled["enabled"] is True
    assert store.load() == enabled
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    raw = path.read_text(encoding="utf-8")
    assert "api_key" not in raw
    assert "secret" not in raw

    with pytest.raises(AutoAnalysisConfigError, match="another Keycloak account"):
        store.enable("another-subject", "openrouter", "openrouter/free")
    with pytest.raises(AutoAnalysisConfigError, match="Only the Keycloak account"):
        store.disable("another-subject")
    assert store.disable("keycloak-subject") is True
    assert store.load() is None


@pytest.mark.asyncio
async def test_background_worker_analyzes_new_incident_without_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": "The explicitly monitored service is inactive.",
        "evidence": {
            "unit": "demo.service",
            "activeState": "inactive",
            "observedAt": "2026-12-21T10:00:00Z",
        },
    }])
    incident_id = str(created[0]["incidentId"])
    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")

    class FakeVault:
        def get(self, subject: str, provider: str) -> dict[str, str]:
            assert subject == "subject-a"
            assert provider == "openrouter"
            return {"api_key": "not-persisted-test-key"}

    monkeypatch.setattr(
        CredentialVault,
        "from_environment",
        cast(Any, classmethod(lambda _cls: FakeVault())),
    )
    observed: dict[str, Any] = {}

    async def fake_chat(
        self: ProviderGateway,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        observed["api_key"] = self.settings.api_key
        observed["tools"] = tools
        observed["prompts"] = [*observed.get("prompts", []), messages[0]["content"]]
        call_count = len(observed["prompts"])
        if call_count == 1:
            return {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [],
                }
            }
        return {
            "message": {
                "role": "assistant",
                "content": "Service demo.service đang inactive. Cần admin xem xét khởi động.\n\n```bash\n/usr/bin/systemctl is-active demo.service\n```",
                "tool_calls": [],
            }
        }

    monkeypatch.setattr(ProviderGateway, "chat", fake_chat)
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=("demo.service",),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )

    assert await analyze_one_pending_incident(settings, incidents, automation) is True
    record = incidents.get_incident(incident_id)
    assert record["autoAnalysis"]["status"] == "complete"
    assert "inactive" in record["autoAnalysis"]["analysis"]
    assert record["autoAnalysis"]["proposedScript"] == "/usr/bin/systemctl is-active demo.service"
    assert record["autoAnalysis"]["proposalKind"] == "ai"
    assert observed["api_key"] == "not-persisted-test-key"
    assert observed["tools"] == []
    assert len(observed["prompts"]) == 2
    assert "previous completion contained no visible assistant text" in observed["prompts"][1]
    assert "demo.service" in observed["prompts"][1]
    assert "not-persisted-test-key" not in observed["prompts"][1]
    assert "read_allowed_log" not in observed["prompts"][1]

    assert await analyze_one_pending_incident(settings, incidents, automation) is False


@pytest.mark.parametrize(
    "invalid_message",
    cast(
        list[dict[str, Any]],
        [
            {
                "content": "",
                "tool_calls": [{"function": {"name": "request_service_restart", "arguments": {}}}],
            },
            {
                "content": "Tôi sẽ gọi công cụ. <tool_call>get_active_incidents</tool_call>",
                "tool_calls": [],
            },
            {
                "content": "",
                "tool_calls": [],
            },
        ],
    ),
    ids=["structured-tool-call", "textual-tool-call-markup", "empty-after-retry"],
)
@pytest.mark.asyncio
async def test_failed_background_analysis_is_bounded_and_retried_later(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    invalid_message: dict[str, Any],
) -> None:
    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "threshold:cpu:",
        "severity": "warning",
        "category": "cpu_threshold",
        "title": "CPU above threshold",
        "summary": "Configured CPU threshold exceeded.",
        "evidence": {"metric": "cpu", "currentPercent": 95, "thresholdPercent": 85},
    }])
    incident_id = str(created[0]["incidentId"])
    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")

    class FakeVault:
        def get(self, _subject: str, _provider: str) -> dict[str, str]:
            return {"api_key": "fake-key"}

    monkeypatch.setattr(
        CredentialVault,
        "from_environment",
        cast(Any, classmethod(lambda _cls: FakeVault())),
    )

    async def invalid_tool_call(
        _self: ProviderGateway,
        _messages: list[dict[str, Any]],
        _tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "message": {
                "role": "assistant",
                **invalid_message,
            }
        }

    monkeypatch.setattr(ProviderGateway, "chat", invalid_tool_call)
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=(),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )

    assert await analyze_one_pending_incident(settings, incidents, automation) is True
    result = incidents.get_incident(incident_id)["autoAnalysis"]
    assert result["status"] == "failed"
    assert result["attempts"] == 1
    assert result["retryAt"] > 0
    assert await analyze_one_pending_incident(settings, incidents, automation) is False


def test_auto_analysis_file_rejects_invalid_model_identifier(tmp_path: Path) -> None:
    store = AutoAnalysisConfigStore(tmp_path / "state" / "auto-analysis.json")
    with pytest.raises(AutoAnalysisConfigError, match="model is invalid"):
        store.enable("subject", "openai", "bad model id")


@pytest.mark.asyncio
async def test_completed_incident_without_script_is_reanalyzed_with_read_only_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": "The explicitly monitored service is inactive.",
        "evidence": {
            "unit": "demo.service",
            "activeState": "inactive",
            "observedAt": "2026-12-21T10:00:00Z",
        },
    }])
    incident_id = str(created[0]["incidentId"])
    incidents.update_auto_analysis(incident_id, {
        "status": "complete",
        "provider": "openrouter",
        "model": "openrouter/free",
        "analysis": "The service is inactive; root cause is not yet known.",
        "analyzedAt": "2026-12-21T10:01:00Z",
        "attempts": 1,
    })

    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")

    class FakeVault:
        def get(self, _subject: str, _provider: str) -> dict[str, str]:
            return {"api_key": "fake-key"}

    monkeypatch.setattr(
        CredentialVault,
        "from_environment",
        cast(Any, classmethod(lambda _cls: FakeVault())),
    )

    async def no_command_response(
        _self: ProviderGateway,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        assert tools == []
        assert "MUST finish with exactly one fenced bash block" in messages[0]["content"]
        return {
            "message": {
                "role": "assistant",
                "content": "Chưa đủ bằng chứng để kết luận nguyên nhân. Cần xem trạng thái và journal.",
                "tool_calls": [],
            }
        }

    monkeypatch.setattr(ProviderGateway, "chat", no_command_response)
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=("demo.service",),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )

    assert await analyze_one_pending_incident(settings, incidents, automation) is True
    result = incidents.get_incident(incident_id)["autoAnalysis"]
    assert result["status"] == "complete"
    assert result["attempts"] == 2
    assert result["proposalKind"] == "diagnostic"
    assert result["proposedScript"] == (
        "systemctl status --no-pager --full demo.service; "
        "journalctl --no-pager -n 80 -u demo.service"
    )
    assert "command chẩn đoán chỉ đọc" in result["analysis"]


@pytest.mark.asyncio
async def test_failed_approved_command_generates_next_proposal_without_executing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from linux_mcp_agent.autonomous_analysis import analyze_remediation_execution

    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": "The explicitly monitored service is inactive.",
        "evidence": {"unit": "demo.service", "activeState": "inactive"},
    }])
    incident_id = str(created[0]["incidentId"])
    incidents.update_auto_analysis(incident_id, {
        "status": "complete",
        "provider": "openrouter",
        "model": "openrouter/free",
        "analysis": "The service is unavailable.",
        "analyzedAt": "2026-12-21T10:01:00Z",
        "attempts": 1,
        "proposedScript": "systemctl start demo.service",
        "proposalKind": "ai",
    })
    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")

    class FakeVault:
        def get(self, _subject: str, _provider: str) -> dict[str, str]:
            return {"api_key": "fake-key"}

    monkeypatch.setattr(
        CredentialVault,
        "from_environment",
        cast(Any, classmethod(lambda _cls: FakeVault())),
    )
    observed: dict[str, Any] = {}

    async def fake_chat(
        _self: ProviderGateway,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        observed["prompt"] = messages[0]["content"]
        observed["tools"] = tools
        return {
            "message": {
                "role": "assistant",
                "content": (
                    "Lệnh start thất bại vì service unit cần được kiểm tra. "
                    "Bước tiếp theo thu thập trạng thái chi tiết.\n"
                    + chr(96) * 3 + "bash\n"
                    + "systemctl status --no-pager --full demo.service; "
                    + "journalctl --no-pager -n 50 -u demo.service\n"
                    + chr(96) * 3
                ),
                "tool_calls": [],
            }
        }

    monkeypatch.setattr(ProviderGateway, "chat", fake_chat)
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=("demo.service",),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )
    sanitized = autonomous_analysis.sanitize_execution_output(
        "api_key=sk-12345678901234567890 Bearer abcdefghijklmnopqrstuvwxyz123456"
    )
    assert "sk-12345678901234567890" not in sanitized
    assert "abcdefghijklmnopqrstuvwxyz123456" not in sanitized

    result = await analyze_remediation_execution(
        settings,
        incidents,
        incident_id,
        {
            "requestId": "a" * 32,
            "status": "failed",
            "exitCode": 5,
            "stdout": "",
            "stderr": "Failed to start demo.service: bad unit config",
        },
        automation,
    )

    assert result["status"] == "proposal_ready"
    assert result["remediationIteration"] == 1
    assert result["proposedScript"].startswith("systemctl status")
    assert observed["tools"] == []
    assert "Failed to start demo.service" in observed["prompt"]
    assert "Do not use sudo" in observed["prompt"]
    saved = incidents.get_incident(incident_id)["autoAnalysis"]
    assert saved["lastExecutionRequestId"] == "a" * 32
    assert saved["lastExecutionStatus"] == "failed"
    assert saved["lastExecutedScript"] == "systemctl start demo.service"
    assert saved["followupStatus"] == "ready"
    assert saved["remediationIteration"] == 1
    assert saved["proposedScript"] == result["proposedScript"]


@pytest.mark.asyncio
async def test_malformed_followup_retries_and_can_be_reanalyzed_without_rerun(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from linux_mcp_agent.autonomous_analysis import analyze_remediation_execution

    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": "The explicitly monitored service is inactive.",
        "evidence": {"unit": "demo.service", "activeState": "inactive"},
    }])
    incident_id = str(created[0]["incidentId"])
    old_script = "systemctl start demo.service"
    incidents.update_auto_analysis(incident_id, {
        "status": "complete",
        "provider": "openrouter",
        "model": "openrouter/free",
        "analysis": "The service is unavailable.",
        "analyzedAt": "2026-12-21T10:01:00Z",
        "attempts": 1,
        "proposedScript": old_script,
        "proposalKind": "ai",
    })
    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")

    class FakeVault:
        def get(self, _subject: str, _provider: str) -> dict[str, str]:
            return {"api_key": "fake-key"}

    monkeypatch.setattr(
        CredentialVault,
        "from_environment",
        cast(Any, classmethod(lambda _cls: FakeVault())),
    )

    observed: dict[str, Any] = {"prompts": []}

    async def malformed_chat(
        _self: ProviderGateway,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        assert tools == []
        observed["prompts"].append(messages[0]["content"])
        return {
            "message": {
                "role": "assistant",
                "content": "The service still appears to be unavailable. I need more information.",
                "tool_calls": [],
            }
        }

    monkeypatch.setattr(ProviderGateway, "chat", malformed_chat)
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=("demo.service",),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        await analyze_remediation_execution(
            settings,
            incidents,
            incident_id,
            {
                "requestId": "b" * 32,
                "status": "failed",
                "exitCode": 5,
                "stdout": "",
                "stderr": "service still failed",
            },
            automation,
        )

    saved = incidents.get_incident(incident_id)["autoAnalysis"]
    assert saved["proposedScript"] == old_script
    assert saved["lastExecutedScript"] == old_script
    assert saved["lastExecutionRequestId"] == "b" * 32
    assert saved["followupStatus"] == "failed"
    assert saved["followupAttempts"] == 3
    assert "one JSON object" in saved["followupError"]
    assert saved["lastExecutionResult"]["stderr"] == "service still failed"

    # Simulate an incident persisted by the previous release, which only kept
    # the compact execution summary instead of separate stdout/stderr fields.
    legacy_saved = dict(saved)
    legacy_saved.pop("lastExecutionResult")
    legacy_saved["lastExecutionSummary"] = (
        "status=failed; exitCode=5; stdout=; stderr=service still failed"
    )
    incidents.update_auto_analysis(incident_id, legacy_saved)

    assert len(observed["prompts"]) == 3
    assert all("service still failed" in prompt for prompt in observed["prompts"])
    assert "previous response was rejected" in observed["prompts"][1].lower()

    async def recovered_chat(
        _self: ProviderGateway,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        assert tools == []
        observed["retry_prompt"] = messages[0]["content"]
        return {
            "message": {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "analysis": "stderr xác nhận service vẫn lỗi; cần kiểm tra unit và journal.",
                        "script": "systemctl status --no-pager --full demo.service",
                    }
                ),
                "tool_calls": [],
            }
        }

    monkeypatch.setattr(ProviderGateway, "chat", recovered_chat)
    retried = await analyze_remediation_execution(
        settings,
        incidents,
        incident_id,
        {"requestId": "b" * 32},
        automation,
        retry_failed=True,
    )
    assert retried["status"] == "proposal_ready"
    assert retried["generationAttempts"] == 1
    assert retried["remediationIteration"] == 1
    assert "service still failed" in observed["retry_prompt"]
    saved_after_retry = incidents.get_incident(incident_id)["autoAnalysis"]
    assert saved_after_retry["followupStatus"] == "ready"
    assert saved_after_retry["proposedScript"] == "systemctl status --no-pager --full demo.service"
    assert saved_after_retry["lastExecutionRequestId"] == "b" * 32
    assert saved_after_retry["lastExecutedScript"] == old_script
    assert "service still failed" in saved_after_retry["lastExecutionResult"]["legacySummary"]


@pytest.mark.asyncio
async def test_failed_followup_retry_cannot_exceed_six_remediation_rounds(
    tmp_path: Path,
) -> None:
    from linux_mcp_agent.autonomous_analysis import analyze_remediation_execution

    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": "The explicitly monitored service is inactive.",
        "evidence": {"unit": "demo.service", "activeState": "inactive"},
    }])
    incident_id = str(created[0]["incidentId"])
    old_script = "systemctl start demo.service"
    request_id = "c" * 32
    incidents.update_auto_analysis(incident_id, {
        "status": "complete",
        "provider": "openrouter",
        "model": "openrouter/free",
        "analysis": "The service is unavailable.",
        "analyzedAt": "2026-12-21T10:01:00Z",
        "attempts": 1,
        "proposedScript": old_script,
        "proposalKind": "ai",
        "remediationIteration": 6,
        "lastExecutionRequestId": request_id,
        "lastExecutedScript": old_script,
        "lastExecutionResult": {
            "status": "failed",
            "exitCode": 5,
            "stdout": "",
            "stderr": "service still failed",
        },
        "followupStatus": "failed",
    })
    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=("demo.service",),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )

    with pytest.raises(ValueError, match="proposal limit"):
        await analyze_remediation_execution(
            settings,
            incidents,
            incident_id,
            {"requestId": request_id},
            automation,
            retry_failed=True,
        )

    saved = incidents.get_incident(incident_id)["autoAnalysis"]
    assert saved["followupStatus"] == "failed"
    assert saved["lastExecutedScript"] == old_script
    assert saved["lastExecutionRequestId"] == request_id


@pytest.mark.asyncio
async def test_followup_provider_failure_keeps_execution_consumed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from linux_mcp_agent.autonomous_analysis import analyze_remediation_execution

    incidents = IncidentStore(tmp_path / "monitor" / "incidents")
    created = incidents.reconcile([{
        "fingerprint": "service:demo.service",
        "severity": "critical",
        "category": "service_unavailable",
        "title": "Demo service unavailable",
        "summary": "The explicitly monitored service is inactive.",
        "evidence": {"unit": "demo.service", "activeState": "inactive"},
    }])
    incident_id = str(created[0]["incidentId"])
    old_script = "systemctl start demo.service"
    incidents.update_auto_analysis(incident_id, {
        "status": "complete",
        "provider": "openrouter",
        "model": "openrouter/free",
        "analysis": "The service is unavailable.",
        "analyzedAt": "2026-12-21T10:01:00Z",
        "attempts": 1,
        "proposedScript": old_script,
        "proposalKind": "ai",
    })
    automation = AutoAnalysisConfigStore(tmp_path / "monitor" / "auto-analysis.json")
    automation.enable("subject-a", "openrouter", "openrouter/free")

    class FakeVault:
        def get(self, _subject: str, _provider: str) -> dict[str, str]:
            return {"api_key": "fake-key"}

    monkeypatch.setattr(
        CredentialVault,
        "from_environment",
        cast(Any, classmethod(lambda _cls: FakeVault())),
    )

    async def broken_chat(
        _self: ProviderGateway,
        _messages: list[dict[str, Any]],
        _tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        raise RuntimeError("provider temporarily unavailable")

    monkeypatch.setattr(ProviderGateway, "chat", broken_chat)
    settings = cast(
        Settings,
        SimpleNamespace(
            allowed_restart_units=(),
            allowed_start_units=("demo.service",),
            allowed_log_cleanup_dirs=(),
            log_cleanup_min_age_days=30,
        ),
    )

    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        await analyze_remediation_execution(
            settings,
            incidents,
            incident_id,
            {
                "requestId": "d" * 32,
                "status": "failed",
                "exitCode": 5,
                "stdout": "",
                "stderr": "service still failed",
            },
            automation,
        )

    saved = incidents.get_incident(incident_id)["autoAnalysis"]
    assert saved["proposedScript"] == old_script
    assert saved["lastExecutedScript"] == old_script
    assert saved["lastExecutionRequestId"] == "d" * 32
    assert saved["lastExecutionResult"]["stderr"] == "service still failed"
    assert saved["followupStatus"] == "failed"
    assert saved["followupAttempts"] == 1
    assert "temporarily unavailable" in saved["followupError"]

