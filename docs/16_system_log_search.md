# Multi-source system log search

The read-only \`search_allowed_logs\` MCP tool gives the Assistant one bounded entry point for troubleshooting across administrator-configured log sources.

## Supported source types

The JSON file configured by \`LOG_SOURCES_FILE\` maps aliases to sources. A browser or model can select aliases, but cannot provide paths, systemd units, shell arguments or commands.

### Journald: one service

\`\`\`json
{
  "ssh": {
    "type": "journald",
    "unit": "ssh.service"
  },
  "caddy": {
    "type": "journald",
    "unit": "caddy.service"
  }
}
\`\`\`

### Journald: complete system journal

\`\`\`json
{
  "system-journal": {
    "type": "journald"
  }
}
\`\`\`

Omitting \`unit\` intentionally grants that alias access to the whole system journal. It is still bounded by the requested line count, the journal reader's output cap and timeout.

### One administrator-selected log file

\`\`\`json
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
\`\`\`

A file source must use one absolute path without traversal. It must exist, be readable by the MCP service account and resolve to a regular file. The reader opens the final path component with \`O_NOFOLLOW\`, rejects symlinks and directories, tails only a bounded number of bytes/lines, and never accepts a client-supplied file path. Log rotation is safe for an already opened descriptor; restart the service after changing the alias configuration.

The legacy configuration \`{"unit":"ssh.service"}\` remains accepted and is treated as a journald service source.

## Default example configuration

\`config/log-sources.example.json\` contains:

- \`ssh\` -> \`ssh.service\`
- \`system-logind\` -> \`systemd-logind.service\`
- \`systemd-networkd\` -> \`systemd-networkd.service\`
- \`system-journal\` -> the complete system journal

Production installations copy this file to \`/etc/linux-mcp-agent/log-sources.json\`. Add other service aliases or file aliases there. Keep this file root-owned and writable only by the administrator.

To inspect and edit the production configuration:

\`\`\`bash
sudo cat /etc/linux-mcp-agent/log-sources.json
sudoedit /etc/linux-mcp-agent/log-sources.json
sudo systemctl restart linux-mcp-agent.service
\`\`\`

## File permissions

The service account must have read permission on each configured file. On Ubuntu, \`/var/log/auth.log\` and \`/var/log/syslog\` are commonly owned by root and group \`adm\`. Do not add the MCP service to a broad group automatically without reviewing which other files that group can read. Prefer a narrowly scoped ACL or a dedicated group for the specific log files, then restart the service if group membership changed.

For example, an administrator who has reviewed the implications can grant one file read access with an ACL:

\`\`\`bash
sudo setfacl -m u:linux-mcp-agent:r /var/log/auth.log
getfacl /var/log/auth.log
\`\`\`

The application does not change file permissions or add supplementary groups. If a source is unreadable, the search result includes an error for that alias while continuing with other sources.

## Search behavior and limits

The tool accepts:

- \`aliases\`: optional list of 1-10 configured aliases. Omit it to search all configured aliases.
- \`query\`: optional literal substring, case-insensitive, at most 160 printable characters. It is not a regular expression.
- \`lines_per_source\`: recent sample per alias, from 1 to 200 (default 50).

The server caps the number of aliases at 10, raw output per source, and the combined response at \`MAX_LOG_OUTPUT_BYTES\`. Journald commands use argument arrays, no shell, a configured timeout and the JSON output parser. File reads use a bounded tail. Common authorization headers, password/token/API-key fields and URL credentials are redacted before messages are returned.

The response includes aliases searched, per-source entry/match counts, matched entries, truncation state and any source errors. A source error is not the same as an empty source. A bounded sample is not a complete forensic archive, and the tool does not perform historical full-disk scans.

## Consent and authorization

All three log tools are protected by both:

1. The Keycloak scope configured as \`MCP_LOGS_SCOPE\` (normally \`mcp.logs.read\`).
2. The Assistant checkbox **Cho phép AI phân tích log**.

Without the checkbox, the HTTP Agent endpoint does not advertise log tools to the model and the browser AgentRunner rejects any log-tool call. The MCP tool also checks its Keycloak scope before reading. When consent is enabled, returned log entries and the conversation are sent to the selected AI provider. Review provider and operational-data policies before sharing production logs.

This feature is read-only. It does not block IPs, edit service configuration, restart processes, delete logs or execute shell commands.


## Analyze directly from the dashboard

In **Recent system logs**, the **Phân tích bằng AI** action asks the user to confirm that the selected alias and bounded line sample may be sent to the configured AI provider. It carries only the alias and line count through a short-lived, same-tab session handoff; raw log contents and credentials are not placed in the URL or handoff storage. The Assistant consumes the request, enables log consent based on that explicit confirmation, waits until its provider is ready, and submits a focused analysis request. The MCP server still enforces the configured `mcp.logs.read` scope. The user can uncheck log consent before the request is submitted.
