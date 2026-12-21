# Security threat model

## Assets and trust boundaries

Assets: system telemetry, journal content, OAuth tokens and client secrets, Keycloak signing keys, Caddy internal CA private key, MCP configuration. Boundaries: Agent/Client to LAN reverse proxy; Caddy to loopback services; MCP process to Linux kernel/filesystem/journald; systemd manager to service identity.

## Required controls

- Non-root service account; systemd sandboxing; backend and Keycloak bind to loopback; PostgreSQL private Docker network.
- Only Caddy TCP 443 is reachable from LAN. Caddy has exact host/path allowlists; Keycloak admin UI/API is local-only.
- TLS chain must be trusted by clients. Caddy internal CA root certificate may be distributed, but its private key must never leave the server.
- OAuth access tokens are introspected through the private loopback Keycloak listener; validate `active`, exact `iss`, mandatory `exp`, optional `nbf`, exact MCP `aud`/resource and base scope `mcp.read`. The authorization server validates its own token signatures before returning an active introspection response.
- Log tool additionally requires `mcp.logs.read`; no tokens/secrets in logs.
- Logs are untrusted data; output size, lines and timeout are bounded, and common credential patterns are redacted. Do not send raw logs to a remote LLM.
- No arbitrary shell execution. `journalctl` receives server-owned argv with `shell=False`; paths and units are server allowlisted.
- The MCP process may only create pending, bounded recovery proposals. A separate root-only CLI performs an exact allowlisted service start/restart or rotated-log cleanup after an administrator types an action-specific confirmation; no sudo rule or mutation privilege is granted to the daemon.
- Recovery policy is a root-owned file readable but not writable by the MCP service account. Every action allowlist defaults to empty. Protected service units include SSH, the MCP service, networking, D-Bus, journald and Docker/container runtimes.
- Rotated-log cleanup is limited to exact administrator-configured directories below `/var/log`, never the journal tree or a broad parent directory. The target directory must be root-owned, not group/world writable and free of symlinked path components. Only direct-child, root-owned, non-writable regular files with recognized rotated-log names older than the administrator minimum age are eligible. File-count limits are enforced before deletion; active logs, symlinks, nested directories and arbitrary paths are excluded.
- Every request has a random identifier, short expiry, private service-owned file and root-owned single-use claim. Approval displays the target scope; cleanup additionally displays candidate count/bytes and requires an exact typed confirmation. A root-owned audit record captures the action and outcome.
- Requests use unpredictable IDs, private 0600 files in a 0700 service-owned directory, a bounded queue, a short expiry, schema/owner checks and one-time root-owned claim markers. The CLI verifies systemd reports the service active after restart and writes a root-owned audit record.
- Input limits and error messages avoid leaking internal host details.

## STRIDE summary

| Threat | Control | Evidence |
|---|---|---|
| Spoofing | TLS + OAuth issuer/audience/scope validation | Auth integration tests |
| Tampering | HTTPS + SDK schema validation + allowlists | Input and TLS tests |
| Repudiation | Minimal structured logs with non-secret client ID | Audit review |
| Information disclosure | Bounded allowlisted logs, no command line/env, secret redaction | Log tests |
| Denial of service | Bounded line count, byte output, process sampling, journal timeout | Performance tests |
| Elevation of privilege | Non-root MCP daemon; proposal-only MCP tools; root-only CLI with exact service/directory allowlists, bounded cleanup, interactive one-time approval and audit | Remediation unit tests and deployment inspection |

## Residual risks

Membership in `systemd-journal` can grant broader journal read access than the MCP aliases expose. The administrator approval CLI is a separate local trust boundary; anyone with root access can still perform arbitrary host administration outside the MCP application. Keycloak Resource Indicators is experimental in the pinned release. Caddy's internal CA root must be trusted by every client. LAN firewall rules must restrict exposure to the demo subnet/client IP. These risks are documented and must be considered in the final presentation.
