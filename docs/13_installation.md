# Linux Observatory installation and lifecycle

## Supported fresh-install target

The automated installer currently supports:

- Ubuntu 24.04 LTS, amd64 or arm64.
- systemd and journald.
- A working IPv4 LAN interface.
- An interactive terminal with sudo/root access.
- Internet access to install system packages, Python, uv and the pinned container images.

The browser OAuth implementation currently uses the fixed origins `mcp.home.arpa` and `auth.home.arpa`. The installer intentionally uses those same hostnames; custom public domains require a coordinated change to the browser OAuth configuration and are not supported by this installer yet.

## First installation

Clone the repository, enter its root directory, and run the installer:

```bash
git clone https://github.com/tuananh-developer/linux-mcp-agent-server.git
cd linux-mcp-agent-server
sudo bash scripts/install.sh
```

The installer asks for the host's LAN IPv4 address and the first dashboard username, optional email and password. Password entry is hidden. The initial password must contain at least 12 characters.

The installer then:

1. Verifies Ubuntu 24.04 and the CPU architecture.
2. Installs Docker Engine/Compose from Docker's official Ubuntu apt repository when Compose v2 is not already available. It refuses to remove legacy/conflicting container packages.
3. Installs the pinned uv release and Python runtime.
4. Creates a dedicated `linux-mcp-agent` service user and protected application, config, cache and state directories.
5. Generates unique PostgreSQL, Keycloak bootstrap-admin, MCP introspection-client and external agent-client secrets.
6. Creates the Keycloak `linux-agent` realm, the MCP resource server and machine client, plus the first dashboard user.
7. Initializes the AES-256-GCM provider vault master key without exposing the key to the dashboard.
8. Installs and starts the native MCP systemd service.
9. Starts Caddy and exports its internal root CA.
10. Adds managed host entries on the server itself and verifies both MCP and Caddy HTTPS health.

On success, the dashboard is available at:

- `https://mcp.home.arpa/dashboard`
- `https://mcp.home.arpa/assistant`

The local Keycloak issuer is `https://auth.home.arpa/realms/linux-agent`.

## LAN clients, DNS and TLS trust

The installer adds the hostnames to the server's own `/etc/hosts`. It does not manage the LAN router or DNS server. For every other LAN client, create DNS records (or local hosts entries) that map both `mcp.home.arpa` and `auth.home.arpa` to the server's LAN IPv4 address.

Caddy uses an internal certificate authority. The root certificate is saved at:

```
/etc/linux-mcp-agent/caddy-root.crt
```

Copy that certificate to every client and add it to the client's trusted root CA store. On Ubuntu/Debian clients, install it under `/usr/local/share/ca-certificates/` and run `sudo update-ca-certificates`. Some browsers maintain a separate certificate store; import the certificate there if the browser does not use the operating-system trust store.

The installer deliberately does not enable or rewrite UFW/nftables rules because changing firewall policy can cut off SSH or other services. Allow TCP 443 from trusted LAN clients only. Do not expose MCP port 3002, Keycloak port 8080 or PostgreSQL port 5432 to the LAN or Internet.

## First dashboard login and AI provider setup

Sign in with the first dashboard username/password provided during installation. The installer creates a Keycloak user and configures the browser PKCE client.

The AI assistant is enabled but no hosted AI API key is generated or bundled. In the dashboard, select Gemini, OpenAI, OpenRouter, Anthropic or Groq, enter a provider key and model, test the connection, and enable the option to save the key on the MCP server. The server stores the API key encrypted per Keycloak subject. Ollama remains an option for a local provider and does not require a hosted API key.

For automatic AI incident triage, first save and test the hosted provider key (Ollama needs no key), then enable **Tự động dùng AI phân tích sự cố mới** in the assistant panel. This is a deployment-wide opt-in controlled by the Keycloak account that enabled it. The worker analyzes new incidents without a chat prompt and stores its read-only diagnosis on the incident for the dashboard to display. It sends bounded monitoring evidence and the deterministic plan to the selected provider; journal logs are not sent. Provider usage may incur charges.

The generated Keycloak bootstrap administrator password and Compose database secret are stored in `/etc/linux-mcp-agent/compose.env` (root-only). The external MCP machine-client credentials are in `/etc/linux-mcp-agent/agent-client.env` (root-only). The MCP introspection secret and other service settings are stored in `/etc/linux-mcp-agent/server.env`.
## Email incident notifications

