import logging
from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db_session
from app.schemas.health import (
    DatabaseHealthResponse,
    HealthResponse,
    ReadinessChecks,
    ReadinessHealthResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(
    "/health",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Health Check",
    description="Check operational status of ORVEX API service.",
)
async def get_health() -> HealthResponse:
    """Returns basic service health status."""
    return HealthResponse(
        status="ok",
        service="ORVEX API",
        version="v1",
    )


@router.get(
    "/health/db",
    response_model=DatabaseHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Database Health Check",
    description="Check connectivity to the PostgreSQL database.",
)
async def get_db_health(db: AsyncSession = Depends(get_db_session)) -> DatabaseHealthResponse | JSONResponse:
    """Returns database connectivity health status."""
    try:
        result = await db.execute(text("SELECT 1"))
        if result.scalar() == 1:
            return DatabaseHealthResponse(
                status="ok",
                database="PostgreSQL",
                connected=True,
                details="Database connection successful",
            )
        raise Exception("Unexpected query result")
    except Exception as exc:
        logger.warning("Database health check failed (%s)", type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=DatabaseHealthResponse(
                status="error",
                database="PostgreSQL",
                connected=False,
                details="Database connection unavailable.",
            ).model_dump(),
        )


@router.get(
    "/health/ready",
    response_model=ReadinessHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Readiness Check",
    description="Check that required runtime dependencies (database connectivity and pgvector extension) are ready.",
)
async def get_readiness_health(
    db: AsyncSession = Depends(get_db_session),
) -> ReadinessHealthResponse | JSONResponse:
    """Returns HTTP 200 when database and pgvector are ready, otherwise sanitized HTTP 503."""
    db_ok = False
    pgvector_ok = False

    try:
        ping = await db.execute(text("SELECT 1"))
        db_ok = ping.scalar() == 1
    except Exception as exc:
        logger.warning("Readiness database check failed (%s)", type(exc).__name__)

    if db_ok:
        try:
            ext_res = await db.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = :ext_name)"
                ),
                {"ext_name": "vector"},
            )
            pgvector_ok = bool(ext_res.scalar())
        except Exception as exc:
            logger.warning("Readiness pgvector check failed (%s)", type(exc).__name__)

    checks = ReadinessChecks(database=db_ok, pgvector=pgvector_ok)
    if db_ok and pgvector_ok:
        return ReadinessHealthResponse(
            status="ready",
            checks=checks,
            details="All required dependencies are ready.",
        )

    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=ReadinessHealthResponse(
            status="not_ready",
            checks=checks,
            details="One or more required dependencies are unavailable.",
        ).model_dump(),
    )
