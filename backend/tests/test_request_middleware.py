import asyncio
import json
import logging
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.core.errors import NotFoundError, setup_exception_handlers
from app.core.logging import (
    JsonFormatter,
    SecretRedactionFilter,
    get_log_context,
    get_request_id,
)
from app.core.middleware import REQUEST_ID_HEADER, RequestContextMiddleware, resolve_request_id


def _build_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(RequestContextMiddleware)
    setup_exception_handlers(test_app)

    @test_app.get("/ping")
    async def ping():
        return {"request_id": get_request_id()}

    @test_app.get("/slow")
    async def slow(delay: float = 0.02):
        rid = get_request_id()
        await asyncio.sleep(delay)
        return {"request_id": rid, "after": get_request_id()}

    @test_app.get("/not-found")
    async def not_found():
        raise NotFoundError("Item missing")

    @test_app.get("/boom")
    async def boom():
        raise RuntimeError("Unexpected crash with Bearer secret.token")

    @test_app.get("/stream")
    async def stream():
        async def _gen():
            yield f"{get_request_id()}|"
            await asyncio.sleep(0.01)
            yield f"{get_request_id()}"

        return StreamingResponse(_gen(), media_type="text/plain")

    return test_app


def test_resolve_request_id_validation() -> None:
    assert resolve_request_id("req-123_abc.XYZ") == "req-123_abc.XYZ"
    # Invalid values replaced with valid UUID4
    for bad in [None, "", "   ", "bad value with spaces", "a" * 65, "bad\r\ninjected:1"]:
        resolved = resolve_request_id(bad)
        parsed = uuid.UUID(resolved)
        assert parsed.version == 4


def test_middleware_generates_echoes_and_resets_request_id(caplog: pytest.LogCaptureFixture) -> None:
    app = _build_test_app()
    caplog.set_level(logging.INFO, logger="orvex.http")

    with TestClient(app) as client:
        r = client.get("/ping")
        assert r.status_code == 200
        rid = r.headers.get(REQUEST_ID_HEADER)
        assert rid is not None
        assert uuid.UUID(rid).version == 4
        assert r.json()["request_id"] == rid

        # Context reset after request completes
        assert get_log_context() == {}

        # Safe incoming X-Request-ID is preserved
        r2 = client.get("/ping", headers={REQUEST_ID_HEADER: "custom-req-42"})
        assert r2.status_code == 200
        assert r2.headers[REQUEST_ID_HEADER] == "custom-req-42"
        assert r2.json()["request_id"] == "custom-req-42"
        assert get_log_context() == {}


def test_middleware_logs_metadata_without_secrets_or_query_params(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _build_test_app()
    caplog.set_level(logging.INFO, logger="orvex.http")
    flt = SecretRedactionFilter()
    fmt = JsonFormatter()

    with TestClient(app) as client:
        r = client.get(
            "/ping?token=SUPER_SECRET_QUERY_TOKEN",
            headers={
                REQUEST_ID_HEADER: "safe-log-test",
                "Authorization": "Bearer SUPER_SECRET_AUTH_JWT",
            },
        )
        assert r.status_code == 200

    http_records = [rec for rec in caplog.records if rec.name == "orvex.http"]
    assert len(http_records) == 1
    rec = http_records[0]
    flt.filter(rec)
    payload = json.loads(fmt.format(rec))

    assert payload["request_id"] == "safe-log-test"
    assert payload["extra"]["method"] == "GET"
    assert payload["extra"]["path"] == "/ping"
    assert payload["extra"]["status_code"] == 200
    assert isinstance(payload["extra"]["duration_ms"], (int, float))

    serialized = json.dumps(payload)
    assert "SUPER_SECRET_QUERY_TOKEN" not in serialized
    assert "SUPER_SECRET_AUTH_JWT" not in serialized


def test_middleware_echoes_request_id_on_errors_and_resets_context() -> None:
    app = _build_test_app()

    with TestClient(app, raise_server_exceptions=False) as client:
        r404 = client.get("/not-found", headers={REQUEST_ID_HEADER: "err-404-id"})
        assert r404.status_code == 404
        assert r404.headers[REQUEST_ID_HEADER] == "err-404-id"
        assert r404.json() == {"detail": "Item missing"}
        assert get_log_context() == {}

        r500 = client.get("/boom", headers={REQUEST_ID_HEADER: "err-500-id"})
        assert r500.status_code == 500
        assert r500.headers[REQUEST_ID_HEADER] == "err-500-id"
        assert r500.json() == {
            "status": "error",
            "message": "An internal server error occurred.",
        }
        assert "secret.token" not in r500.text
        assert get_log_context() == {}


def test_middleware_streaming_response_preserves_and_resets_context() -> None:
    app = _build_test_app()

    with TestClient(app) as client:
        r = client.get("/stream", headers={REQUEST_ID_HEADER: "stream-req-99"})
        assert r.status_code == 200
        assert r.headers[REQUEST_ID_HEADER] == "stream-req-99"
        assert r.text == "stream-req-99|stream-req-99"
        assert get_log_context() == {}


@pytest.mark.anyio
async def test_middleware_concurrent_requests_isolate_request_ids() -> None:
    app = _build_test_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        r1, r2 = await asyncio.gather(
            ac.get("/slow?delay=0.03", headers={REQUEST_ID_HEADER: "concurrent-req-1"}),
            ac.get("/slow?delay=0.01", headers={REQUEST_ID_HEADER: "concurrent-req-2"}),
        )

    assert r1.headers[REQUEST_ID_HEADER] == "concurrent-req-1"
    assert r1.json() == {"request_id": "concurrent-req-1", "after": "concurrent-req-1"}
    assert r2.headers[REQUEST_ID_HEADER] == "concurrent-req-2"
    assert r2.json() == {"request_id": "concurrent-req-2", "after": "concurrent-req-2"}
    assert get_log_context() == {}
