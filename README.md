# Linux MCP Agent Server

A Linux observability MCP server with separately approved service recovery for external Agentic AI clients. Built with Python 3.15.2 (the latest stable Python release on 2026-11-02) and the official MCP Python SDK 2.3.0. CI checks both Python 3.14.10 and 3.15.2 because some upstream package classifiers have not yet caught up with the newest interpreter. The primary acceptance environment is **Ubuntu 24.04 LTS**.

## Browser dashboard

Open `/` or `/dashboard` for live CPU, RAM, disk, network, process, service, port and alert views. The optional AI assistant is available at `/assistant`. Dashboard telemetry is requested through authenticated MCP tools; it does not require an LLM, database, or external API key. See [docs/12_dashboard.md](docs/12_dashboard.md) for data flow and security details.

## Fresh installation (Ubuntu 24.04 LTS)

For a new host, the recommended route is the automated installer. It provisions the Docker infrastructure (PostgreSQL, Keycloak and Caddy), installs the native MCP service, creates the first dashboard account, generates installation secrets, initializes the encrypted provider vault, and verifies the local HTTPS health endpoint.

```bash
git clone https://github.com/tuananh-developer/linux-mcp-agent-server.git
cd linux-mcp-agent-server
sudo bash scripts/install.sh
```

The installer currently supports Ubuntu 24.04 LTS on amd64 and arm64. It asks for the host's LAN IPv4 address and the first dashboard username/password. It uses the project's fixed `mcp.home.arpa` and `auth.home.arpa` hostnames because the browser OAuth client is configured for those origins.

When installation completes, open `https://mcp.home.arpa/dashboard` on the host. Other LAN devices must resolve both hostnames to the server's LAN IP and trust the Caddy root CA at `/etc/linux-mcp-agent/caddy-root.crt`. The installer does not change the firewall: allow TCP 443 only from trusted LAN clients, and keep ports 3002, 8080 and 5432 private.

The vault master key and generated service secrets are stored in protected system directories; do not delete them. The first dashboard user signs in with the username/password entered during setup, then configures an AI provider and saves its API key from the dashboard.

Management commands (run from the repository clone):

```bash
sudo bash scripts/doctor.sh
sudo systemctl restart linux-mcp-agent.service
sudo bash scripts/upgrade.sh
sudo bash scripts/uninstall.sh
```

The upgrade keeps the Keycloak database, server configuration and provider vault. Uninstall preserves data by default; `--purge-data` requires a second explicit confirmation and permanently deletes it. If setup stops part-way through, rerun `sudo bash scripts/install.sh --resume` from the same clone; generated secrets and existing database/vault data are reused.

See [docs/13_installation.md](docs/13_installation.md) for the full setup, client trust and recovery runbook. The manual systemd and local demo paths remain available for operators and development.

## Scope

The server exposes:

| Primitive | Name | Purpose |
|---|---|---|
| Tool | `get_system_metrics` | CPU, memory, load average and uptime |
| Tool | `get_disk_usage` | Allowlisted filesystem capacity |
| Tool | `list_processes` | Bounded PID/name/CPU/RAM snapshot |
| Tool | `read_allowed_log` | Read one administrator-allowlisted journald unit or file alias |
| Tool | `search_allowed_logs` | Search bounded recent entries across selected or all configured log aliases |
| Tool | `analyze_ssh_logs` | Read-only SSH authentication summary, source-IP grouping and suspicious-pattern heuristics |
| Tool | `get_network_stats` | Per-interface traffic counters and link state |
| Tool | `get_service_status` | Read-only status of allowlisted systemd services |
| Tool | `check_port` | Single local TCP listener check on loopback |
| Tool | `get_system_alerts` | CPU, memory and allowlisted-disk threshold alerts |
| Tool | `get_active_incidents` | Active/resolved incidents detected by the background monitor |
| Tool | `plan_incident_remediation` | Evidence-based recommendations; never executes changes |
| Tool | `request_service_restart` | Create a pending, administrator-approved restart proposal for an exact allowlisted service |
| Tool | `request_service_start` | Create a pending, administrator-approved start proposal for an exact allowlisted service |
| Tool | `preview_rotated_log_cleanup` | Preview eligible old rotated logs in one exact allowlisted directory; read-only |
| Tool | `request_log_cleanup` | Create a pending, administrator-approved proposal to remove bounded old rotated logs |
| Resource | `linux://system/summary` | High-level JSON system and network summary |
| Prompt | `health_check` | Safe, read-only health-check instructions |

