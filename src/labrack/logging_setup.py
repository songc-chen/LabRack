"""Stdlib-only structured logging setup and secret redaction for LabRack services."""

from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, TextIO

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
DEFAULT_BACKUP_COUNT = 5

_HANDLER_MARKER = "_labrack_managed_handler"
_FILTER_MARKER = "_labrack_redacting_filter"

_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+([A-Za-z0-9._~+/=-]{4,})")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b(Cookie|Set-Cookie)\s*:\s*([^\r\n]+)")
_SESSION_COOKIE_RE = re.compile(
    r"(?i)\b(labrack_session|lab_helper_session|labgpu_session)=([^;\s,'\"]+)"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b("
    r"hmac_secret|agent_token|bearer_token|api_token|access_token|"
    r"bot_token|context_token|qrcode|"
    r"client_secret|webhook_secret|session_secret|"
    r"labrack_hmac_secret|lab_helper_hmac_secret|labgpu_hmac_secret|"
    r"labrack_agent_token[a-z0-9_]*|labgpu_agent_token[a-z0-9_]*"
    r")\s*([=:])\s*(['\"]?)([^\s'\",;\]})&]+)\3"
)

_SECRET_ENV_SUBSTRINGS = (
    "HMAC_SECRET",
    "AGENT_TOKEN",
    "WEBHOOK_SECRET",
    "SESSION_SECRET",
)


def _collect_runtime_secrets(extra_secrets: Sequence[str] = ()) -> List[str]:
    """Collect active secret values from environment variables and explicit hints."""
    values: List[str] = []
    seen = set()

    def _add(raw: Optional[str]) -> None:
        if not raw:
            return
        cleaned = raw.strip()
        if len(cleaned) >= 4 and cleaned not in seen:
            seen.add(cleaned)
            values.append(cleaned)

    for secret in extra_secrets:
        _add(secret)

    for env_key, env_val in os.environ.items():
        upper_key = env_key.upper()
        if any(marker in upper_key for marker in _SECRET_ENV_SUBSTRINGS):
            _add(env_val)

    # Replace longer secrets first to avoid partial masking artifacts.
    values.sort(key=len, reverse=True)
    return values


def redact_secrets(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Redact Bearer tokens, session cookies, and HMAC/agent secrets from log text."""
    if not text:
        return text

    redacted = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    redacted = _COOKIE_HEADER_RE.sub(r"\1: [REDACTED]", redacted)
    redacted = _SESSION_COOKIE_RE.sub(r"\1=[REDACTED]", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1\2\3[REDACTED]\3", redacted)

    for secret in _collect_runtime_secrets(extra_secrets):
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class _SecretRedactingFilter(logging.Filter):
    """Sanitizes formatted log messages in-place before dispatch to handlers."""

    def __init__(self, extra_secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in extra_secrets if s and s.strip())
        setattr(self, _FILTER_MARKER, True)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never drop records on bad format args
            message = str(record.msg)
        redacted = redact_secrets(message, extra_secrets=self._extra_secrets)
        if redacted != message or record.args:
            record.msg = redacted
            record.args = ()
        return True


class _SecretRedactingFormatter(logging.Formatter):
    """Applies standard timestamp/level/logger format and redacts secrets including tracebacks."""

    def __init__(
        self,
        fmt: str = LOG_FORMAT,
        *,
        extra_secrets: Sequence[str] = (),
    ) -> None:
        super().__init__(fmt)
        self._extra_secrets = tuple(s for s in extra_secrets if s and s.strip())

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return redact_secrets(formatted, extra_secrets=self._extra_secrets)


def _resolve_log_level(raw_level: Optional[str]) -> tuple[int, Optional[str]]:
    level_name = (
        raw_level
        if raw_level is not None
        else os.environ.get("LABRACK_LOG_LEVEL", DEFAULT_LOG_LEVEL)
    )
    cleaned = str(level_name or DEFAULT_LOG_LEVEL).strip().upper()
    if not cleaned:
        return logging.INFO, None
    numeric = getattr(logging, cleaned, None)
    if isinstance(numeric, int):
        return numeric, None
    return logging.INFO, cleaned


def _remove_managed_handlers(target_logger: logging.Logger) -> None:
    for handler in list(target_logger.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            target_logger.removeHandler(handler)
            try:
                handler.flush()
            except Exception:  # noqa: BLE001
                pass
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass


def _remove_managed_filters(target_logger: logging.Logger) -> None:
    for flt in list(target_logger.filters):
        if getattr(flt, _FILTER_MARKER, False):
            target_logger.removeFilter(flt)


def _has_managed_handler(target_logger: logging.Logger) -> bool:
    return any(
        getattr(handler, _HANDLER_MARKER, False) for handler in target_logger.handlers
    )


def configure_logging(
    *,
    level: Optional[str] = None,
    log_file: Optional[str | Path] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    extra_secrets: Iterable[str] = (),
    stream: Optional[TextIO] = None,
) -> logging.Logger:
    """Configure the unified ``labrack`` logger with stderr and optional rotating file output.

    - Logs formatted ``%(asctime)s %(levelname)s %(name)s %(message)s`` records to ``stderr``
      (captured by systemd journald).
    - When ``log_file`` or ``LABRACK_LOG_FILE`` is set, attaches a stdlib
      ``RotatingFileHandler`` (default 10 MB x 5, UTF-8). If the file path is not
      writable, logs a warning to ``stderr`` and degrades gracefully without raising.
    - Redacts Bearer tokens, session cookies, and HMAC/agent secrets automatically.
    """
    target_logger = logging.getLogger("labrack")
    resolved_level, invalid_level_name = _resolve_log_level(level)
    secrets_tuple = tuple(s for s in extra_secrets if s and s.strip())

    _remove_managed_handlers(target_logger)
    _remove_managed_filters(target_logger)

    target_logger.setLevel(resolved_level)
    redacting_filter = _SecretRedactingFilter(extra_secrets=secrets_tuple)
    target_logger.addFilter(redacting_filter)

    formatter = _SecretRedactingFormatter(LOG_FORMAT, extra_secrets=secrets_tuple)

    stderr_handler = logging.StreamHandler(stream or sys.stderr)
    stderr_handler.setLevel(resolved_level)
    stderr_handler.setFormatter(formatter)
    stderr_handler.addFilter(redacting_filter)
    setattr(stderr_handler, _HANDLER_MARKER, True)
    target_logger.addHandler(stderr_handler)

    resolved_file: Optional[str]
    if log_file is not None:
        resolved_file = str(log_file).strip() or None
    else:
        resolved_file = os.environ.get("LABRACK_LOG_FILE", "").strip() or None

    file_error: Optional[OSError] = None
    if resolved_file:
        try:
            target_path = Path(resolved_file)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                str(target_path),
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setLevel(resolved_level)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redacting_filter)
            setattr(file_handler, _HANDLER_MARKER, True)
            target_logger.addHandler(file_handler)
        except OSError as exc:
            file_error = exc

    setup_logger = logging.getLogger(__name__)
    if invalid_level_name is not None:
        setup_logger.warning(
            "Unknown LABRACK_LOG_LEVEL=%r; defaulting to INFO", invalid_level_name
        )
    if file_error is not None and resolved_file is not None:
        setup_logger.warning(
            "Log file '%s' is not writable (%s); continuing with stderr logging only",
            resolved_file,
            file_error,
        )

    # Suppress routine third-party HTTP request INFO logs (e.g., ephemeral QR query params).
    for noisy_logger in ("httpx", "httpcore"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    return target_logger


def ensure_logging_configured() -> logging.Logger:
    """Configure ``labrack`` logging once if no managed handler is attached yet."""
    target_logger = logging.getLogger("labrack")
    if not _has_managed_handler(target_logger):
        return configure_logging()
    # Suppress routine third-party HTTP request INFO logs (e.g., ephemeral QR query params).
    for noisy_logger in ("httpx", "httpcore"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    return target_logger
