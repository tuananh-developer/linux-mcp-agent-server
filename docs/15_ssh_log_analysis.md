# SSH log analysis

## What is available

The server exposes two read-only log tools:

- `read_allowed_log(alias="ssh", lines=...)` returns recent entries from the configured SSH systemd-journal alias.
- `analyze_ssh_logs(lines=...)` summarizes the same bounded source into authentication event counts, source-IP groups, representative events and heuristic repeated-failure indicators.

The SSH analyzer is deterministic. It does not run shell commands, block IP addresses, change firewall rules, edit `sshd_config`, restart SSH, or create remediation requests.

## General log search

For non-SSH troubleshooting, the Assistant can call `search_allowed_logs`. When the user does not name aliases, the tool searches all administrator-configured aliases. It supports:

- Journald scoped to one exact `.service` unit.
- An explicitly configured global system journal alias (bounded to the requested recent sample).
- A specific regular file such as `/var/log/auth.log` or an application log file.

Example file aliases in `/etc/linux-mcp-agent/log-sources.json`:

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

The legacy `{"unit":"ssh.service"}` configuration remains supported. New journald entries use `{"type":"journald","unit":"ssh.service"}`; omit `unit` only when the administrator intentionally allows the complete journal. File entries use `{"type":"file","path":"/absolute/path/to/log"}`. The model can select aliases and a literal text query, but cannot supply or change source paths, units, shell commands or regular expressions.

Each request searches at most 10 aliases and up to 200 recent lines per alias, with an overall output-byte cap from `MAX_LOG_OUTPUT_BYTES`. Each file read tails only the bounded end of one regular file; final-component symlinks are rejected. Journald uses the existing `journalctl` timeout and bounded-output reader. Common credential patterns are redacted before results enter the agent context. Unreadable sources and truncated samples are returned explicitly.

File access depends on operating-system permissions. On Ubuntu, typical files such as `/var/log/auth.log` may be readable only by root or members of `adm`. Review the access implications before granting supplementary groups; the installer does not add the MCP service to `adm` or change log permissions automatically. Keep the configuration root-owned and restart the service after editing it.

## Enable and use it in the Assistant

1. Sign in to the Dashboard with a Keycloak token that includes `mcp.logs.read`.
2. Open **Assistant** and configure/test the AI provider.
3. Tick **Cho phép AI phân tích log**. Without this explicit consent, the backend does not offer either log-reading tool to the model and the browser agent runner rejects log tool calls.
4. Choose the **Phân tích log SSH** suggestion or ask the AI to analyze recent SSH authentication events.
5. Ask follow-up questions in the same conversation, for example about a particular source IP, successful versus failed logins, or the time range in the returned sample.

The Assistant keeps its conversation in the current browser tab. Starting a new conversation clears the prior tool result context.

## Source configuration and access

Production installs set:

```dotenv
LOG_SOURCES_FILE=/etc/linux-mcp-agent/log-sources.json
MCP_LOGS_SCOPE=mcp.logs.read
```

The default source file contains:

```json
{
  "ssh": { "unit": "ssh.service" }
}
```

Only aliases declared by the administrator are accepted. The MCP service runs as `linux-mcp-agent` and joins `systemd-journal` so it can read journald. The application still restricts client requests to the configured aliases. Keep the source file root-owned and writable only by the administrator.

To inspect the current VM configuration:

```bash
sudo cat /etc/linux-mcp-agent/log-sources.json
sudo grep -E '^(LOG_SOURCES_FILE|MCP_LOGS_SCOPE)=' /etc/linux-mcp-agent/server.env
id linux-mcp-agent
```

If the SSH unit is named differently on a distribution, an administrator must change the alias target to the exact unit and restart the MCP service. Do not expose an arbitrary unit/path selector to the browser.

## Limits and interpretation

- A request reads at most 200 journal entries and uses the existing journal reader's timeout and output-byte bounds.
- The result reports the returned sample's time range, event counts, up to 10 source-IP groups, and up to 12 representative non-empty event messages.
- Common credential patterns are redacted by the shared journal reader before analysis.
- An empty journal result means no entries were returned for that unit/sample; it does not prove that the host has no authentication activity.
- Repeated failures from one IP are a heuristic, not proof of brute force or compromise. Successful logins must be reviewed separately and may be expected automation.
- The reader queries the systemd journal for `ssh.service`; it does not automatically read every file under `/var/log`, including a separately configured `/var/log/auth.log`.
- When log consent is enabled, returned log-derived data and the user's question are sent to the configured AI provider for analysis. Use the instance's provider/privacy policies when deciding whether to share operational logs.

For manual raw inspection, use the `read_allowed_log` tool with alias `ssh`. The tool never accepts a shell command, arbitrary file path or arbitrary systemd unit from the client.
