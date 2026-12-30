"""HTTP request-ID propagation and sanitized access-logging middleware."""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.core.logging import bind_log_context

logger = logging.getLogger("orvex.http")

REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve_request_id(raw_value: str | None) -> str:
    """Return a validated incoming X-Request-ID or generate a fresh UUID4."""
    if raw_value is not None:
        cleaned = raw_value.strip()
        if _SAFE_REQUEST_ID_RE.fullmatch(cleaned):
            return cleaned
    return str(uuid.uuid4())


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Binds a validated request_id to ContextVar, echoes X-Request-ID, and logs request timing.

    Never logs Authorization headers, request bodies, or query parameters.
    """

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.state.request_id = request_id
        started = time.perf_counter()
        status_code = 500
        response: Response | None = None

        with bind_log_context(request_id=request_id):
            try:
                response = await call_next(request)
                status_code = response.status_code
                response.headers[REQUEST_ID_HEADER] = request_id
                return response
            finally:
                duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
                logger.info(
                    "HTTP request completed",
                    extra={
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                    },
                )
