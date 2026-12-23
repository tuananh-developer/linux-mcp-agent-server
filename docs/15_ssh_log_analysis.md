# SSH log analysis

## What is available

The server exposes two read-only log tools:

- `read_allowed_log(alias="ssh", lines=...)` returns recent entries from the configured SSH systemd-journal alias.
- `analyze_ssh_logs(lines=...)` summarizes the same bounded source into authentication event counts, source-IP groups, representative events and heuristic repeated-failure indicators.

The SSH analyzer is deterministic. It does not run shell commands, block IP addresses, change firewall rules, edit `sshd_config`, restart SSH, or create remediation requests.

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
