import math
from typing import List, Sequence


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
