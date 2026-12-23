"""Bounded, administrator-allowlisted readers for journald and file logs."""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(
        r'(?i)("?[\w.-]*(?:password|passwd|secret|token|client_secret|access_token|refresh_token|api[_-]?key)[\w.-]*"?\s*[=:]\s*)"?[^\s",;]+"?'
    ),
    re.compile(r"(?i)(https?://[^/\s:@]+:)[^@\s/]+(@)"),
)
_MAX_ALIASES_PER_SEARCH = 10
_MAX_FILE_LINE_CHARS = 4096


class LogReadError(RuntimeError):
    """Safe-to-display error from the configured log reader."""


@dataclass(frozen=True, slots=True)
class LogSource:
    """One server-configured log source. Paths and units never come from a client."""

    kind: Literal["journald", "file"]
    unit: str | None = None
    path: str | None = None


def run_journalctl_bounded(
    args: list[str],
    *,
    timeout_seconds: float,
    max_output_bytes: int,
) -> tuple[str, bool, int]:
    """Read a bounded stdout stream and enforce a wall-clock timeout on Linux."""
    try:
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            close_fds=True,
            shell=False,
        )
    except OSError as exc:
        raise LogReadError("journalctl could not be started") from exc

    if process.stdout is None:
        process.kill()
        process.wait()
        raise LogReadError("journalctl stdout pipe could not be opened")

    chunks: list[bytes] = []
    captured = 0
    truncated = False
    deadline = time.monotonic() + timeout_seconds
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Journal query exceeded its configured time limit")
                ready = selector.select(remaining)
                if not ready:
                    if process.poll() is not None:
                        break
                    continue
                chunk = os.read(process.stdout.fileno(), min(8192, max_output_bytes + 1 - captured))
                if not chunk:
                    break
                chunks.append(chunk)
                captured += len(chunk)
                if captured > max_output_bytes:
                    truncated = True
                    process.terminate()
                    break

        if truncated:
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Journal query exceeded its configured time limit")
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("Journal query exceeded its configured time limit") from exc
    except TimeoutError:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise
    except OSError as exc:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise LogReadError("journalctl output could not be read") from exc
    finally:
        process.stdout.close()

    return b"".join(chunks).decode("utf-8", errors="replace"), truncated, int(process.returncode or 0)


