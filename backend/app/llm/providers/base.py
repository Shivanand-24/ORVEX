import re
import httpx

from app.llm.interfaces import BaseLLMProvider


def extract_safe_http_error_diagnostics(response: httpx.Response) -> str:
    """Extract sanitized, bounded diagnostic metadata from an upstream HTTP error response.

    Never includes authorization headers, API keys, request payloads, or raw body dumps.
    """
    parts = [f"status={response.status_code}"]

    try:
        data = response.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                up_status = err.get("status") or err.get("code")
                if up_status is not None:
                    parts.append(f"upstream_status={str(up_status)[:40]}")
                msg = err.get("message")
                if isinstance(msg, str) and msg.strip():
                    clean_msg = re.sub(r"\s+", " ", msg).strip()[:200]
                    parts.append(f"message={clean_msg!r}")
    except Exception:
        pass

    retry_after = response.headers.get("retry-after")
    if retry_after:
        clean_ra = re.sub(r"\s+", " ", retry_after).strip()[:40]
        parts.append(f"retry_after={clean_ra}")

    request_id = (
        response.headers.get("x-goog-request-id")
        or response.headers.get("x-request-id")
        or response.headers.get("request-id")
    )
    if request_id:
        clean_rid = re.sub(r"\s+", " ", request_id).strip()[:80]
        parts.append(f"request_id={clean_rid}")

    return ", ".join(parts)


__all__ = ["BaseLLMProvider", "extract_safe_http_error_diagnostics"]
