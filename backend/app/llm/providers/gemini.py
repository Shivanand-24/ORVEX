import logging
import time
from typing import Any, Dict, List, Optional
import httpx

from app.llm.errors import (
    ConfigurationError,
    ProviderRequestError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RateLimitError,
)
from app.llm.interfaces import BaseLLMProvider
from app.llm.providers.base import extract_safe_http_error_diagnostics
from app.llm.schemas import LLMRequest, LLMResponse, LLMUsage, ProviderMetadata

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

BLOCKED_FINISH_REASONS = {
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "IMAGE_SAFETY",
}


class GeminiLLMProvider(BaseLLMProvider):
    """Native Google Gemini provider using the v1beta models/{model}:generateContent REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        default_model: str = DEFAULT_GEMINI_MODEL,
        timeout: float = 30.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.api_key = api_key
        resolved_base = (base_url or DEFAULT_GEMINI_BASE_URL).strip().rstrip("/")
        if not resolved_base.startswith(("http://", "https://")):
            raise ConfigurationError(
                detail="Gemini base URL configuration is invalid.",
                internal_error=f"Invalid Gemini base_url scheme: {resolved_base!r}",
            )
        lowered_base = resolved_base.lower()
        if "/openai" in lowered_base or lowered_base.endswith("/chat/completions"):
            raise ConfigurationError(
                detail="Gemini native provider cannot use an OpenAI-compatible base URL.",
                internal_error=f"Rejected OpenAI-compatible base_url for GeminiLLMProvider: {resolved_base!r}",
            )
        self.base_url = resolved_base
        self.default_model = (default_model or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
        self.timeout = timeout
        self._client = client
        self.provider_name = "gemini"

    def _require_api_key(self) -> str:
        if not self.api_key or not self.api_key.strip():
            raise ConfigurationError(
                detail="AI service configuration is invalid or missing credentials.",
                internal_error="GEMINI_API_KEY is not configured for Gemini provider.",
            )
        return self.api_key.strip()

    @staticmethod
    def _normalize_model_name(model: Optional[str], fallback: str) -> str:
        raw = (model or fallback).strip()
        if not raw:
            raw = fallback
        return raw.removeprefix("models/")

    @staticmethod
    def _build_payload(request: LLMRequest) -> Dict[str, Any]:
        system_parts: List[Dict[str, str]] = []
        if request.system_instruction and request.system_instruction.strip():
            system_parts.append({"text": request.system_instruction.strip()})

        contents: List[Dict[str, Any]] = []
        for msg in request.messages:
            if msg.role == "system":
                system_parts.append({"text": msg.content})
            elif msg.role == "assistant":
                contents.append({"role": "model", "parts": [{"text": msg.content}]})
            else:
                contents.append({"role": "user", "parts": [{"text": msg.content}]})

        if not contents:
            raise ProviderRequestError(
                detail="AI request could not be processed by the provider.",
                internal_error="Gemini generateContent requires at least one non-system message.",
            )

        payload: Dict[str, Any] = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}

        generation_config: Dict[str, Any] = {}
        if request.temperature is not None:
            generation_config["temperature"] = request.temperature
        if request.max_tokens is not None:
            generation_config["maxOutputTokens"] = request.max_tokens
        if generation_config:
            payload["generationConfig"] = generation_config

        return payload

    async def generate(self, request: LLMRequest) -> LLMResponse:
        api_key = self._require_api_key()
        target_model = self._normalize_model_name(request.model, self.default_model)
        payload = self._build_payload(request)

        url = f"{self.base_url}/models/{target_model}:generateContent"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }

        start_time = time.perf_counter()

        try:
            if self._client is not None:
                response = await self._client.post(
                    url, json=payload, headers=headers, timeout=self.timeout
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(url, json=payload, headers=headers)

            response.raise_for_status()

        except httpx.TimeoutException as exc:
            logger.warning("Gemini LLM request timed out for model %s", target_model)
            raise ProviderTimeoutError(
                detail="AI service request timed out. Please try again.",
                internal_error=f"Timeout contacting Gemini generateContent for model {target_model}",
            ) from exc

        except httpx.ConnectError as exc:
            logger.warning("Failed to connect to Gemini LLM endpoint for model %s", target_model)
            raise ProviderUnavailableError(
                detail="AI service is temporarily unavailable. Please try again later.",
                internal_error=f"ConnectError contacting Gemini generateContent",
            ) from exc

        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            diagnostics = extract_safe_http_error_diagnostics(exc.response)
            logger.warning(
                "Gemini LLM provider HTTP error for model %s (%s)",
                target_model,
                diagnostics,
            )

            if status in (401, 403):
                raise ConfigurationError(
                    detail="AI service authentication failed.",
                    internal_error=f"Gemini rejected API key ({diagnostics}).",
                ) from exc

            if status == 429:
                raise RateLimitError(
                    detail="AI service rate limit exceeded. Please retry shortly.",
                    internal_error=f"Gemini rate limit ({diagnostics}).",
                ) from exc

            if status in (400, 404, 422):
                raise ProviderRequestError(
                    detail="AI request could not be processed by the provider.",
                    internal_error=f"Gemini rejected request ({diagnostics}).",
                ) from exc

            if status >= 500:
                raise ProviderUnavailableError(
                    detail="AI service is temporarily unavailable. Please try again later.",
                    internal_error=f"Gemini server error ({diagnostics}).",
                ) from exc

            raise ProviderRequestError(
                detail="AI request could not be processed by the provider.",
                internal_error=f"Gemini unexpected HTTP error ({diagnostics}).",
            ) from exc

        except httpx.HTTPError as exc:
            logger.warning(
                "Unexpected HTTP transport error for Gemini model %s: %s",
                target_model,
                type(exc).__name__,
            )
            raise ProviderUnavailableError(
                detail="AI service is temporarily unavailable. Please try again later.",
                internal_error=type(exc).__name__,
            ) from exc

        elapsed_ms = int((time.perf_counter() - start_time) * 1000)

        try:
            data = response.json()
        except ValueError as exc:
            logger.warning("Failed to parse Gemini JSON response for model %s", target_model)
            raise ProviderRequestError(
                detail="AI service returned an unreadable response format.",
                internal_error=str(exc),
            ) from exc

        if not isinstance(data, dict):
            raise ProviderRequestError(
                detail="AI service returned an unreadable response format.",
                internal_error=f"Expected JSON object, got {type(data).__name__}.",
            )

        prompt_feedback = data.get("promptFeedback")
        block_reason = (
            prompt_feedback.get("blockReason")
            if isinstance(prompt_feedback, dict)
            else None
        )

        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            if block_reason:
                raise ProviderRequestError(
                    detail="AI request was blocked by safety filters.",
                    internal_error=f"Gemini prompt blocked: {block_reason}",
                )
            raise ProviderRequestError(
                detail="AI provider returned an empty completion response.",
                internal_error="No candidates in Gemini generateContent response.",
            )

        candidate = candidates[0]
        if not isinstance(candidate, dict):
            raise ProviderRequestError(
                detail="AI service returned an unreadable response format.",
                internal_error="Invalid candidate object in Gemini response.",
            )

        finish_reason = candidate.get("finishReason")
        content_obj = candidate.get("content")
        parts = content_obj.get("parts") if isinstance(content_obj, dict) else None

        text_segments: List[str] = []
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text_segments.append(part["text"])
        content = "".join(text_segments)

        if not content.strip():
            if finish_reason in BLOCKED_FINISH_REASONS or block_reason:
                raise ProviderRequestError(
                    detail="AI response was blocked by safety filters.",
                    internal_error=f"Gemini candidate blocked (finishReason={finish_reason}, blockReason={block_reason}).",
                )
            raise ProviderRequestError(
                detail="AI provider returned an empty completion response.",
                internal_error=f"Empty text parts in Gemini candidate (finishReason={finish_reason}).",
            )

        raw_usage = data.get("usageMetadata")
        if not isinstance(raw_usage, dict):
            raw_usage = {}
        prompt_tokens = int(raw_usage.get("promptTokenCount", 0) or 0)
        completion_tokens = int(raw_usage.get("candidatesTokenCount", 0) or 0)
        total_tokens = int(raw_usage.get("totalTokenCount", 0) or (prompt_tokens + completion_tokens))

        return LLMResponse(
            content=content,
            model=data.get("modelVersion") or target_model,
            provider=self.provider_name,
            usage=LLMUsage(
                input_tokens=prompt_tokens,
                output_tokens=completion_tokens,
                total_tokens=total_tokens,
            ),
            finish_reason=finish_reason,
            latency_ms=elapsed_ms,
        )

    def get_metadata(self) -> ProviderMetadata:
        return ProviderMetadata(
            name=self.provider_name,
            default_model=self.default_model,
            supported_models=[
                "gemini-3.8-flash",
                "gemini-3-flash-preview",
                "gemini-3.1-flash-lite-preview",
            ],
        )