def load_log_sources(path: Path) -> dict[str, LogSource]:
    """Load legacy unit aliases and typed journald/file aliases from an admin-owned JSON file."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LogReadError("Log source configuration file was not found") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise LogReadError("Log source configuration is unreadable or invalid JSON") from exc
    if not isinstance(raw, dict) or not raw or not all(isinstance(key, str) for key in raw):
        raise LogReadError("Log source configuration must be a non-empty string-keyed JSON object")
    raw_sources = cast(dict[str, object], raw)

    sources: dict[str, LogSource] = {}
    for alias, raw_config in raw_sources.items():
        if not _ALIAS_RE.fullmatch(alias):
            raise LogReadError("Log source configuration contains an invalid alias")
        if not isinstance(raw_config, dict):
            raise LogReadError(f"Log source '{alias}' must be an object")
        config_object = cast(dict[str, object], raw_config)

        # Backwards compatibility: the previous schema was {"alias": {"unit": "x.service"}}.
        source_type = config_object.get("type", "journald" if "unit" in config_object else None)
        if source_type == "journald":
            if set(config_object) - {"type", "unit"}:
                raise LogReadError(f"Journald source '{alias}' contains unsupported fields")
            raw_unit: object = config_object.get("unit")
            unit: str | None
            if raw_unit is None:
                unit = None
            elif isinstance(raw_unit, str) and _UNIT_RE.fullmatch(raw_unit) and raw_unit.endswith(".service"):
                unit = raw_unit
            else:
                raise LogReadError(f"Journald source '{alias}' has an invalid systemd unit")
            sources[alias] = LogSource(kind="journald", unit=unit)
        elif source_type == "file":
            if set(config_object) != {"type", "path"}:
                raise LogReadError(f"File source '{alias}' must define only type and path")
            raw_path: object = config_object.get("path")
            if (
                not isinstance(raw_path, str)
                or not raw_path
                or len(raw_path) > 4096
                or "\x00" in raw_path
                or not Path(raw_path).is_absolute()
                or ".." in Path(raw_path).parts
            ):
                raise LogReadError(f"File source '{alias}' must use an absolute path without traversal")
            sources[alias] = LogSource(kind="file", path=raw_path)
        else:
            raise LogReadError(f"Log source '{alias}' has an unsupported type")
    return sources


def _normalize_source(source: LogSource | str) -> LogSource:
    """Keep direct callers using the old alias-to-unit mapping working."""
    if isinstance(source, LogSource):
        return source
    if _UNIT_RE.fullmatch(source) and source.endswith(".service"):
        return LogSource(kind="journald", unit=source)
    raise LogReadError("Configured log source is invalid")


def _redact(message: str) -> str:
    value = message
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 1:
            value = pattern.sub(r"\1[REDACTED]", value)
        else:
            value = pattern.sub(r"\1[REDACTED]\2", value)
    return value


def _parse_entry(line: str) -> dict[str, Any] | None:
    try:
        entry_object: object = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry_object, dict) or not all(isinstance(key, str) for key in entry_object):
        return None
    entry = cast(dict[str, object], entry_object)
    raw_ts = entry.get("__REALTIME_TIMESTAMP")
    timestamp = None
    if isinstance(raw_ts, str) and raw_ts.isdigit() and len(raw_ts) <= 20:
        try:
            timestamp = datetime.fromtimestamp(int(raw_ts) / 1_000_000, UTC).isoformat()
        except (OSError, OverflowError, ValueError):
            timestamp = None
    raw_priority = entry.get("PRIORITY")
    priority: int | None = None
    if isinstance(raw_priority, (str, int, float)) and not isinstance(raw_priority, bool):
        try:
            priority = int(raw_priority)
        except (TypeError, ValueError, OverflowError):
            priority = None
    raw_message: object = entry.get("MESSAGE", "")
    message = raw_message if isinstance(raw_message, str) else "[non-text journal message omitted]"
    return {"timestamp": timestamp, "priority": priority, "message": _redact(message)}


def _read_file_log(path: str, lines: int, max_output_bytes: int) -> dict[str, Any]:
    """Tail a single configured regular file without following a final-component symlink."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {13, 1}:
            raise LogReadError("Configured log file is not readable by the MCP service account") from exc
        raise LogReadError("Configured log file could not be opened") from exc

    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise LogReadError("Configured log path is not a regular file")
        start = max(0, metadata.st_size - max_output_bytes)
        os.lseek(descriptor, start, os.SEEK_SET)
        raw = os.read(descriptor, max_output_bytes)
    except OSError as exc:
        raise LogReadError("Configured log file could not be read") from exc
    finally:
        os.close(descriptor)

    raw_lines = raw.splitlines()
    truncated = start > 0
    if truncated and raw_lines:
        # The first bytes may start in the middle of a line.
        raw_lines = raw_lines[1:]
    selected = raw_lines[-lines:]
    entries = [
        {
            "timestamp": None,
            "priority": None,
            "message": _redact(line.decode("utf-8", errors="replace")[:_MAX_FILE_LINE_CHARS]),
        }
        for line in selected
        if line
    ]
    return {
        "sourceType": "file",
        "linesReturned": len(entries),
        "truncated": truncated or len(raw_lines) > lines,
        "content": entries,
        "status": "partial" if truncated or len(raw_lines) > lines else "ok",
    }


def read_allowed_log(
    alias: str,
    lines: int,
    *,
    sources: Mapping[str, LogSource | str],
    journalctl_path: str = "/usr/bin/journalctl",
    timeout_seconds: float = 1.5,
    max_output_bytes: int = 65536,
) -> dict[str, Any]:
    """Read recent records from one server-configured alias only."""
    if alias not in sources:
        raise PermissionError("Log alias is not allowlisted")
    if isinstance(lines, bool) or not 1 <= lines <= 200:
        raise ValueError("lines must be between 1 and 200")
    source = _normalize_source(sources[alias])

    if source.kind == "file":
        if source.path is None:
            raise LogReadError("Configured file source has no path")
        result = _read_file_log(source.path, lines, max_output_bytes)
        return {"logName": alias, **result}

    executable = shutil.which(journalctl_path)
    if executable is None:
        raise LogReadError("journalctl executable is unavailable")
    args = [
        executable,
        "--no-pager",
        "--output=json",
        "--output-fields=__REALTIME_TIMESTAMP,PRIORITY,MESSAGE",
    ]
    if source.unit is not None:
        args.extend(["--unit", source.unit])
    args.extend(["--lines", str(lines)])
    output, output_truncated, return_code = run_journalctl_bounded(
        args,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
    )
    if return_code != 0 and not output_truncated:
        raise LogReadError("journalctl returned an error; verify the source and service permissions")

    entries = [entry for line in output.splitlines() if (entry := _parse_entry(line)) is not None]
    serialized = json.dumps(entries, ensure_ascii=False).encode("utf-8")
    truncated = output_truncated or len(serialized) > max_output_bytes
    if truncated:
        bounded: list[dict[str, Any]] = []
        used = 2
        for entry in entries:
            encoded = json.dumps(entry, ensure_ascii=False).encode("utf-8")
            if used + len(encoded) + 1 > max_output_bytes:
                break
            bounded.append(entry)
            used += len(encoded) + 1
        entries = bounded
    return {
        "logName": alias,
        "sourceType": "systemd-journal",
        "unit": source.unit,
        "linesReturned": len(entries),
        "truncated": truncated,
        "content": entries,
        "status": "partial" if truncated else "ok",
    }


