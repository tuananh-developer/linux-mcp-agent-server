from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.server.auth.provider import AccessToken
from starlette.routing import Mount, Route

from linux_mcp_agent.config import Settings
from linux_mcp_agent.diagnostics import NotAllowedError
from linux_mcp_agent.incident_monitor import IncidentStore
from linux_mcp_agent.server import build_asgi_app, build_mcp_server


@pytest.mark.asyncio
async def test_server_registers_the_required_mcp_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "disabled")
    settings = Settings.from_env()
    server = build_mcp_server(settings)

    tools = await server.list_tools()
    resources = await server.list_resources()
    prompts = await server.list_prompts()

    assert {tool.name for tool in tools} == {
        "get_system_metrics",
        "get_disk_usage",
        "list_processes",
        "read_allowed_log",
        "analyze_ssh_logs",
        "search_allowed_logs",
        "get_network_stats",
        "get_service_status",
        "check_port",
        "get_system_alerts",
        "request_service_restart",
        "request_service_start",
        "preview_rotated_log_cleanup",
        "request_log_cleanup",
        "get_active_incidents",
        "plan_incident_remediation",
        "request_shell_remediation",
    }
    assert [str(resource.uri) for resource in resources] == ["linux://system/summary"]
    assert [prompt.name for prompt in prompts] == ["health_check"]


