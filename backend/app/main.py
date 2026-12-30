import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.cors import setup_cors
from app.core.errors import setup_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.db.session import engine

# Configure centralized application logging
configure_logging(level=settings.LOG_LEVEL, log_format=settings.effective_log_format)
logger = logging.getLogger("orvex.backend")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for application startup and shutdown events."""
    logger.info("Starting %s (%s)...", settings.APP_NAME, settings.APP_ENV)
    try:
        yield
    finally:
        logger.info("Shutting down %s — disposing database engine pool...", settings.APP_NAME)
        await engine.dispose()


def create_application() -> FastAPI:
    """Factory function to construct and configure the FastAPI application instance."""
    app = FastAPI(
        title=settings.APP_NAME,
        description="ORVEX Enterprise Intelligence Platform API Foundation",
        version="1.0.0",
        openapi_url=f"{settings.API_V1_PREFIX}/openapi.json",
        docs_url=f"{settings.API_V1_PREFIX}/docs",
        redoc_url=f"{settings.API_V1_PREFIX}/redoc",
        lifespan=lifespan,
    )

    # Configure CORS middleware
    setup_cors(app, settings)

    # Configure request-ID correlation and sanitized access logging (outermost)
    app.add_middleware(RequestContextMiddleware)

    # Configure global exception handlers
    setup_exception_handlers(app)

    # Register API v1 routes
    app.include_router(api_router, prefix=settings.API_V1_PREFIX)

    return app


app = create_application()
