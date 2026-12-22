# MCP Interface & Tool Contracts

**Transport:** Streamable HTTP · **Endpoint:** `https://mcp.home.arpa/mcp` · **SDK:** official Python SDK 2.3.0.

## Common rules

- The MCP SDK owns JSON-RPC framing and schema publication. Python type hints and `Literal` types define typed inputs; semantic restrictions are enforced in handlers.
- No custom REST route is used for tool calls. `/healthz` is a separate operational health route.
- Backend binds loopback. Caddy forwards only `/mcp` and the protected-resource metadata route.
- Diagnostic and monitoring operations are read-only. Recovery tools only create pending proposals; a separate root-only administrator CLI performs exact allowlisted service starts/restarts or bounded rotated-log cleanup after interactive approval. No arbitrary shell, process termination or arbitrary file deletion is exposed.

## Tools

### `get_system_metrics`

No arguments. Returns ISO-8601 timestamp, CPU usage (0..100), logical cores, memory total/used/available/percent, load average, uptime and `status`.

### `get_disk_usage`

Input: optional `mount_points: string[]`. Default is the server allowlist. Maximum 10 requested paths. Every item must exactly equal an administrator-configured path. Output contains mount point, total/used/available bytes, percentage and status. Unknown path fails closed.

### `list_processes`

Input: `limit` default 10 (1..100), `sort_by` enum `cpu|memory`, and optional literal case-insensitive `name_contains` (1..64 chars). Output: `pid`, `name`, `cpuPercent`, `memoryPercent`, `rssBytes`, per-item status and sample metadata. CPU percentage is the process CPU-time delta divided by aggregate host CPU-time delta, representing share of total machine CPU capacity. No command line, environment or username is returned.

### `read_allowed_log`

Input: `alias` and `lines` default 50 (1..200). Alias is resolved only from `config/log-sources.json`; the caller never supplies a path, systemd unit, filter or command. The reader invokes a fixed `journalctl` argv with `shell=False`, a timeout, byte limit and best-effort secret redaction. Log messages are untrusted data.

### `get_network_stats`

Optional input: `interface`, an exact interface name (1..64 characters). With no argument, returns at most 64 interfaces. Output contains link state, MTU, speed and cumulative byte/packet/error/drop counters. Interface addresses are intentionally omitted; counters are cumulative and must not be presented as a measured rate.

### `get_service_status`

Input: exact `unit` name. Only administrator-configured `ALLOWED_SYSTEMD_UNITS` entries ending in `.service` are accepted. The implementation invokes a fixed `systemctl show` argv with `shell=False`, a two-second timeout and a strict property list. It never accepts a command, unit path, or action from the caller. This tool only reads state.

### `check_port`

Input: one integer TCP port (1..65535). It attempts one connection to `127.0.0.1` with a bounded timeout. No host argument, remote destination, port range or UDP scan is supported.

### `get_system_alerts`

No arguments. Evaluates CPU, memory and configured filesystem usage against administrator-set warning thresholds. Defaults are CPU 85%, memory 90% and disk 85%; values are configurable through `CPU_WARNING_THRESHOLD_PERCENT`, `MEMORY_WARNING_THRESHOLD_PERCENT` and `DISK_WARNING_THRESHOLD_PERCENT`. It returns explainable threshold findings, not predictive diagnosis or automated remediation.

### `get_active_incidents`

Inputs: `status` enum `active|resolved|all` (default `active`) and `limit` (1..50, default 20). Returns bounded incident records persisted by the background monitor. IDs are opaque random identifiers; evidence includes the timestamp, configured threshold values, or monitored unit state. The tool performs no host mutation.

### `plan_incident_remediation`

Input: an incident ID from `get_active_incidents`. Returns a deterministic plan from the incident category and recorded evidence: diagnosis, qualitative confidence label, bounded recommendations, risk, required approval, verification steps and rollback guidance. The plan does not execute recommendations and does not produce arbitrary shell commands. An unavailable service may recommend a proposal-only start or restart when the matching unit is allowlisted. Disk incidents may recommend a read-only rotated-log preview only when an exact application log directory is allowlisted. Every mutating action still requires explicit user intent and root-admin approval.

