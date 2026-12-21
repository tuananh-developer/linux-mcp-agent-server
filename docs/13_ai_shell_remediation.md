# AI-proposed shell remediation

The automatic incident worker attaches one fenced `bash`/`sh` proposal to each supported incident. When evidence supports a concrete repair, the AI may propose a bounded repair command or multi-step script. When the root cause is uncertain or the AI omits a valid command, the server supplies a deterministic read-only diagnostic command based only on allowlisted incident telemetry. A one-line shell command is valid; it does not need to be a multi-line script. No proposal is executed automatically.

## Approval flow

1. The incident card displays the complete command or script. Read it before proceeding.
2. One **Duyệt và thực thi** click asks for confirmation, creates a one-time request containing the exact command, requester, expiry and SHA-256, then waits while the privileged executor runs it. The button shows a spinner and the Dashboard displays the exit code, stdout and stderr when it finishes.
3. The Dashboard sends a same-origin HTTPS request to `/dashboard/api/remediation/approve`. This is an HTTP route, not an MCP tool, so the Chat/agent cannot approve or execute commands.
4. The endpoint validates browser Origin, Keycloak bearer token and the operator subject allowlist. It invokes only the root CLI's `approve-shell` subcommand through non-interactive sudo. The root CLI independently introspects the token and checks the same allowlist.
5. The root CLI launches a one-shot host-level systemd unit. The unit re-reads the request, verifies ownership, permissions, expiry, single-use state and exact SHA-256, then executes the exact stored command and records the result in the root-owned audit log.
6. After every execution, the Dashboard sends the bounded result to the configured AI provider. The output is treated as untrusted data and common secret formats are redacted. The follow-up prompt explicitly includes exit status, stdout and stderr, and asks for one JSON object with exactly `analysis` and `script` string fields. The parser also accepts exactly one legacy fenced `bash`/`sh` block for compatibility. If the model returns an invalid format or repeats the previous command, the server retries generation up to three times total using the same execution evidence. The Dashboard refreshes to show a valid next proposal. **The next command is never executed automatically: every iteration requires another explicit operator approval.**

If all generation attempts fail, the exact previous command stays marked as executed and cannot be approved again. The sanitized bounded execution result is retained with the failed follow-up status. An approved operator can click **Yêu cầu AI phân tích lại** to retry analysis of that saved result; this does not execute the old command again. Incidents recorded by older releases can be retried from their stored compact execution summary when available; because that legacy summary is truncated, the AI is told to treat it as partial evidence rather than a complete log.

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
- The initial AI worker and follow-up analyzer receive no MCP tools. Follow-up analysis receives only bounded execution output from an approved command, with common secret patterns redacted.
- Each incident allows at most six follow-up proposal rounds. Every command is separately approved; no AI-generated follow-up runs automatically.
