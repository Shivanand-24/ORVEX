import asyncio
import json
import logging

import pytest

from app.core.config import Settings
from app.core.logging import (
    JsonFormatter,
    RedactingTextFormatter,
    SecretRedactionFilter,
    _MANAGED_HANDLER_ATTR,
    bind_log_context,
    configure_logging,
    get_log_context,
    get_request_id,
    redact_secrets,
)


def _make_record(
    message: str,
    *,
    level: int = logging.INFO,
    args: tuple = (),
    extra: dict | None = None,
    exc_info=None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="orvex.test",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=args,
        exc_info=exc_info,
    )
    if extra:
        for k, v in extra.items():
            setattr(record, k, v)
    return record


def test_json_formatter_outputs_valid_json_with_context() -> None:
    flt = SecretRedactionFilter()
    fmt = JsonFormatter()
    with bind_log_context(
        request_id="req-123",
        organization_id="org-456",
        job_id="job-789",
        worker_id="worker-1",
        job_type="document_reindex",
    ):
        rec = _make_record("Processing started")
        assert flt.filter(rec) is True
        raw = fmt.format(rec)

    data = json.loads(raw)
    assert data["level"] == "INFO"
    assert data["logger"] == "orvex.test"
    assert data["message"] == "Processing started"
    assert data["request_id"] == "req-123"
    assert data["organization_id"] == "org-456"
    assert data["job_id"] == "job-789"
    assert data["worker_id"] == "worker-1"
    assert data["job_type"] == "document_reindex"
    assert "timestamp" in data


def test_text_formatter_compatibility() -> None:
    flt = SecretRedactionFilter()
    fmt = RedactingTextFormatter()
    with bind_log_context(request_id="req-txt", worker_id="w-txt"):
        rec = _make_record("Worker ready")
        flt.filter(rec)
        out = fmt.format(rec)

    assert "orvex.test" in out
    assert "INFO" in out
    assert "Worker ready" in out
    assert "request_id=req-txt" in out
    assert "worker_id=w-txt" in out


def test_contextvar_binding_and_reset() -> None:
    assert get_request_id() is None
    assert get_log_context() == {}

    with bind_log_context(request_id="outer-req", organization_id="org-1"):
        assert get_request_id() == "outer-req"
        with bind_log_context(request_id="inner-req", job_id="job-1"):
            assert get_log_context() == {
                "request_id": "inner-req",
                "organization_id": "org-1",
                "job_id": "job-1",
            }
        # Restored outer context
        assert get_log_context() == {
            "request_id": "outer-req",
            "organization_id": "org-1",
        }

    assert get_log_context() == {}


@pytest.mark.anyio
async def test_context_isolation_between_concurrent_tasks() -> None:
    results: dict[str, dict[str, str]] = {}

    async def _worker_task(name: str, req_id: str, job_id: str) -> None:
        with bind_log_context(request_id=req_id, job_id=job_id):
            await asyncio.sleep(0.01)
            results[name] = get_log_context()

    await asyncio.gather(
        _worker_task("a", "req-a", "job-a"),
        _worker_task("b", "req-b", "job-b"),
    )
    assert results["a"] == {"request_id": "req-a", "job_id": "job-a"}
    assert results["b"] == {"request_id": "req-b", "job_id": "job-b"}
    assert get_log_context() == {}


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
        ("url=postgresql+asyncpg://admin:SuperSecretPass99@localhost:5432/orvex_db", "SuperSecretPass99"),
        ("key=AIzaSyDummyGeminiKeyValue1234567890", "AIzaSyDummyGeminiKeyValue1234567890"),
        ("openai=sk-proj1234567890abcdefghijklmnop", "sk-proj1234567890abcdefghijklmnop"),
        ("ghp_1234567890abcdefghijklmnopqrstuv", "ghp_1234567890abcdefghijklmnopqrstuv"),
        ("password=my_plain_password_123", "my_plain_password_123"),
        ("api_key='quoted-secret-value'", "quoted-secret-value"),
    ],
)
def test_secret_redaction_patterns(raw: str, secret: str) -> None:
    redacted = redact_secrets(raw)
    assert secret not in redacted


def test_exception_and_traceback_redaction() -> None:
    fmt = JsonFormatter()
    flt = SecretRedactionFilter()
    try:
        raise RuntimeError("Upstream failed with Bearer secret.jwt.token and password=TopSecret!")
    except RuntimeError:
        import sys

        rec = _make_record("Request crashed", level=logging.ERROR, exc_info=sys.exc_info())
    flt.filter(rec)
    data = json.loads(fmt.format(rec))
    assert "secret.jwt.token" not in data["exception"]
    assert "TopSecret!" not in data["exception"]
    assert "Bearer [REDACTED]" in data["exception"]


def test_structured_extra_field_sanitization() -> None:
    class _ArbitraryObj:
        def __repr__(self) -> str:
            return "SENSITIVE_REPR"

    fmt = JsonFormatter()
    flt = SecretRedactionFilter()
    rec = _make_record(
        "Event recorded",
        extra={
            "status_code": 200,
            "duration_ms": 42.5,
            "payload": {"secret": "must-redact"},
            "api_key": "must-redact-key",
            "prompt": "private user prompt",
            "note": "ok token=abc123",
            "custom_obj": _ArbitraryObj(),
        },
    )
    flt.filter(rec)
    data = json.loads(fmt.format(rec))
    extras = data["extra"]
    assert extras["status_code"] == 200
    assert extras["duration_ms"] == 42.5
    assert extras["payload"] == "[REDACTED]"
    assert extras["api_key"] == "[REDACTED]"
    assert extras["prompt"] == "[REDACTED]"
    assert "abc123" not in extras["note"]
    assert extras["custom_obj"] == "<_ArbitraryObj>"
    assert "SENSITIVE_REPR" not in extras["custom_obj"]


def test_log_format_config_defaults_and_validation() -> None:
    dev = Settings(_env_file=None, APP_ENV="development", LOG_FORMAT=None)
    assert dev.effective_log_format == "text"

    prod = Settings(
        _env_file=None,
        APP_ENV="production",
        AUTH_SECRET_KEY="a" * 40,
        DATABASE_URL="sqlite+aiosqlite:///:memory:",
        SYNC_DATABASE_URL="sqlite:///:memory:",
        LOG_FORMAT=None,
    )
    assert prod.effective_log_format == "json"

    override = Settings(_env_file=None, APP_ENV="development", LOG_FORMAT="JSON")
    assert override.effective_log_format == "json"

    with pytest.raises(ValueError, match="LOG_FORMAT"):
        Settings(_env_file=None, LOG_FORMAT="xml")

    with pytest.raises(ValueError, match="LOG_FORMAT"):
        configure_logging(level="INFO", log_format="yaml")


def test_repeated_configure_logging_does_not_duplicate_handlers() -> None:
    root = logging.getLogger()
    configure_logging(level="INFO", log_format="text")
    configure_logging(level="INFO", log_format="json")
    configure_logging(level="DEBUG", log_format="text")

    managed = [h for h in root.handlers if getattr(h, _MANAGED_HANDLER_ATTR, False)]
    assert len(managed) == 1
    assert isinstance(managed[0].formatter, RedactingTextFormatter)


def test_api_and_worker_use_shared_configure_logging() -> None:
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    main_src = (backend / "app" / "main.py").read_text(encoding="utf-8")
    worker_src = (backend / "app" / "worker" / "__main__.py").read_text(encoding="utf-8")
    assert "configure_logging(" in main_src
    assert "logging.basicConfig(" not in main_src
    assert "configure_logging(" in worker_src
    assert "logging.basicConfig(" not in worker_src