@pytest.mark.asyncio
async def test_official_mcp_client_discovers_and_invokes_server_capabilities(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("MONITOR_INCIDENTS_DIR", str(tmp_path / "incidents"))
    monkeypatch.setenv("ALLOWED_SYSTEMD_UNITS", "ssh.service")
    settings = Settings.from_env()

    def fake_service_status(
        unit: str, allowed_units: tuple[str, ...], *_args: Any
    ) -> dict[str, object]:
        if unit not in allowed_units:
            raise NotAllowedError("The requested systemd unit is not allowlisted")
        return {"unit": unit, "activeState": "active", "status": "ok"}

    monkeypatch.setattr("linux_mcp_agent.server.get_service_status", fake_service_status)

    def fake_ssh_log(alias: str, lines: int, **_kwargs: Any) -> dict[str, Any]:
        assert alias == "ssh"
        assert lines == 5
        return {
            "status": "ok",
            "sourceType": "systemd-journal",
            "unit": "ssh.service",
            "linesReturned": 1,
            "truncated": False,
            "content": [{
                "timestamp": "2026-12-23T08:00:00+00:00",
                "priority": 4,
                "message": "Failed password for root from 192.0.2.55 port 22 ssh2",
            }],
        }

    monkeypatch.setattr("linux_mcp_agent.server.read_allowed_log", fake_ssh_log)

    def fake_search_logs(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "sourcesSearched": ["ssh"],
            "sourceSummaries": [{"alias": "ssh", "sourceType": "systemd-journal", "entriesRead": 1, "matches": 1, "truncated": False}],
            "query": "failed",
            "matchesReturned": 1,
            "matches": [{"alias": "ssh", "message": "Failed password for root"}],
            "errors": [],
            "truncated": False,
            "status": "ok",
        }

    monkeypatch.setattr("linux_mcp_agent.server.search_allowed_logs", fake_search_logs)
    server = build_mcp_server(settings)

    # Client(server) uses the SDK's in-process MCP transport. The deployed
    # Streamable HTTP endpoint is verified separately on the acceptance host.
    async with Client(server) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()
        prompts = await client.list_prompts()

        assert {tool.name for tool in tools.tools} == {
            "get_system_metrics",
            "get_disk_usage",
            "list_processes",
            "read_allowed_log",
        "analyze_ssh_logs",
        "search_allowed_logs",
            "get_network_stats",
            "get_service_status",
            "check_port",
            "get_system_alerts",
            "request_service_restart",
            "request_service_start",
            "preview_rotated_log_cleanup",
            "request_log_cleanup",
            "get_active_incidents",
            "plan_incident_remediation",
            "request_shell_remediation",
        }
        assert [str(resource.uri) for resource in resources.resources] == [
            "linux://system/summary"
        ]
        assert [prompt.name for prompt in prompts.prompts] == ["health_check"]

        metrics = await client.call_tool("get_system_metrics")
        assert metrics.is_error is not True
        assert metrics.content

        tool_calls: list[tuple[str, dict[str, Any]]] = [
            ("get_network_stats", {}),
            ("get_service_status", {"unit": "ssh.service"}),
            ("check_port", {"port": 1}),
            ("get_system_alerts", {}),
            ("analyze_ssh_logs", {"lines": 5}),
            ("search_allowed_logs", {"query": "failed", "lines_per_source": 5}),
        ]
        for name, arguments in tool_calls:
            result = await client.call_tool(name, arguments)
            assert result.is_error is not True, name
            assert result.content, name

        denied_service = await client.call_tool(
            "get_service_status", {"unit": "not-allowlisted.service"}
        )
        assert denied_service.is_error is not True
        denied_service_text = " ".join(
            str(getattr(item, "text", "")) for item in denied_service.content
        )
        assert "not_allowlisted" in denied_service_text

        incident = IncidentStore(settings.monitor_incidents_dir).reconcile(
            [
                {
                    "fingerprint": "threshold:cpu:",
                    "severity": "warning",
                    "category": "cpu_threshold",
                    "title": "CPU threshold exceeded",
                    "summary": "CPU usage is above its configured warning threshold.",
                    "evidence": {
                        "metric": "cpu",
                        "currentPercent": 91,
                        "thresholdPercent": 85,
                        "observedAt": "2026-12-20T08:00:00Z",
                    },
                }
            ]
        )[0]
        incidents = await client.call_tool(
            "get_active_incidents", {"status": "active", "limit": 10}
        )
        assert incidents.is_error is not True
        assert incidents.content
        plan = await client.call_tool(
            "plan_incident_remediation", {"incident_id": incident["incidentId"]}
        )
        assert plan.is_error is not True
        assert plan.content
        plan_text = " ".join(
            str(getattr(item, "text", "")) for item in plan.content
        )
        assert "plan_only" in plan_text

        # Proposal calls are discoverable but fail closed until an administrator configures policy.
        proposal = await client.call_tool(
            "request_service_restart",
            {
                "unit": "linux-mcp-agent-recovery-demo.service",
                "reason": "The local recovery demo is not responding.",
            },
        )
        assert proposal.is_error is True

        start_proposal = await client.call_tool(
            "request_service_start",
            {
                "unit": "linux-mcp-agent-recovery-demo.service",
                "reason": "The approved recovery demo should be started.",
            },
        )
        assert start_proposal.is_error is True

        cleanup_preview = await client.call_tool(
            "preview_rotated_log_cleanup",
            {"directory": "/var/log/demo-app", "older_than_days": 30},
        )
        assert cleanup_preview.is_error is True

        cleanup_proposal = await client.call_tool(
            "request_log_cleanup",
            {
                "directory": "/var/log/demo-app",
                "older_than_days": 30,
                "reason": "Remove old rotated logs after explicit review.",
            },
        )
        assert cleanup_proposal.is_error is True

        summary = await client.read_resource("linux://system/summary")
        assert len(summary.contents) == 1
        summary_text = getattr(summary.contents[0], "text", None)
        assert isinstance(summary_text, str)
        summary_payload = json.loads(summary_text)
        assert "operatingSystem" in summary_payload
        assert "cpuUsagePercent" in summary_payload
        assert "network" in summary_payload

        prompt = await client.get_prompt("health_check", {"focus": "overview"})
        assert len(prompt.messages) == 1
        prompt_text = getattr(prompt.messages[0].content, "text", None)
        assert isinstance(prompt_text, str)
        assert "read-only" in prompt_text

        connectivity_prompt = await client.get_prompt(
            "health_check", {"focus": "connectivity"}
        )
        connectivity_text = getattr(connectivity_prompt.messages[0].content, "text", None)
        assert isinstance(connectivity_text, str)
        assert "127.0.0.1" in connectivity_text


@pytest.mark.asyncio
async def test_read_allowed_log_enforces_logs_scope_before_executing_journalctl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "keycloak")
    monkeypatch.setenv("MCP_INTROSPECTION_CLIENT_ID", "linux-mcp-resource-server")
    monkeypatch.setenv("MCP_INTROSPECTION_CLIENT_SECRET", "test-secret")
    settings = Settings.from_env()

    invoked = False

    def fake_read_allowed_log(*_args: Any, **_kwargs: Any) -> dict[str, object]:
        nonlocal invoked
        invoked = True
        return {"logName": "ssh", "linesReturned": 0, "content": [], "status": "ok"}

    monkeypatch.setattr("linux_mcp_agent.server.read_allowed_log", fake_read_allowed_log)
    monkeypatch.setattr("linux_mcp_agent.server.search_allowed_logs", fake_read_allowed_log)

    # Token has mcp.read only, missing mcp.logs.read:
    monkeypatch.setattr(
        "linux_mcp_agent.server.get_access_token",
        lambda: AccessToken(
            token="test-token",
            client_id="linux-mcp-agent-client",
            scopes=["mcp.read"],
            expires_at=9_999_999_999,
            resource="https://mcp.home.arpa/mcp",
        ),
    )

    server = build_mcp_server(settings)
    async with Client(server) as client:
        log_calls = [
            ("read_allowed_log", {"alias": "ssh", "lines": 5}),
            ("analyze_ssh_logs", {"lines": 5}),
            ("search_allowed_logs", {"query": "failed", "lines_per_source": 5}),
        ]
        for tool_name, arguments in log_calls:
            denied = await client.call_tool(tool_name, arguments)
            assert denied.is_error is True, tool_name
            error_text = " ".join(
                str(getattr(item, "text", "")) for item in denied.content
            )
            assert "INSUFFICIENT_SCOPE" in error_text
        assert invoked is False

        # Now grant mcp.logs.read:
        monkeypatch.setattr(
            "linux_mcp_agent.server.get_access_token",
            lambda: AccessToken(
                token="test-token-with-logs",
                client_id="linux-mcp-agent-client",
                scopes=["mcp.read", "mcp.logs.read"],
                expires_at=9_999_999_999,
                resource="https://mcp.home.arpa/mcp",
            ),
        )
        for tool_name, arguments in log_calls:
            allowed = await client.call_tool(tool_name, arguments)
            assert allowed.is_error is not True, tool_name
        assert invoked is True


@pytest.mark.asyncio
async def test_mounted_asgi_app_starts_and_stops_mcp_session_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    settings = Settings.from_env()
    app = build_asgi_app(settings)

    async with app.router.lifespan_context(app):
        # Starlette normalizes Mount("/") to an empty path string.
        assert {route.path for route in app.routes if isinstance(route, (Route, Mount))} >= {
            "/healthz", "",
        }