Email alerts are optional and run in a separate Python background worker inside the MCP service. They do not require n8n, a database, or another daemon, and an SMTP outage does not block incident monitoring or AI triage.

The first email is sent when a new incident is detected. It includes the severity, observed monitor evidence, and the deterministic remediation plan. If automatic AI triage is enabled but has not finished yet, the first email says that analysis is pending; a follow-up email is sent when AI analysis completes or exhausts its bounded retry attempts. Notification state is stored with the incident so normal monitor cycles do not send the same alert repeatedly. SMTP delivery failures are retried with bounded backoff. Journal logs and provider/API credentials are not included in email content.

### Test with Mailtrap Email Sandbox

1. In Mailtrap, open **Email Testing → Sandboxes**, select a sandbox, then open **Integration → SMTP**.
2. Copy the sandbox's host, port, username and password. Use the values shown for your own sandbox (the example host/port below may differ by region).
3. Edit `/etc/linux-mcp-agent/server.env` and configure:

```dotenv
ALERT_EMAIL_ENABLED=true
SMTP_HOST=sandbox.smtp.mailtrap.io
SMTP_PORT=2525
SMTP_USERNAME=YOUR_SANDBOX_USERNAME
SMTP_PASSWORD=YOUR_SANDBOX_PASSWORD
SMTP_STARTTLS=true
SMTP_TIMEOUT_SECONDS=15
ALERT_EMAIL_FROM=Linux Observatory <alerts@example.com>
ALERT_EMAIL_RECIPIENTS=operator@example.com
```

4. Protect the file and restart MCP:

```bash
sudo chown root:linux-mcp-agent /etc/linux-mcp-agent/server.env
sudo chmod 0640 /etc/linux-mcp-agent/server.env
sudo systemctl restart linux-mcp-agent.service
sudo journalctl -u linux-mcp-agent.service -n 40 --no-pager
```

5. Confirm the log contains `Email notification worker started`. Trigger a test incident by stopping an explicitly monitored demo service. The email should appear in the Mailtrap Sandbox inbox, not in a real recipient's inbox. Check both the initial incident alert and the later AI-analysis update.

### Send real email with Mailtrap Email Sending

After verifying the message with Sandbox, set up and verify a sending domain in Mailtrap Email Sending. Use the transactional SMTP stream for incident notifications:

```dotenv
ALERT_EMAIL_ENABLED=true
SMTP_HOST=live.smtp.mailtrap.io
SMTP_PORT=587
SMTP_USERNAME=api
SMTP_PASSWORD=YOUR_MAILTRAP_API_TOKEN
SMTP_STARTTLS=true
SMTP_TIMEOUT_SECONDS=15
ALERT_EMAIL_FROM=Linux Observatory <alerts@your-verified-domain.example>
ALERT_EMAIL_RECIPIENTS=your-real-inbox@example.com
```

The sender address must belong to a verified sending domain. Keep the SMTP password in the root-protected `/etc/linux-mcp-agent/server.env`; never commit it to Git, paste it into issue comments, or put it in the browser UI. Replace the example addresses with addresses you control.


The provider vault master key is stored at `/etc/linux-mcp-agent/provider-vault.key`. The ciphertext and its lock file are stored under `/var/lib/linux-mcp-agent/`. Back up the master key separately from the ciphertext. Losing the master key makes saved provider keys unrecoverable.

## Service operations

The MCP application runs natively under systemd. PostgreSQL, Keycloak and Caddy run under Docker Compose.

```bash
sudo systemctl status linux-mcp-agent.service
sudo systemctl restart linux-mcp-agent.service
sudo journalctl -u linux-mcp-agent.service -n 100 --no-pager
sudo bash scripts/doctor.sh
```

The application binds to `127.0.0.1:3002`. Caddy exposes the dashboard, assistant and MCP endpoints on TCP 443.


## Guarded service recovery

Mutating recovery is disabled by default. The MCP service account remains non-root and cannot start/restart services or delete files. AI tools only create pending proposals; a root administrator must approve an exact action locally.

The installer creates:

- `/etc/linux-mcp-agent/remediation-policy.json` — root-owned, readable by the MCP service account, with empty start/restart allowlists and no log-cleanup directories by default.
- `/var/lib/linux-mcp-agent/remediation/requests` — private pending-request storage owned by `linux-mcp-agent`.
- `/var/lib/linux-mcp-agent-admin/processed` — root-only one-time approval markers.
- `/var/log/linux-mcp-agent/remediation.jsonl` — root-owned audit log.

### Enable the safe demonstration service