The AI assistant is optional and supports user-selected Gemini, OpenAI, OpenRouter, Anthropic, Groq, or local Ollama models. Hosted provider API keys can be saved per Keycloak subject in a server-side AES-256-GCM encrypted credential vault. Production systemd installs deliver the master key through systemd credentials; demo mode keeps a per-installation key in the signed-in user's private config directory. Ollama does not require an API key. The dashboard itself does not require an LLM, database, or provider API key. The MCP service has no service-mutation privilege and exposes no arbitrary shell. A separate root-only CLI can execute only one-time, unexpired, explicitly approved restarts from a root-owned allowlist; SSH, the MCP service, network managers and container runtimes are protected. No process command line or environment values are exposed.


## Multi-source system and application log search

The Assistant also exposes `search_allowed_logs` for general troubleshooting. With aliases omitted, it searches every configured source; a user can also ask about a particular alias. The tool supports systemd journal sources (one exact service unit or the complete journal) and individual administrator-configured regular files. Searches use a bounded recent sample, optional literal text matching, per-source summaries, output caps and credential redaction. It never accepts a filesystem path, shell command, unit name or regular expression from the model.

The default example includes `system-journal` alongside the specific `ssh`, `system-logind` and `systemd-networkd` aliases. This makes a bounded search across the system journal available on deployments that use the example configuration. To add a file log, an administrator can add an alias such as:

```json
{
  "auth-file": {
    "type": "file",
    "path": "/var/log/auth.log"
  },
  "application-file": {
    "type": "file",
    "path": "/opt/my-app/logs/application.log"
  }
}
```

The file must exist, be readable by the MCP service account and be a regular file. Symlinks are rejected. Keep `/etc/linux-mcp-agent/log-sources.json` root-owned and writable only by an administrator; restart `linux-mcp-agent.service` after changes. On Ubuntu, `/var/log/auth.log` and `/var/log/syslog` may require an explicit, reviewed group/permission decision (commonly the `adm` group); the installer does not broaden file permissions automatically. Unreadable sources are reported as per-source errors rather than silently treated as empty logs.

The Assistant requires the existing **Cho phép AI phân tích log** checkbox and Keycloak `mcp.logs.read` scope for all three log tools. Log-derived results and the conversation are sent to the selected AI provider only after the user enables consent. Search results are contextual evidence, not a complete forensic archive. See [the SSH log analysis guide](docs/15_ssh_log_analysis.md) for the SSH-specific analyzer and [system log search guide](docs/16_system_log_search.md) for source configuration and limits.

## SSH log analysis and follow-up questions

The Assistant can analyze the administrator-allowlisted `ssh` journald alias with `analyze_ssh_logs`. It summarizes failed and successful authentication events, invalid-user attempts, connection/protocol events, and the most active source IPs. Repeated-failure flags are bounded heuristics for operator review, not proof of an attack. The result is read-only; the tool never blocks addresses or changes SSH configuration.

To use it, sign in with a token that includes `mcp.logs.read`, enable **Cho phép AI phân tích log** in the Assistant, and ask for an SSH log analysis. The same chat can answer follow-up questions from the returned summary. Raw log access remains available through `read_allowed_log` when explicitly requested. Both tools read only configured journald aliases, have bounded output/time limits and redact common credentials before returning data. Logs are sent to the selected AI provider only when the user enables log access and asks a log-related question.

