import logging
from typing import Any, List, Optional
import httpx

from app.embeddings.validation import validate_vector_values
from app.embeddings.errors import EmbeddingConfigurationError, EmbeddingProviderError
from app.embeddings.interfaces import BaseEmbeddingProvider
from app.embeddings.schemas import (
    EmbeddingBatchRequest,
    EmbeddingBatchResponse,
    EmbeddingRequest,
    EmbeddingResponse,
)

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_EMBEDDING_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_GEMINI_EMBEDDING_DIMENSIONS = 384
DEFAULT_GEMINI_BATCH_LIMIT = 100

VALID_GEMINI_TASK_TYPES = {"RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"}


class GeminiEmbeddingProvider(BaseEmbeddingProvider):
    """Google Gemini embedding provider using the official Generative Language REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        default_model: str = DEFAULT_GEMINI_EMBEDDING_MODEL,
        default_dimensions: int = DEFAULT_GEMINI_EMBEDDING_DIMENSIONS,
        timeout: float = 30.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        if default_dimensions != DEFAULT_GEMINI_EMBEDDING_DIMENSIONS:
            raise EmbeddingConfigurationError(
                detail=f"Gemini embedding provider requires {DEFAULT_GEMINI_EMBEDDING_DIMENSIONS} dimensions.",
                internal_error=f"Invalid default_dimensions={default_dimensions} for GeminiEmbeddingProvider.",
            )
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_GEMINI_EMBEDDING_BASE_URL).rstrip("/")
        self.default_model = default_model or DEFAULT_GEMINI_EMBEDDING_MODEL
        self.default_dimensions = default_dimensions
        self.timeout = timeout
        self._client = client
        self.provider_name = "gemini"

    def _require_api_key(self) -> str:
        if not self.api_key or not self.api_key.strip():
            raise EmbeddingConfigurationError(
                detail="Embedding service configuration is invalid or missing credentials.",
                internal_error="GEMINI_API_KEY is not configured for Gemini embedding provider.",
            )
        return self.api_key.strip()

    @staticmethod
    def _normalize_model_name(model: Optional[str], fallback: str) -> str:
        raw = (model or fallback).strip()
        if not raw or raw == "mock-embedding":
            raw = fallback
        return raw.removeprefix("models/")

    @staticmethod
    def _normalize_task_type(task_type: Optional[str], default: str) -> str:
        if task_type is None:
            return default
        normalized = task_type.strip().upper()
        if normalized not in VALID_GEMINI_TASK_TYPES:
            raise EmbeddingConfigurationError(
                detail=f"Unsupported embedding task_type '{task_type}'.",
                internal_error=f"task_type must be one of {sorted(VALID_GEMINI_TASK_TYPES)}.",
            )
        return normalized

    @staticmethod
    def _resolve_dimensions(dimensions: Optional[int]) -> int:
        target = dimensions if dimensions is not None else DEFAULT_GEMINI_EMBEDDING_DIMENSIONS
        if target != DEFAULT_GEMINI_EMBEDDING_DIMENSIONS:
            raise EmbeddingConfigurationError(
                detail=f"Gemini embedding dimensions must be {DEFAULT_GEMINI_EMBEDDING_DIMENSIONS}, got {target}.",
                internal_error=f"Requested dimensions={target}, expected {DEFAULT_GEMINI_EMBEDDING_DIMENSIONS}.",
            )
        return target

    @staticmethod
    def _validate_vector(values: Any, expected_dimensions: int) -> List[float]:
        try:
            return validate_vector_values(
                values,
                expected_dimensions=expected_dimensions,
                label="Gemini embedding",
            )
        except ValueError as exc:
            raise EmbeddingProviderError(
                detail="Embedding provider returned an invalid vector.",
                internal_error=str(exc),
            ) from exc

    async def _post(self, url: str, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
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
            logger.warning("Gemini embedding request timed out")
            raise EmbeddingProviderError(
                detail="Embedding service request timed out. Please try again.",
                status_code=504,
                internal_error=f"Timeout contacting {url}",
            ) from exc
        except httpx.ConnectError as exc:
            logger.warning("Failed to connect to Gemini embedding service")
            raise EmbeddingProviderError(
                detail="Embedding service is temporarily unavailable.",
                status_code=503,
                internal_error=f"ConnectError contacting {url}",
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            logger.warning("Gemini embedding API returned HTTP status %d", status)
            if status in (401, 403):
                raise EmbeddingConfigurationError(
                    detail="Embedding service authentication failed.",
                    internal_error=f"Gemini API rejected credentials with HTTP {status}.",
                ) from exc
            if status == 429:
                raise EmbeddingProviderError(
                    detail="Embedding service rate limit exceeded. Please retry shortly.",
                    status_code=429,
                    internal_error=f"Gemini API rate limited with HTTP {status}.",
                ) from exc
            raise EmbeddingProviderError(
                detail="Embedding provider returned an error response.",
                status_code=502,
                internal_error=f"Gemini API returned HTTP {status}.",
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("Unexpected HTTP error contacting Gemini embedding API")
            raise EmbeddingProviderError(
                detail="Embedding could not be generated by provider.",
                status_code=502,
                internal_error=type(exc).__name__,
            ) from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise EmbeddingProviderError(
                detail="Embedding provider returned malformed JSON.",
                internal_error=str(exc),
            ) from exc

        if not isinstance(data, dict):
            raise EmbeddingProviderError(
                detail="Embedding provider returned an unexpected response format.",
                internal_error=f"Expected JSON object, got {type(data).__name__}.",
            )
        return data

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Generate a 384-dimensional embedding using Gemini's embedContent endpoint."""
        api_key = self._require_api_key()
        model_id = self._normalize_model_name(request.model, self.default_model)
        dimensions = self._resolve_dimensions(request.dimensions)
        task_type = self._normalize_task_type(request.task_type, default="RETRIEVAL_QUERY")

        url = f"{self.base_url}/models/{model_id}:embedContent"
        payload = {
            "model": f"models/{model_id}",
            "content": {"parts": [{"text": request.input}]},
            "taskType": task_type,
            "outputDimensionality": dimensions,
        }

        data = await self._post(url, payload, api_key)
        embedding_obj = data.get("embedding")
        if not isinstance(embedding_obj, dict) or "values" not in embedding_obj:
            raise EmbeddingProviderError(
                detail="Embedding provider response missing embedding values.",
                internal_error="Missing 'embedding.values' in Gemini embedContent response.",
            )

        validated = self._validate_vector(embedding_obj["values"], dimensions)
        return EmbeddingResponse(
            embedding=validated,
            dimensions=dimensions,
            model=model_id,
            provider=self.provider_name,
        )

    async def embed_batch(self, request: EmbeddingBatchRequest) -> EmbeddingBatchResponse:
        """Generate 384-dimensional embeddings for a batch using Gemini's batchEmbedContents endpoint."""
        api_key = self._require_api_key()
        model_id = self._normalize_model_name(request.model, self.default_model)
        dimensions = self._resolve_dimensions(request.dimensions)
        task_type = self._normalize_task_type(request.task_type, default="RETRIEVAL_DOCUMENT")

        url = f"{self.base_url}/models/{model_id}:batchEmbedContents"
        all_vectors: List[List[float]] = []

        for offset in range(0, len(request.inputs), DEFAULT_GEMINI_BATCH_LIMIT):
            chunk_inputs = request.inputs[offset : offset + DEFAULT_GEMINI_BATCH_LIMIT]
            payload = {
                "requests": [
                    {
                        "model": f"models/{model_id}",
                        "content": {"parts": [{"text": text}]},
                        "taskType": task_type,
                        "outputDimensionality": dimensions,
                    }
                    for text in chunk_inputs
                ]
            }

            data = await self._post(url, payload, api_key)
            raw_embeddings = data.get("embeddings")
            if not isinstance(raw_embeddings, list) or len(raw_embeddings) != len(chunk_inputs):
                raise EmbeddingProviderError(
                    detail="Embedding provider returned mismatched batch embedding count.",
                    internal_error=(
                        f"Expected {len(chunk_inputs)} embeddings, "
                        f"got {len(raw_embeddings) if isinstance(raw_embeddings, list) else type(raw_embeddings).__name__}."
                    ),
                )

            for item in raw_embeddings:
                if not isinstance(item, dict) or "values" not in item:
                    raise EmbeddingProviderError(
                        detail="Embedding provider batch item missing values.",
                        internal_error="Missing 'values' in Gemini batchEmbedContents item.",
                    )
                all_vectors.append(self._validate_vector(item["values"], dimensions))

        return EmbeddingBatchResponse(
            embeddings=all_vectors,
            dimensions=dimensions,
            model=model_id,
            provider=self.provider_name,
            count=len(all_vectors),
        )