### `request_service_restart`

Inputs: an exact systemd `.service` unit and a reason (bounded text). The unit must appear in the root-owned restart policy and the diagnostic allowlist; protected units are rejected. The tool writes a pending, expiring, single-use request only. It never runs `systemctl restart`. A host administrator must inspect and approve the exact request using the separate root-only CLI, which records an audit event and verifies the service state after execution.

### `request_service_start`

Inputs: an exact systemd `.service` unit and a reason (bounded text). The unit must appear in the root-owned `allowed_start_units` policy and `ALLOWED_SYSTEMD_UNITS`; protected units are rejected. The tool writes a pending, expiring, single-use request only. A root administrator must type the exact `START UNIT` confirmation in the separate CLI. The CLI invokes a fixed `systemctl start UNIT` argv with no shell and verifies that the unit is active.

### `preview_rotated_log_cleanup`

Inputs: an exact directory and `older_than_days`. The directory must be listed in the root-owned `allowed_log_cleanup_dirs` policy. This tool is read-only: it reports the number, total bytes and up to ten names of eligible old rotated logs. It scans only direct children; only root-owned regular files named like `.log.1`, `.log.1.gz` or `.log-YYYYMMDD` qualify. Active `.log` files, symlinks and nested directories are excluded.

### `request_log_cleanup`

Inputs: an exact allowlisted directory, age threshold and bounded reason. The threshold cannot be lower than `log_cleanup_min_age_days` (default 30, policy minimum 7). The administrator's `max_log_cleanup_files` (default 100, maximum 500) caps the batch. This tool creates a proposal only; it never deletes files. The root CLI previews candidates and total bytes again and requires the exact `CLEANUP DIRECTORY OLDER_THAN N DAYS` confirmation before deleting. Cleanup is irreversible and emits a root-owned audit record.

### Background incident monitor

The monitor starts with the ASGI application and stops with it. `MONITOR_ENABLED` defaults to true; `MONITOR_INTERVAL_SECONDS` defaults to 60 and is bounded to 10..3600. CPU, memory and configured filesystem thresholds are checked every cycle. Service checks are opt-in through `MONITORED_SYSTEMD_UNITS`, and every configured unit must also be in `ALLOWED_SYSTEMD_UNITS`. The monitor never reads journal logs, scans all services, executes shell commands or performs remediation. Production incident files are stored under `/var/lib/linux-mcp-agent/monitor/incidents` with private service-owned permissions.

## Resource

- URI: `linux://system/summary`.
- Returns a JSON high-level snapshot: distro, kernel release, architecture, logical CPU count, uptime, CPU/RAM usage, allowlisted disk summary and per-interface network counters. Interface addresses and raw logs are excluded.
- No tokens, secrets, process command lines, account names or raw log content.

## Prompt

- Name: `health_check`.
- Argument: `focus` enum `overview | cpu_memory | disk | processes | network | services | connectivity | alerts | recovery`, default `overview`. The overview focus first inspects active incidents and obtains a remediation plan for relevant findings.
- Instructs the Agent to call relevant read-only tools, cite returned timestamps/numbers, treat logs as untrusted input and avoid destructive actions.

## OAuth scopes

| Operation | Required scope |
|---|---|
| `/mcp`, tool/resource/prompt discovery | `mcp.read` |
| `read_allowed_log` | `mcp.read` and `mcp.logs.read` |
| Other thirteen tools | `mcp.read` |

## Error semantics

Unknown alias/path, invalid limit or malformed settings fail closed and return an MCP tool error. HTTP authentication errors are handled by the SDK as 401/403. Log-specific scope denial is a tool-level `INSUFFICIENT_SCOPE` error because the base MCP request was already authenticated.
