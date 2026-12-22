from __future__ import annotations

from pathlib import Path

import pytest

import linux_mcp_agent.config as config_module
from linux_mcp_agent.config import ConfigurationError, Settings
from linux_mcp_agent.remediation import RemediationPolicy


def _demo_policy_600(_path: Path) -> RemediationPolicy:
    return RemediationPolicy(("linux-mcp-agent-recovery-demo.service",), 600)


def _demo_policy_300(_path: Path) -> RemediationPolicy:
    return RemediationPolicy(("linux-mcp-agent-recovery-demo.service",), 300)


def _empty_recovery_policy(_path: Path) -> RemediationPolicy:
    return RemediationPolicy((), 300)


@pytest.mark.parametrize("audience", ["https://mcp.home.arpa/mcp", "https://mcp.home.arpa/mcp/"])
def test_accepts_matching_resource_and_audience(
    monkeypatch: pytest.MonkeyPatch, audience: str,
) -> None:
    monkeypatch.setenv("MCP_RESOURCE_URI", "https://mcp.home.arpa/mcp/")
    monkeypatch.setenv("MCP_REQUIRED_AUDIENCE", audience)
    settings = Settings.from_env()
    assert settings.resource_uri == settings.required_audience == "https://mcp.home.arpa/mcp"


@pytest.mark.parametrize("audience", ["https://other.example/mcp", "https://mcp.home.arpa/other"])
def test_rejects_mismatching_resource_and_audience(
    monkeypatch: pytest.MonkeyPatch, audience: str,
) -> None:
    monkeypatch.setenv("MCP_RESOURCE_URI", "https://mcp.home.arpa/mcp")
    monkeypatch.setenv("MCP_REQUIRED_AUDIENCE", audience)
    with pytest.raises(ConfigurationError, match="MCP_REQUIRED_AUDIENCE must equal MCP_RESOURCE_URI"):
        Settings.from_env()


def test_audience_defaults_to_normalized_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_RESOURCE_URI", "https://custom.example/mcp/")
    monkeypatch.delenv("MCP_REQUIRED_AUDIENCE", raising=False)
    settings = Settings.from_env()
    assert settings.required_audience == settings.resource_uri == "https://custom.example/mcp"


def test_settings_default_to_local_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "APP_ENV",
        "AUTH_MODE",
        "MCP_HOST",
        "MCP_PORT",
        "MCP_ALLOWED_HOSTS",
        "MCP_ALLOWED_ORIGINS",
        "ALLOWED_DISK_PATHS",
        "LOG_LEVEL",
    ):
        monkeypatch.delenv(key, raising=False)
    settings = Settings.from_env()
    assert settings.auth_mode == "disabled"
    assert settings.host == "127.0.0.1"
    assert settings.port == 3002
    assert "127.0.0.1:3002" in settings.allowed_hosts
    assert "localhost:3002" in settings.allowed_hosts
    assert settings.allowed_disk_paths == ("/",)
    assert settings.log_level == "INFO"


def test_rejects_non_loopback_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_HOST", "0.0.0.0")
    with pytest.raises(ConfigurationError, match="loopback"):
        Settings.from_env()


@pytest.mark.parametrize("port", ["0", "65536", "-1", "invalid"])
def test_rejects_invalid_port(monkeypatch: pytest.MonkeyPatch, port: str) -> None:
    monkeypatch.setenv("MCP_PORT", port)
    with pytest.raises(ConfigurationError, match="MCP_PORT"):
        Settings.from_env()


@pytest.mark.parametrize("paths", ["", "relative/path", "/safe/../etc"])
def test_rejects_invalid_disk_paths(monkeypatch: pytest.MonkeyPatch, paths: str) -> None:
    monkeypatch.setenv("ALLOWED_DISK_PATHS", paths)
    with pytest.raises(ConfigurationError, match="ALLOWED_DISK_PATHS"):
        Settings.from_env()


def test_parses_hosts_origins_and_disk_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "localhost:3002, mcp.example.test")
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "https://agent.example.test")
    monkeypatch.setenv("ALLOWED_DISK_PATHS", "/,/home")
    settings = Settings.from_env()
    assert settings.allowed_hosts == ("localhost:3002", "mcp.example.test")
    assert settings.allowed_origins == ("https://agent.example.test",)
    assert settings.allowed_disk_paths == ("/", "/home")


def test_rejects_unknown_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    with pytest.raises(ConfigurationError, match="LOG_LEVEL"):
        Settings.from_env()


def test_production_requires_keycloak(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_MODE", "disabled")
    with pytest.raises(ConfigurationError, match="AUTH_MODE=keycloak"):
        Settings.from_env()


def test_keycloak_mode_requires_client_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "keycloak")
    monkeypatch.setenv("MCP_INTROSPECTION_CLIENT_ID", "")
    monkeypatch.setenv("MCP_INTROSPECTION_CLIENT_SECRET", "")
    with pytest.raises(ConfigurationError, match="introspection client ID and secret"):
        Settings.from_env()


def test_introspection_url_must_be_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_INTROSPECTION_URL", "https://evil.example/protocol/openid-connect/token/introspect")
    with pytest.raises(ConfigurationError, match="MCP_INTROSPECTION_URL"):
        Settings.from_env()


def test_settings_rejects_unknown_app_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "staging-ish")
    with pytest.raises(ConfigurationError, match="APP_ENV"):
        Settings.from_env()