First install the optional loopback-only demo unit. It runs as `nobody` and only serves a fixed health response on `127.0.0.1:38080`:

```bash
sudo install -o root -g root -m 0644 \
  /opt/linux-mcp-agent-server/deploy/systemd/linux-mcp-agent-recovery-demo.service \
  /etc/systemd/system/linux-mcp-agent-recovery-demo.service
sudo systemctl daemon-reload
sudo systemctl enable --now linux-mcp-agent-recovery-demo.service
```

Add the demo unit to both policy layers. In `/etc/linux-mcp-agent/server.env`, append it to `ALLOWED_SYSTEMD_UNITS`. In `/etc/linux-mcp-agent/remediation-policy.json`, set:

```json
{
  "version": 1,
  "allowed_restart_units": ["linux-mcp-agent-recovery-demo.service"],
  "allowed_start_units": ["linux-mcp-agent-recovery-demo.service"],
  "allowed_log_cleanup_dirs": [],
  "log_cleanup_min_age_days": 30,
  "max_log_cleanup_files": 100,
  "request_ttl_seconds": 300
}
```

Never add `ssh.service`, `linux-mcp-agent.service`, network managers, D-Bus, journald or Docker/container runtimes. The implementation blocks these critical units even if they are accidentally added to the policy. Restart the MCP application after changing either file:

```bash
sudo systemctl restart linux-mcp-agent.service
curl --fail http://127.0.0.1:38080/health
```

### Request, review and approve

Ask the AI assistant to diagnose the demo service and, only when appropriate, request a restart. The `request_service_restart` MCP tool creates a pending proposal; it does not execute systemctl. On the host, review pending requests:

```bash
sudo /opt/linux-mcp-agent-server/.venv/bin/python \
  /opt/linux-mcp-agent-server/scripts/remediation-admin.py list
```

Approve one exact request:

```bash
sudo /opt/linux-mcp-agent-server/.venv/bin/python \
  /opt/linux-mcp-agent-server/scripts/remediation-admin.py approve REQUEST_ID
```

The CLI displays the exact action, target, reason, requester and expiry. A restart proposal requires `RESTART linux-mcp-agent-recovery-demo.service`; a start proposal requires `START linux-mcp-agent-recovery-demo.service`. Use `reject REQUEST_ID` to reject a proposal. Requests expire after the configured TTL and cannot be processed twice. After approval, ask the AI to check the service again; it must use read-only diagnostics to verify the result.

Audit records are written to `/var/log/linux-mcp-agent/remediation.jsonl`. The CLI requires root, validates the root-owned policy and service-owned request file, and invokes fixed `systemctl start UNIT` or `systemctl restart UNIT` argument vectors without a shell. It does not accept arbitrary commands.

### Additional guarded recovery actions

The same proposal queue supports two more bounded operations:

- **Start an allowlisted service:** add the unit to both `ALLOWED_SYSTEMD_UNITS` and `allowed_start_units`. The AI may create a proposal only when the user explicitly asks. The administrator approves with `START UNIT`; the CLI verifies that systemd reports it active.
- **Clean old rotated logs:** add one exact application directory below `/var/log` to `allowed_log_cleanup_dirs`. Do not use `/var/log` itself, `/var/log/journal`, or a broad parent directory. The directory must resolve without symlinks, be root-owned, readable/searchable by the MCP service account (for example, owner `root`, group `linux-mcp-agent`, mode `0750`), and not be writable by group or others. Eligible files must also be root-owned and not group/world-writable. The MCP tool `preview_rotated_log_cleanup` is read-only. It considers only direct-child regular files with rotated names such as `.log.1`, `.log.1.gz` or `.log-YYYYMMDD`; it never deletes an active `.log`, follows symlinks, or recurses into subdirectories.

The policy values `log_cleanup_min_age_days` (default 30; minimum 7) and `max_log_cleanup_files` (default 100; maximum 500) bound the operation. An administrator can configure a directory like this:

```json
{
  "allowed_log_cleanup_dirs": ["/var/log/my-application"],
  "log_cleanup_min_age_days": 30,
  "max_log_cleanup_files": 100
}
```

The user must explicitly request cleanup after reviewing the preview. The root CLI prints eligible file names, count and total size, then requires the exact confirmation `CLEANUP /var/log/my-application OLDER_THAN 30 DAYS` (use the actual configured directory and requested age). It refuses a batch over the policy limit and records the number of removed files and bytes in the root-owned audit log. Cleanup is destructive and has no automatic rollback; keep application backups and log-retention policies. Process termination and arbitrary file deletion are intentionally not exposed.

