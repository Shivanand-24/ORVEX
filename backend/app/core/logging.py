"""Centralized standard-library logging foundation for ORVEX API and worker runtimes.

Provides:
- ContextVar-based correlation fields (request_id, organization_id, job_id, worker_id, job_type)
- SecretRedactionFilter (messages, structured extras, and exception tracebacks)
- JsonFormatter and RedactingTextFormatter
- Idempotent configure_logging() shared by FastAPI and background worker
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any, Iterator

# ==========================================
# ContextVar Correlation State
# ==========================================

_request_id_var: ContextVar[str | None] = ContextVar("orvex_request_id", default=None)
_organization_id_var: ContextVar[str | None] = ContextVar("orvex_organization_id", default=None)
_job_id_var: ContextVar[str | None] = ContextVar("orvex_job_id", default=None)
_worker_id_var: ContextVar[str | None] = ContextVar("orvex_worker_id", default=None)
_job_type_var: ContextVar[str | None] = ContextVar("orvex_job_type", default=None)

_CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": _request_id_var,
    "organization_id": _organization_id_var,
    "job_id": _job_id_var,
    "worker_id": _worker_id_var,
    "job_type": _job_type_var,
}

# Standard LogRecord attributes excluded from structured JSON `extra` output
_STANDARD_LOG_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
        # Context fields injected explicitly
        "request_id",
        "organization_id",
        "job_id",
        "worker_id",
        "job_type",
    }
)

_SENSITIVE_EXTRA_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "api_key",
        "apikey",
        "gemini_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "auth_secret_key",
        "database_url",
        "sync_database_url",
        "payload",
        "prompt",
        "input_prompt",
        "document_content",
        "raw_content",
    }
)

_MANAGED_HANDLER_ATTR = "_orvex_managed_handler"
VALID_LOG_FORMATS = frozenset({"json", "text"})


def get_request_id() -> str | None:
    return _request_id_var.get()


def get_log_context() -> dict[str, str]:
    """Return active non-empty correlation context fields."""
    ctx: dict[str, str] = {}
    for key, var in _CONTEXT_VARS.items():
        val = var.get()
        if val:
            ctx[key] = val
    return ctx


def set_log_context(**fields: Any) -> dict[str, Token[str | None]]:
    """Bind one or more correlation fields and return reset tokens."""
    tokens: dict[str, Token[str | None]] = {}
    for key, value in fields.items():
        var = _CONTEXT_VARS.get(key)
        if var is None:
            continue
        cleaned = str(value).strip() if value is not None else None
        tokens[key] = var.set(cleaned if cleaned else None)
    return tokens


def reset_log_context(tokens: dict[str, Token[str | None]]) -> None:
    """Safely restore previous ContextVar values from tokens."""
    for key, token in tokens.items():
        var = _CONTEXT_VARS.get(key)
        if var is None:
            continue
        try:
            var.reset(token)
        except ValueError:
            # Guard against mismatched context resets across tasks
            var.set(None)


@contextmanager
def bind_log_context(**fields: Any) -> Iterator[None]:
    """Scoped context manager that binds correlation fields and always resets them."""
    tokens = set_log_context(**fields)
    try:
        yield
    finally:
        reset_log_context(tokens)


# ==========================================
# Secret Redaction
# ==========================================

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer tokens (case-insensitive)
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer [REDACTED]"),
    # PostgreSQL / generic SQL URLs containing credentials
    (
        re.compile(r"(postgres(?:ql)?(?:\+[A-Za-z0-9_]+)?://)[^:\s/@]+:[^@\s]+@"),
        r"\1***:***@",
    ),
    # Google / Gemini API keys
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "[REDACTED_API_KEY]"),
    # OpenAI / Anthropic / common sk- keys
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_API_KEY]"),
    # GitHub tokens & AWS access keys
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    # Generic key=value / key: value secrets
    (
        re.compile(
            r"(?i)\b(api[_-]?key|password|passwd|secret|client[_-]?secret|access[_-]?token|refresh[_-]?token|token|auth[_-]?secret[_-]?key|authorization)\b(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)


def redact_secrets(text: str) -> str:
    """Apply compiled secret redaction patterns to a string safely."""
    if not text:
        return text
    result = text
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def _sanitize_extra_value(key: str, value: Any) -> Any:
    """Keep only JSON-safe primitives and redact sensitive keys/strings."""
    if key.lower() in _SENSITIVE_EXTRA_KEYS:
        return "[REDACTED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_secrets(value)[:500]
    return f"<{type(value).__name__}>"


class SecretRedactionFilter(logging.Filter):
    """Redacts secrets in messages and injects active ContextVar correlation fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_secrets(rendered)
        record.args = ()

        for key, var in _CONTEXT_VARS.items():
            if not getattr(record, key, None):
                val = var.get()
                if val is not None:
                    setattr(record, key, val)
        return True


# ==========================================
# Formatters
# ==========================================


class JsonFormatter(logging.Formatter):
    """Structured single-line JSON formatter with secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_secrets(record.getMessage()),
        }

        for key in _CONTEXT_VARS:
            val = getattr(record, key, None)
            if val:
                payload[key] = str(val)

        extras: dict[str, Any] = {}
        for key, value in record.__dict__.items():
            if key in _STANDARD_LOG_ATTRS or key.startswith("_"):
                continue
            extras[key] = _sanitize_extra_value(key, value)
        if extras:
            payload["extra"] = extras

        if record.exc_info:
            tb = self.formatException(record.exc_info)
            payload["exception"] = redact_secrets(tb)
        elif record.exc_text:
            payload["exception"] = redact_secrets(record.exc_text)

        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


class RedactingTextFormatter(logging.Formatter):
    """Human-readable formatter with consistent context prefix and redacted tracebacks."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        ctx_parts = [
            f"{k}={getattr(record, k)}"
            for k in _CONTEXT_VARS
            if getattr(record, k, None)
        ]
        if ctx_parts:
            base = f"{base} [{' '.join(ctx_parts)}]"
        return redact_secrets(base)


# ==========================================
# Shared Configuration
# ==========================================


def configure_logging(
    *,
    level: str = "INFO",
    log_format: str = "text",
) -> None:
    """Idempotently configure root logging with secret redaction and correlation context."""
    normalized_format = (log_format or "text").strip().lower()
    if normalized_format not in VALID_LOG_FORMATS:
        allowed = ", ".join(sorted(VALID_LOG_FORMATS))
        raise ValueError(
            f"Unsupported LOG_FORMAT '{log_format}'. Allowed values: {allowed}."
        )

    resolved_level = getattr(logging, (level or "INFO").strip().upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(resolved_level)

    # Remove previously installed ORVEX-managed handlers to prevent duplicate logs on re-init
    for existing in list(root.handlers):
        if getattr(existing, _MANAGED_HANDLER_ATTR, False):
            root.removeHandler(existing)

    handler = logging.StreamHandler()
    handler.setLevel(resolved_level)
    handler.addFilter(SecretRedactionFilter())
    if normalized_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(RedactingTextFormatter())
    setattr(handler, _MANAGED_HANDLER_ATTR, True)
    root.addHandler(handler)
