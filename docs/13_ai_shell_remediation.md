# AI-proposed shell remediation

The automatic incident worker attaches one fenced `bash`/`sh` proposal to each supported incident. When evidence supports a concrete repair, the AI may propose a bounded repair command or multi-step script. When the root cause is uncertain or the AI omits a valid command, the server supplies a deterministic read-only diagnostic command based only on allowlisted incident telemetry. A one-line shell command is valid; it does not need to be a multi-line script. No proposal is executed automatically.

## Approval flow

1. The incident card displays the complete proposal. Read the entire script before proceeding.
2. **Create request** stores the exact script, reason, requester, expiry and SHA-256 under the service-private remediation request directory.
3. **Duyệt và thực thi bằng quyền root** asks for browser confirmation, then the Dashboard sends a same-origin HTTPS request directly to `/dashboard/api/remediation/approve`. The approval endpoint is deliberately an HTTP route, not an MCP tool, so the Chat/agent cannot invoke it as a tool.
4. The endpoint validates the browser Origin, Keycloak bearer token and allowlisted subject. It invokes only the root CLI's `approve-shell` subcommand through non-interactive sudo. The root CLI independently introspects the original token against Keycloak and checks the same subject allowlist; it does not trust the application's authorization decision.
5. The root CLI asks the host systemd manager to launch a short-lived root unit. That unit re-reads the request, verifies the request owner, permissions, expiry, one-time state and exact SHA-256, then executes the stored script and records its hash, exit code and bounded output in the root-owned remediation audit log.

A script is executed by Bash as root. This is deliberately general-purpose, not a sandbox: an approved script can change system configuration, install packages, restart services, or destroy data. Never approve a script you have not reviewed.

## Host setup

Install the narrowly scoped sudoers rule on the Ubuntu host:

```bash
sudo install -o root -g root -m 0440 \
  /opt/linux-mcp-agent-server/deploy/sudoers/linux-mcp-agent-remediation \
  /etc/sudoers.d/linux-mcp-agent-remediation
sudo visudo -cf /etc/sudoers.d/linux-mcp-agent-remediation
```

The rule grants the `linux-mcp-agent` service account permission only to invoke:

```text
/opt/linux-mcp-agent-server/.venv/bin/python /opt/linux-mcp-agent-server/scripts/remediation-admin.py approve-shell REQUEST_ID SHA256
```

The CLI independently introspects the bearer token supplied over stdin and verifies that its Keycloak subject is allowlisted. It then asks the host systemd manager to start a one-shot root unit that re-reads and executes the exact stored proposal.

The MCP service remains a dedicated non-root account. To permit the one narrowly allowlisted sudo transition, its systemd unit sets `NoNewPrivileges=false` and does not create a private mount namespace (which would mark mounts `nosuid` and disable sudo's setuid transition). Keep the sudoers entry restricted to the exact `approve-shell` helper; do not add general sudo permissions. Do not broaden this rule to allow generic `approve`, `execute-shell`, `list`, or `reject` commands.

## Keycloak authorization

The approval identity is configured as an explicit subject allowlist rather than a client-wide optional scope. In the Keycloak Admin Console, open **Users**, select the trusted operator account, and copy its immutable **ID** from the Details page. Add that ID to `/etc/linux-mcp-agent/server.env`:

```dotenv
MCP_REMEDIATION_APPROVER_SUBJECTS=KEYCLOAK_USER_ID
```

For multiple trusted operators, separate subject IDs with commas. Ordinary `mcp.read` users can view incidents and submit proposals but cannot execute them. Both the MCP app and the root CLI enforce this allowlist; the root CLI also independently introspects the supplied access token with Keycloak. An empty allowlist disables shell execution.

## Limits

- Proposal script: 12 KB maximum.
- Proposal expiry: the configured remediation request TTL (60–1800 seconds).
- Execution timeout: 120 seconds.
- Captured stdout/stderr: at most 12 KB each.
- A request can be claimed only once. A changed script fails SHA-256 validation.
- The AI worker receives no MCP tools and no journal logs. AI output is untrusted; human review is mandatory.
