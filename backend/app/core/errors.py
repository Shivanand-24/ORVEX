import logging
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.logging import get_request_id

logger = logging.getLogger(__name__)


def _request_id_headers(request: Request) -> dict[str, str]:
    rid = getattr(request.state, "request_id", None) or get_request_id()
    if rid:
        return {"X-Request-ID": str(rid)}
    return {}


class AppException(Exception):
    """Base application exception for business logic errors."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class NotFoundError(AppException):
    """Resource not found exception (HTTP 404)."""

    def __init__(self, detail: str = "Resource not found") -> None:
        super().__init__(status_code=404, detail=detail)


class ConflictError(AppException):
    """Resource conflict exception (HTTP 409)."""

    def __init__(self, detail: str = "Resource conflict") -> None:
        super().__init__(status_code=409, detail=detail)


class BadRequestError(AppException):
    """Invalid business input exception (HTTP 400)."""

    def __init__(self, detail: str = "Invalid request payload") -> None:
        super().__init__(status_code=400, detail=detail)


class UnauthorizedError(AppException):
    """Authentication required or invalid credentials exception (HTTP 401)."""

    def __init__(self, detail: str = "Authentication required") -> None:
        super().__init__(status_code=401, detail=detail)


class ForbiddenError(AppException):
    """Insufficient permissions for requested resource exception (HTTP 403)."""

    def __init__(self, detail: str = "Insufficient permissions") -> None:
        super().__init__(status_code=403, detail=detail)


def setup_exception_handlers(app: FastAPI) -> None:
    """Registers global exception handlers to return consistent JSON error responses."""

    @app.exception_handler(AppException)
    async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
        logger.warning(
            "Application exception on %s %s [HTTP %d]: %s",
            request.method,
            request.url.path,
            exc.status_code,
            exc.detail,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=_request_id_headers(request),
        )

    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Unhandled exception occurred on %s %s: %s",
            request.method,
            request.url.path,
            str(exc),
            exc_info=True,
        )
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": "An internal server error occurred.",
            },
            headers=_request_id_headers(request),
        )
