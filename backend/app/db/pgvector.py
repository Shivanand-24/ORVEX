import math
from typing import Any, List, Optional, Sequence, Union
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.types import UserDefinedType


def validate_vector_values(
    values: Sequence[float],
    expected_dimensions: int,
    label: str = "Vector",
) -> List[float]:
    """Validate vector length and ensure all elements are finite real numbers (no NaN/Inf)."""
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{label} must be a list or tuple of floats")
    if len(values) != expected_dimensions:
        raise ValueError(
            f"{label} dimensionality mismatch: expected {expected_dimensions}, got {len(values)}"
        )

    validated: List[float] = []
    for idx, item in enumerate(values):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(
                f"{label} contains non-numeric value at index {idx}: {type(item).__name__}"
            )
        val = float(item)
        if not math.isfinite(val):
            raise ValueError(
                f"{label} contains non-finite value (NaN or Inf) at index {idx}"
            )
        validated.append(val)
    return validated


class PGVector(UserDefinedType):
    """PostgreSQL pgvector native vector column type for SQLAlchemy.

    Provides transparent serialization between Python lists of floats and the
    PostgreSQL pgvector native storage format, enforcing dimension and finiteness checks.
    """

    cache_ok = True

    def __init__(self, dimensions: int = 384) -> None:
        if (
            not isinstance(dimensions, int)
            or isinstance(dimensions, bool)
            or dimensions <= 0
        ):
            raise ValueError(f"Vector dimensions must be greater than 0, got {dimensions}")
        self.dimensions = dimensions

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dimensions})"

    def bind_processor(self, dialect: Any) -> Any:
        def process(value: Optional[Union[List[float], tuple, str]]) -> Optional[str]:
            if value is None:
                return None
            if isinstance(value, (list, tuple)):
                validated = validate_vector_values(
                    value, self.dimensions, label="Vector"
                )
                return f"[{','.join(str(x) for x in validated)}]"
            if isinstance(value, str):
                stripped = value.strip()
                if not (stripped.startswith("[") and stripped.endswith("]")):
                    raise ValueError("Vector string must be enclosed in '[' and ']'")
                inner = stripped[1:-1].strip()
                if not inner:
                    parsed: List[float] = []
                else:
                    try:
                        parsed = [float(part.strip()) for part in inner.split(",")]
                    except ValueError as exc:
                        raise ValueError("Vector string contains invalid numeric value") from exc
                validated = validate_vector_values(
                    parsed, self.dimensions, label="Vector"
                )
                return f"[{','.join(str(x) for x in validated)}]"
            raise ValueError(
                f"Vector value must be a list, tuple, or vector string, got {type(value).__name__}"
            )

        return process

    def result_processor(self, dialect: Any, coltype: Any) -> Any:
        def process(value: Optional[Union[str, List[float]]]) -> Optional[List[float]]:
            if value is None:
                return None
            if isinstance(value, list):
                return validate_vector_values(value, self.dimensions, label="Vector")
            if isinstance(value, str):
                trimmed = value.strip()
                if trimmed.startswith("[") and trimmed.endswith("]"):
                    trimmed = trimmed[1:-1].strip()
                if not trimmed:
                    return []
                parsed = [float(x) for x in trimmed.split(",")]
                return validate_vector_values(parsed, self.dimensions, label="Vector")
            return value

        return process


def _get_dialect_name(target: Union[AsyncSession, AsyncConnection]) -> str:
    if isinstance(target, AsyncConnection):
        return target.dialect.name
    if isinstance(target, AsyncSession):
        return target.bind.dialect.name if target.bind else ""
    return ""


async def is_pgvector_available(
    target: Union[AsyncSession, AsyncConnection]
) -> bool:
    """Check whether the pgvector extension is available on the PostgreSQL server (pg_available_extensions).

    Returns False on non-PostgreSQL dialects (such as SQLite). Database errors on
    PostgreSQL connections are propagated rather than suppressed.
    """
    if _get_dialect_name(target) != "postgresql":
        return False
    stmt = text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector';")
    res = await target.execute(stmt)
    return res.scalar() is not None


async def is_pgvector_installed(
    target: Union[AsyncSession, AsyncConnection]
) -> bool:
    """Check whether the pgvector extension is installed/enabled in the current PostgreSQL database (pg_extension).

    Returns False on non-PostgreSQL dialects (such as SQLite). Database errors on
    PostgreSQL connections are propagated rather than suppressed.
    """
    if _get_dialect_name(target) != "postgresql":
        return False
    stmt = text("SELECT 1 FROM pg_extension WHERE extname = 'vector';")
    res = await target.execute(stmt)
    return res.scalar() is not None