Older policy files remain valid. Missing `allowed_start_units` and `allowed_log_cleanup_dirs` fields default to empty, so the new capabilities remain disabled until an administrator configures them.

Existing installations with the original policy schema remain valid; missing start and cleanup fields default to disabled. The installer/upgrade path retains the empty restart policy and creates the admin directories. Recovery remains disabled until an administrator explicitly configures the relevant unit allowlist or exact log-cleanup directory.

## Background incident monitoring

The background monitor is enabled by default and runs in the MCP process. It checks CPU, memory and configured filesystem thresholds every 60 seconds, storing incidents under `/var/lib/linux-mcp-agent/monitor/incidents`. The dashboard's **Phát hiện sự cố** panel shows active incidents; the AI assistant can inspect one with `get_active_incidents` and generate a plan with `plan_incident_remediation`. When automatic AI triage is enabled by a Keycloak owner in the assistant panel, a separate background worker analyzes new incidents and saves its diagnosis; no one needs to open chat or prompt it.

Systemd service monitoring is opt-in. First confirm that the unit is already in `ALLOWED_SYSTEMD_UNITS`, then edit `/etc/linux-mcp-agent/server.env` and add its exact name to `MONITORED_SYSTEMD_UNITS`:

```dotenv
MONITOR_ENABLED=true
MONITOR_INTERVAL_SECONDS=60
MONITORED_SYSTEMD_UNITS=cron.service,systemd-timesyncd.service
```

Restart the MCP application to apply the configuration:

```bash
sudo systemctl restart linux-mcp-agent.service
```

The monitor and AI triage worker never read logs automatically, scan every systemd unit, execute shell commands or change the host. The worker sends only allowlisted telemetry and a deterministic plan to the selected model, processes one incident at a time, and bounds retries. When a service is unavailable, the planner may recommend a proposal-only start or restart only if the exact unit is in the matching administrator allowlist. For disk incidents, it may recommend a read-only preview of old rotated logs in an exact configured directory. Automatic AI analysis never creates a proposal or executes changes; every mutating action requires an explicit user request and the root-only CLI approval procedure above.

To pause background checks without removing settings, set `MONITOR_ENABLED=false` and restart the MCP application. The incident history is retained.

## Upgrade

Use a fresh repository clone or pull the latest `main` in your existing clone. From the repository root:

```bash
git pull --ff-only
sudo bash scripts/upgrade.sh
```

Upgrade preserves:

- `/etc/linux-mcp-agent/server.env` and generated service secrets.
- The provider vault master key and encrypted credential store.
- The Keycloak PostgreSQL named volume, users and clients.
- The Caddy data/config volumes and internal root CA.
- The administrator's log-source allowlist.

The upgrade replaces application code, synchronizes the pinned Python dependencies, restarts MCP, recreates Caddy with the current proxy routes and checks health.

## Recovering a first install that stopped part-way through

The installer writes secrets and configuration before provisioning Keycloak. If it exits after those files exist, rerun the same installer from the same repository clone:

```bash
sudo bash scripts/install.sh --resume
```

Resume reuses the existing Compose password, Keycloak admin password, introspection/client secrets, provider vault key and database volume. It asks for the first dashboard username and password again; if the user already exists, it resets that user's password. Do not remove `/etc/linux-mcp-agent`, `/var/lib/linux-mcp-agent` or Docker volumes to recover a failed installation.

If the failure happened before protected configuration files were generated, inspect the error and run the normal installer again. If the installer reports existing unrecognized files, stop and inspect them rather than overwriting them.

## Uninstall and data retention

Default uninstall removes the application, the systemd unit, managed host entries and the local CA trust entry. It stops the Compose stack but preserves the Keycloak database volume, service configuration, vault master key, encrypted credentials and state directory:

```bash
sudo bash scripts/uninstall.sh
```

For permanent data deletion:

```bash
sudo bash scripts/uninstall.sh --purge-data
```

The purge path requires typing `UNINSTALL` and then `DELETE DATA`. It removes the Keycloak Compose volumes and the local provider vault/configuration. This is irreversible. Docker Engine and uv are left installed because other applications may use them.

## Manual and development modes

The installer is the recommended first-install path for Ubuntu 24.04. Operators can still follow [the manual systemd deployment](../deploy/systemd/README.md). Local development can use `.env.example` and run the application on loopback with `AUTH_MODE=disabled`; never expose that development mode to a LAN.
