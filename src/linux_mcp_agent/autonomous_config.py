"""Private, secret-free configuration for server-side automatic incident triage.

The configuration identifies the Keycloak owner and provider, but never stores
an API key. Hosted credentials remain in the existing AES-GCM credential vault.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_ALLOWED_PROVIDERS = {"gemini", "openai", "openrouter", "anthropic", "ollama"}
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_MAX_CONFIG_BYTES = 16 * 1024


class AutoAnalysisConfigError(ValueError):
    """Raised when automatic-analysis configuration is invalid or unsafe."""


class AutoAnalysisConfigStore:
    """Persist one deployment-wide automation owner and provider selection."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock_path = path.with_name(path.name + ".lock")
        self._thread_lock = threading.RLock()

    def _ensure_parent(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            metadata = self.path.parent.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                raise AutoAnalysisConfigError("Automatic-analysis storage parent must be a directory.")
            if metadata.st_uid != os.geteuid():
                raise AutoAnalysisConfigError("Automatic-analysis storage must be owned by the MCP service account.")
            if stat.S_IMODE(metadata.st_mode) & 0o077:
                os.chmod(self.path.parent, 0o700)
        except OSError as exc:
            raise AutoAnalysisConfigError("Automatic-analysis storage is unavailable.") from exc

    @contextmanager
    def _locked(self) -> Generator[None, None, None]:
        with self._thread_lock:
            self._ensure_parent()
            descriptor = -1
            try:
                descriptor = os.open(
                    self.lock_path,
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
                    raise AutoAnalysisConfigError("Automatic-analysis lock file is unsafe.")
                os.fchmod(descriptor, 0o600)
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError as exc:
                raise AutoAnalysisConfigError("Automatic-analysis configuration is locked or unavailable.") from exc
            finally:
                if descriptor >= 0:
                    os.close(descriptor)

    @staticmethod
    def _validate(value: object) -> dict[str, Any]:
        if not isinstance(value, dict) or value.get("version") != 1:
            raise AutoAnalysisConfigError("Automatic-analysis configuration has an unsupported format.")
        if value.get("enabled") is not True:
            raise AutoAnalysisConfigError("Automatic-analysis configuration is disabled.")
        subject = value.get("subject")
        provider = value.get("provider")
        model = value.get("model")
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise AutoAnalysisConfigError("Automatic-analysis owner is invalid.")
        if not isinstance(provider, str) or provider not in _ALLOWED_PROVIDERS:
            raise AutoAnalysisConfigError("Automatic-analysis provider is invalid.")
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model):
            raise AutoAnalysisConfigError("Automatic-analysis model is invalid.")
        result: dict[str, Any] = {
            "version": 1,
            "enabled": True,
            "subject": subject,
            "provider": provider,
            "model": model,
        }
        if provider == "ollama":
            if "cloud" in model.lower():
                raise AutoAnalysisConfigError("Automatic-analysis Ollama models must be local, not cloud models.")
            base_url = value.get("base_url")
            if not isinstance(base_url, str) or len(base_url) > 256:
                raise AutoAnalysisConfigError("Automatic-analysis Ollama URL is invalid.")
            try:
                parsed = urlsplit(base_url)
            except ValueError:
                raise AutoAnalysisConfigError("Automatic-analysis Ollama URL is invalid.") from None
            if (
                parsed.scheme != "http"
                or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise AutoAnalysisConfigError("Automatic-analysis Ollama URL must use HTTP loopback.")
            result["base_url"] = base_url.rstrip("/")
        created_at = value.get("created_at")
        if not isinstance(created_at, int) or created_at < 0:
            raise AutoAnalysisConfigError("Automatic-analysis timestamp is invalid.")
        result["created_at"] = created_at
        return result

    def load(self) -> dict[str, Any] | None:
        with self._locked():
            return self._load_unlocked()

    def _load_unlocked(self) -> dict[str, Any] | None:
        self._ensure_parent()
        try:
            metadata = self.path.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AutoAnalysisConfigError("Cannot inspect automatic-analysis configuration.") from exc
        if (
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_size > _MAX_CONFIG_BYTES
        ):
            raise AutoAnalysisConfigError("Automatic-analysis configuration must be a private service-owned file.")
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AutoAnalysisConfigError("Automatic-analysis configuration is unreadable or corrupt.") from exc
        return self._validate(raw)

    def _write(self, value: dict[str, Any]) -> None:
        self._ensure_parent()
        encoded = json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(encoded) > _MAX_CONFIG_BYTES:
            raise AutoAnalysisConfigError("Automatic-analysis configuration exceeds the size limit.")
        descriptor = -1
        temporary_path: Path | None = None
        try:
            descriptor, raw_path = tempfile.mkstemp(
                prefix=".auto-analysis-", suffix=".tmp", dir=self.path.parent
            )
            temporary_path = Path(raw_path)
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, self.path)
            temporary_path = None
            directory_fd = os.open(
                self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            raise AutoAnalysisConfigError("Cannot safely persist automatic-analysis configuration.") from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def enable(
        self,
        subject: str,
        provider: str,
        model: str,
        *,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise AutoAnalysisConfigError("A valid Keycloak account is required.")
        value: dict[str, Any] = {
            "version": 1,
            "enabled": True,
            "subject": subject,
            "provider": provider,
            "model": model,
            "created_at": int(time.time()),
        }
        if base_url is not None:
            value["base_url"] = base_url
        validated = self._validate(value)
        with self._locked():
            existing = self._load_unlocked()
            if existing is not None and existing["subject"] != subject:
                raise AutoAnalysisConfigError(
                    "Automatic incident analysis is already managed by another Keycloak account. Disable it with that account first."
                )
            self._write(validated)
        return validated

    def disable(self, subject: str) -> bool:
        with self._locked():
            existing = self._load_unlocked()
            if existing is None:
                return False
            if existing["subject"] != subject:
                raise AutoAnalysisConfigError(
                    "Only the Keycloak account that enabled automatic analysis can disable it."
                )
            self.path.unlink(missing_ok=True)
            directory_fd = os.open(
                self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return True