The default `config/log-sources.example.json` includes the SSH unit alias and a bounded `system-journal` alias; production installs copy it to `/etc/linux-mcp-agent/log-sources.json`. File logs such as `/var/log/auth.log` are supported only after an administrator adds an explicit file alias. See [the SSH log analysis guide](docs/15_ssh_log_analysis.md) and [system log search guide](docs/16_system_log_search.md).


## Background incident monitoring and AI planning

The monitor runs in the MCP application's background lifecycle. By default it checks configured CPU, memory and disk thresholds every 60 seconds. Systemd service checks are opt-in: add exact units to both `ALLOWED_SYSTEMD_UNITS` and `MONITORED_SYSTEMD_UNITS`. Incidents are stored in the private service state directory and transition between active and resolved.

The dashboard displays active incidents. The AI assistant can inspect them with `get_active_incidents` and produce a bounded plan with `plan_incident_remediation`. Plans explain evidence, risk, verification and approval requirements. They do not issue shell commands or mutate the host. The monitor does not automatically read logs or attempt to monitor every service.

The signed-in Keycloak account can explicitly enable **Tự động dùng AI phân tích sự cố mới** in the assistant after saving a provider credential in the encrypted vault (or selecting local Ollama). A separate server-side worker analyzes each new incident without a chat prompt and saves a concise diagnosis for the dashboard. It sends bounded monitor telemetry and the deterministic plan only; it does not send journal logs, and it has no MCP tools. It processes incidents sequentially and retries provider failures a limited number of times. This feature is opt-in, deployment-wide and managed by the Keycloak account that enabled it. Hosted-provider usage may incur charges.

Optional incident email notifications run in a separate background worker and use Python's standard-library SMTP client; no n8n or additional service is required. Configure `ALERT_EMAIL_ENABLED`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS`, `ALERT_EMAIL_FROM` and `ALERT_EMAIL_RECIPIENTS` in the protected system environment file. The first email contains severity, allowlisted evidence and the deterministic remediation plan. If AI analysis is still running, a second email is sent when the analysis completes (or reaches its bounded failure limit). Delivery status is persisted per incident to avoid duplicate alerts, and SMTP failures are retried with bounded backoff. SMTP credentials are never stored in incident records or logged. See [Email incident notifications](docs/13_installation.md#email-incident-notifications) for Mailtrap Sandbox and live sending setup.

## Guarded service recovery

The AI can create a pending restart proposal for a service that the administrator has explicitly allowlisted. The MCP process never executes service changes and never receives sudo or root privileges. A host administrator reviews and approves the exact request locally:

```bash
sudo /opt/linux-mcp-agent-server/.venv/bin/python \
  /opt/linux-mcp-agent-server/scripts/remediation-admin.py list
sudo /opt/linux-mcp-agent-server/.venv/bin/python \
  /opt/linux-mcp-agent-server/scripts/remediation-admin.py approve REQUEST_ID
```