def search_allowed_logs(
    aliases: list[str] | None,
    query: str | None,
    lines_per_source: int,
    *,
    sources: Mapping[str, LogSource | str],
    journalctl_path: str = "/usr/bin/journalctl",
    timeout_seconds: float = 1.5,
    max_output_bytes: int = 65536,
) -> dict[str, Any]:
    """Search a bounded sample from selected or all configured aliases."""
    if isinstance(lines_per_source, bool) or not 1 <= lines_per_source <= 200:
        raise ValueError("lines_per_source must be between 1 and 200")
    if aliases is None:
        selected_aliases = sorted(sources)
    else:
        if not 1 <= len(aliases) <= _MAX_ALIASES_PER_SEARCH:
            raise ValueError(f"aliases must contain between 1 and {_MAX_ALIASES_PER_SEARCH} configured names")
        if any(not _ALIAS_RE.fullmatch(alias) for alias in aliases):
            raise ValueError("aliases contains an invalid name")
        if len(set(aliases)) != len(aliases):
            raise ValueError("aliases must not contain duplicates")
        selected_aliases = aliases
    if not selected_aliases:
        raise LogReadError("No log sources are configured")
    if len(selected_aliases) > _MAX_ALIASES_PER_SEARCH:
        raise ValueError(f"At most {_MAX_ALIASES_PER_SEARCH} log sources can be searched at once")
    if any(alias not in sources for alias in selected_aliases):
        raise PermissionError("One or more log aliases are not allowlisted")
    if query is not None:
        if len(query) > 160 or any(ord(char) < 32 for char in query):
            raise ValueError("query must be at most 160 printable characters")
        query = query.strip()
        if not query:
            query = None

    per_source_budget = max(1024, max_output_bytes // len(selected_aliases))
    source_summaries: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    total_truncated = False

    for alias in selected_aliases:
        try:
            result = read_allowed_log(
                alias,
                lines_per_source,
                sources=sources,
                journalctl_path=journalctl_path,
                timeout_seconds=timeout_seconds,
                max_output_bytes=min(max_output_bytes, per_source_budget),
            )
        except (LogReadError, PermissionError, TimeoutError, ValueError) as exc:
            errors.append({"alias": alias, "error": str(exc)[:240]})
            continue
        entries_value: object = result.get("content", [])
        entries: list[object] = entries_value if isinstance(entries_value, list) else []
        source_count = 0
        for entry in entries:
            if not isinstance(entry, dict) or not all(isinstance(key, str) for key in entry):
                continue
            entry_data = cast(dict[str, Any], entry)
            message = entry_data.get("message")
            if not isinstance(message, str):
                continue
            if query is not None and query.casefold() not in message.casefold():
                continue
            matches.append({"alias": alias, **entry_data})
            source_count += 1
        source_summaries.append({
            "alias": alias,
            "sourceType": result.get("sourceType", "unknown"),
            "entriesRead": len(entries),
            "matches": source_count,
            "truncated": result.get("truncated") is True,
        })
        total_truncated = total_truncated or result.get("truncated") is True

    bounded_matches: list[dict[str, Any]] = []
    used_bytes = 0
    for entry in matches:
        encoded = json.dumps(entry, ensure_ascii=False).encode("utf-8")
        if used_bytes + len(encoded) + 1 > max_output_bytes:
            total_truncated = True
            break
        bounded_matches.append(entry)
        used_bytes += len(encoded) + 1

    return {
        "sourcesSearched": [item["alias"] for item in source_summaries],
        "sourceSummaries": source_summaries,
        "query": query,
        "matchesReturned": len(bounded_matches),
        "matches": bounded_matches,
        "errors": errors,
        "truncated": total_truncated or bool(errors),
        "status": "partial" if total_truncated or errors else "ok",
    }
