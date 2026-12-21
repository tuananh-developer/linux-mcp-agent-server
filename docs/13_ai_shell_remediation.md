# AI-proposed shell remediation

The automatic incident worker may attach one optional fenced `bash`/`sh` block to its analysis when the configured telemetry supports a concrete repair. It never executes the block.

## Approval flow

1. The incident card displays the complete proposal. Read the entire script before proceeding.
2. **Create request** stores the exact script, reason, requester, expiry and SHA-256 under the service-private remediation request directory.
3. **Duyệt và thực thi bằng quyền root** asks for browser confirmation and calls the `approve_shell_remediation` MCP tool.
4. The tool requires the `mcp.remediate.approve` scope, then invokes only the root CLI's `approve-shell` subcommand through non-interactive sudo.
5. The root CLI verifies the request owner, permissions, expiry, one-time state and exact SHA-256 before running the stored script. It records the script hash, exit code and bounded output in the root-owned remediation audit log.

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
/opt/linux-mcp-agent-server/scripts/remediation-admin.py approve-shell REQUEST_ID SHA256
```

The CLI validates both positional arguments and re-reads the immutable stored proposal. Do not broaden this rule to allow the generic `approve`, `list`, or `reject` commands.

## Keycloak authorization

Create/grant the `mcp.remediate.approve` scope only to trusted operator/admin identities and ensure it is included in their access tokens. The Dashboard's approval tool rejects tokens without this exact scope. Ordinary `mcp.read` access can view incidents and submit proposals but cannot execute them.

## Limits

- Proposal script: 12 KB maximum.
- Proposal expiry: the configured remediation request TTL (60–1800 seconds).
- Execution timeout: 120 seconds.
- Captured stdout/stderr: at most 12 KB each.
- A request can be claimed only once. A changed script fails SHA-256 validation.
- The AI worker receives no MCP tools and no journal logs. AI output is untrusted; human review is mandatory.