Approval requires typing an exact action-specific phrase. Requests expire, are single-use, and are recorded in the root-owned audit log at `/var/log/linux-mcp-agent/remediation.jsonl`. Service start/restart allowlists and log-cleanup directories default to empty. Log cleanup is limited to old rotated files in exact root-owned application directories and is irreversible. Process killing and arbitrary file deletion are not exposed. See [docs/13_installation.md](docs/13_installation.md#guarded-service-recovery) before enabling recovery. A safe loopback-only demo service is included.

## Architecture

- Python MCP service runs natively on the Linux host and binds to `127.0.0.1:3002`. Production installs can manage it with systemd; the demo launcher can run it as the signed-in user without installing a system service.
- Caddy 2.11.7 terminates TLS and exposes the read-only dashboard, assistant, MCP endpoint, health check, and required protected-resource metadata route to the LAN.
- Keycloak 26.8.1 issues OAuth access tokens; the MCP service validates them using RFC 7662 introspection and exact issuer/resource/audience/scope checks.
- PostgreSQL 18.6 stores Keycloak data only. It is not an application database.
- Docker Compose 5.6.1 runs Caddy, Keycloak and PostgreSQL; the MCP service is not containerized.

## Version baseline (checked 2026-11-02)

| Component | Version |
|---|---:|
| Python | 3.15.2 (default); CI also checks 3.14.10 |
| Hatchling build backend | 1.33.0 |
| Official MCP Python SDK (`mcp`) | 2.3.0 |
| psutil | 7.2.2 |
| Pydantic | 2.14.2 |
| Starlette | 1.10.0 |
| Uvicorn | 0.54.0 |
| uv | 0.13.6 |
| pytest / pytest-asyncio | 9.2.0 / 1.4.1 |
| Ruff / Pyright | 0.17.3 / 1.1.414 |
| Caddy | 2.11.7 |
| Keycloak | 26.8.1 |
| PostgreSQL | 18.6 |
| Docker Compose CLI | 5.6.1 |

Exact direct Python dependencies are pinned in `pyproject.toml`. Generate `uv.lock` with `uv lock` on a network-connected development machine, review and commit it before production deployment; CI currently resolves transitive dependencies from the exact direct pins.

## Local development

Install uv 0.13.6 and Python 3.15.2:

```bash
curl --proto '=https' --tlsv1.2 -LsSf https://astral.sh/uv/0.13.6/install.sh | sh
uv python install 3.15.2
uv lock
uv sync --all-groups
cp .env.example .env
set -a; source .env; set +a
uv run python -m linux_mcp_agent
```

The local `.env.example` uses `AUTH_MODE=disabled` and loopback only. Never expose this development mode to the LAN.

## Quality checks

```bash
uv run ruff check .
uv run pyright
uv run pytest
```

## LAN deployment

See:

- `docs/09_ubuntu2404_deployment.md`
- `docs/08_authorization_tls_design.md`
- `deploy/keycloak/README.md`
- `deploy/systemd/README.md`

The LAN profile requires `AUTH_MODE=keycloak`, trusted Caddy internal CA, a configured Keycloak realm/client, and firewall rules limiting TCP 443. The MCP app and Keycloak bind only to loopback; PostgreSQL is internal to Docker. Compose deliberately gates Caddy behind the `lan` profile: start and validate PostgreSQL/Keycloak and the authenticated MCP service first, then explicitly run `docker compose --profile lan up -d caddy`.

## Security and known acceptance gate

Keycloak 26.8.1 labels Resource Indicators experimental for the newest MCP protocol revision. The server fails closed unless the token has the exact configured MCP audience/resource. Do not disable audience validation to work around an integration problem. Keep LAN exposure closed until a real integration test confirms `resource` -> `aud`, introspection claims, required scopes and cross-device TLS trust.

The `systemd-journal` supplementary group enables journal access but is broader than the MCP alias list; this residual privilege is documented and must be reviewed during deployment.

## Live demo

To start the local Keycloak/PostgreSQL/Caddy stack and ensure the MCP service is running, use:

```bash
bash scripts/start-demo.sh
```

After pulling updated code, restart the demo-managed server with one command:

```bash
bash scripts/restart-demo.sh
```

The restart helper stops only a process launched from this repository and then starts the server again. It also delegates to the systemd service when that production unit is installed. The API-key vault is initialized automatically; users save or remove hosted provider credentials from the dashboard without running vault-management commands.

In a second terminal, run the real Keycloak-authenticated MCP acceptance client:

```bash
uv run python scripts/demo_live.py
```

It discovers and calls all eight tools, reads `linux://system/summary`, and retrieves the `health_check` prompt. See [docs/10_live_demo.md](docs/10_live_demo.md) for one-time credential setup and TLS trust notes. The client keeps the access token in memory and never prints or saves credentials.