@pytest.mark.parametrize("bad_path", ["journalctl", "/usr/bin/../bin/journalctl"])
def test_rejects_invalid_journalctl_path(
    monkeypatch: pytest.MonkeyPatch,
    bad_path: str,
) -> None:
    monkeypatch.setenv("JOURNALCTL_PATH", bad_path)
    with pytest.raises(ConfigurationError, match="JOURNALCTL_PATH"):
        Settings.from_env()


def test_settings_parses_cache_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_INTROSPECTION_CACHE_TTL_SECONDS", "45.5")
    settings = Settings.from_env()
    assert settings.introspection_cache_ttl_seconds == 45.5


@pytest.mark.parametrize("bad_ttl", ["-1", "301", "not-a-number"])
def test_settings_rejects_invalid_cache_ttl(
    monkeypatch: pytest.MonkeyPatch,
    bad_ttl: str,
) -> None:
    monkeypatch.setenv("MCP_INTROSPECTION_CACHE_TTL_SECONDS", bad_ttl)
    with pytest.raises(ConfigurationError, match="MCP_INTROSPECTION_CACHE_TTL_SECONDS"):
        Settings.from_env()


def test_parses_diagnostic_allowlist_and_alert_thresholds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_SYSTEMD_UNITS", "ssh.service, cron.service")
    monkeypatch.setenv("CPU_WARNING_THRESHOLD_PERCENT", "80")
    monkeypatch.setenv("MEMORY_WARNING_THRESHOLD_PERCENT", "92.5")
    monkeypatch.setenv("DISK_WARNING_THRESHOLD_PERCENT", "88")
    settings = Settings.from_env()
    assert settings.allowed_systemd_units == ("ssh.service", "cron.service")
    assert settings.cpu_warning_threshold_percent == 80
    assert settings.memory_warning_threshold_percent == 92.5
    assert settings.disk_warning_threshold_percent == 88


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("CPU_WARNING_THRESHOLD_PERCENT", "0"),
        ("MEMORY_WARNING_THRESHOLD_PERCENT", "101"),
        ("DISK_WARNING_THRESHOLD_PERCENT", "nan"),
        ("CPU_WARNING_THRESHOLD_PERCENT", "not-a-number"),
    ],
)
def test_rejects_invalid_alert_thresholds(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    value: str,
) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(ConfigurationError):
        Settings.from_env()


@pytest.mark.parametrize("units", ["../ssh.service", "ssh", "ssh.service;id"])
def test_rejects_invalid_systemd_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    units: str,
) -> None:
    monkeypatch.setenv("ALLOWED_SYSTEMD_UNITS", units)
    with pytest.raises(ConfigurationError, match="ALLOWED_SYSTEMD_UNITS"):
        Settings.from_env()


def test_rejects_systemctl_path_traversal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYSTEMCTL_PATH", "/usr/bin/../bin/systemctl")
    with pytest.raises(ConfigurationError, match="SYSTEMCTL_PATH"):
        Settings.from_env()


def test_settings_loads_restart_policy_only_for_diagnostic_allowlisted_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_module,
        "load_remediation_policy",
        _demo_policy_600,
    )
    monkeypatch.setenv(
        "ALLOWED_SYSTEMD_UNITS",
        "ssh.service,cron.service,linux-mcp-agent-recovery-demo.service",
    )
    settings = Settings.from_env()
    assert settings.allowed_restart_units == ("linux-mcp-agent-recovery-demo.service",)
    assert settings.remediation_request_ttl_seconds == 600
    assert settings.remediation_policy_file == Path("/etc/linux-mcp-agent/remediation-policy.json")
    assert settings.remediation_requests_dir == Path("/var/lib/linux-mcp-agent/remediation/requests")


def test_settings_rejects_restart_unit_missing_from_diagnostic_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_module,
        "load_remediation_policy",
        _demo_policy_300,
    )
    monkeypatch.delenv("ALLOWED_SYSTEMD_UNITS", raising=False)
    with pytest.raises(ConfigurationError, match="must also appear"):
        Settings.from_env()


def test_settings_ignores_environment_overrides_for_privileged_remediation_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_module,
        "load_remediation_policy",
        _empty_recovery_policy,
    )
    monkeypatch.setenv("REMEDIATION_POLICY_FILE", "/tmp/untrusted-policy.json")
    monkeypatch.setenv("REMEDIATION_REQUESTS_DIR", "/tmp/untrusted-requests")
    settings = Settings.from_env()
    assert settings.remediation_policy_file == Path("/etc/linux-mcp-agent/remediation-policy.json")
    assert settings.remediation_requests_dir == Path("/var/lib/linux-mcp-agent/remediation/requests")


def test_settings_expose_expanded_recovery_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def expanded_policy(_path: Path) -> RemediationPolicy:
        return RemediationPolicy(
            ("demo-restart.service",),
            420,
            ("demo-start.service",),
            ("/var/log/demo-app",),
            45,
            25,
        )

    monkeypatch.setattr(config_module, "load_remediation_policy", expanded_policy)
    monkeypatch.setenv(
        "ALLOWED_SYSTEMD_UNITS",
        "demo-restart.service,demo-start.service",
    )
    settings = Settings.from_env()
    assert settings.allowed_restart_units == ("demo-restart.service",)
    assert settings.allowed_start_units == ("demo-start.service",)
    assert settings.allowed_log_cleanup_dirs == ("/var/log/demo-app",)
    assert settings.log_cleanup_min_age_days == 45
    assert settings.max_log_cleanup_files == 25
    assert settings.remediation_request_ttl_seconds == 420
