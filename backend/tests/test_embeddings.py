import json
import math
import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.embeddings import (
    BaseEmbeddingProvider,
    EmbeddingBatchRequest,
    EmbeddingBatchResponse,
    EmbeddingConfigurationError,
    EmbeddingError,
    EmbeddingGateway,
    EmbeddingProviderError,
    EmbeddingRequest,
    EmbeddingResponse,
    GeminiEmbeddingProvider,
    MockEmbeddingProvider,
    get_embedding_gateway,
)


# ==============================================================================
# 1. Schema Validation Tests
# ==============================================================================

def test_embedding_request_valid():
    req = EmbeddingRequest(input="ORVEX platform architecture", model="text-embed-1", dimensions=128)
    assert req.input == "ORVEX platform architecture"
    assert req.model == "text-embed-1"
    assert req.dimensions == 128


def test_embedding_request_defaults():
    req = EmbeddingRequest(input="Minimal request")
    assert req.input == "Minimal request"
    assert req.model is None
    assert req.dimensions is None


def test_embedding_request_empty_input_rejected():
    with pytest.raises(ValidationError, match="Input text cannot be empty"):
        EmbeddingRequest(input="")

    with pytest.raises(ValidationError, match="Input text cannot be empty"):
        EmbeddingRequest(input="   \n\t  ")


def test_embedding_request_invalid_dimensions():
    with pytest.raises(ValidationError):
        EmbeddingRequest(input="valid text", dimensions=0)

    with pytest.raises(ValidationError):
        EmbeddingRequest(input="valid text", dimensions=-10)


def test_embedding_response_valid():
    resp = EmbeddingResponse(
        embedding=[0.1, -0.2, 0.3],
        dimensions=3,
        model="mock-embedding",
        provider="mock",
    )
    assert resp.dimensions == 3
    assert len(resp.embedding) == 3
    assert resp.model == "mock-embedding"
    assert resp.provider == "mock"


def test_embedding_response_dimension_mismatch_rejected():
    with pytest.raises(ValidationError, match="does not match declared dimensions"):
        EmbeddingResponse(
            embedding=[0.1, 0.2],
            dimensions=3,
            model="mock-embedding",
            provider="mock",
        )


def test_embedding_batch_request_valid():
    batch = EmbeddingBatchRequest(inputs=["doc1 text", "doc2 text"], dimensions=64)
    assert len(batch.inputs) == 2
    assert batch.dimensions == 64


def test_embedding_batch_request_empty_inputs_rejected():
    with pytest.raises(ValidationError):
        EmbeddingBatchRequest(inputs=[])

    with pytest.raises(ValidationError, match="cannot be empty or whitespace-only"):
        EmbeddingBatchRequest(inputs=["valid", "   "])


def test_embedding_batch_response_dimension_mismatch_rejected():
    with pytest.raises(ValidationError, match="does not match declared dimensions"):
        EmbeddingBatchResponse(
            embeddings=[[0.1, 0.2], [0.3]],  # second vector length is 1, expected 2
            dimensions=2,
            model="mock-embedding",
            provider="mock",
            count=2,
        )


# ==============================================================================
# 2. Mock Provider Tests
# ==============================================================================

@pytest.mark.anyio
async def test_mock_provider_deterministic_output():
    provider = MockEmbeddingProvider(default_model="mock-embedding", default_dimensions=64)
    req1 = EmbeddingRequest(input="Enterprise AI Copilot", dimensions=64)
    req2 = EmbeddingRequest(input="Enterprise AI Copilot", dimensions=64)

    resp1 = await provider.embed(req1)
    resp2 = await provider.embed(req2)

    assert resp1.embedding == resp2.embedding
    assert resp1.dimensions == 64
    assert resp1.model == "mock-embedding"
    assert resp1.provider == "mock"


@pytest.mark.anyio
async def test_mock_provider_different_inputs_produce_different_outputs():
    provider = MockEmbeddingProvider()
    resp_a = await provider.embed(EmbeddingRequest(input="Knowledge base document A"))
    resp_b = await provider.embed(EmbeddingRequest(input="Knowledge base document B"))

    assert resp_a.embedding != resp_b.embedding


@pytest.mark.anyio
async def test_mock_provider_dimensions_honored():
    provider = MockEmbeddingProvider()

    for dims in [8, 32, 128, 384, 768]:
        resp = await provider.embed(EmbeddingRequest(input="Dimension scaling test", dimensions=dims))
        assert resp.dimensions == dims
        assert len(resp.embedding) == dims


@pytest.mark.anyio
async def test_mock_provider_bounded_vector_values():
    provider = MockEmbeddingProvider()
    resp = await provider.embed(EmbeddingRequest(input="Bounding check on vector coefficients", dimensions=256))

    for val in resp.embedding:
        assert isinstance(val, float)
        assert -1.0 <= val <= 1.0


@pytest.mark.anyio
async def test_mock_provider_custom_model_preserved():
    provider = MockEmbeddingProvider(default_model="default-embed")
    resp_default = await provider.embed(EmbeddingRequest(input="model test"))
    assert resp_default.model == "default-embed"

    resp_custom = await provider.embed(EmbeddingRequest(input="model test", model="custom-embed-v2"))
    assert resp_custom.model == "custom-embed-v2"


@pytest.mark.anyio
async def test_mock_provider_batch_embedding():
    provider = MockEmbeddingProvider(default_dimensions=32)
    batch_req = EmbeddingBatchRequest(inputs=["Text alpha", "Text beta", "Text gamma"], dimensions=32)

    batch_resp = await provider.embed_batch(batch_req)

    assert batch_resp.count == 3
    assert len(batch_resp.embeddings) == 3
    assert batch_resp.dimensions == 32

    # Each batch item should match the individual embed call
    single_alpha = await provider.embed(EmbeddingRequest(input="Text alpha", dimensions=32))
    single_beta = await provider.embed(EmbeddingRequest(input="Text beta", dimensions=32))
    assert batch_resp.embeddings[0] == single_alpha.embedding
    assert batch_resp.embeddings[1] == single_beta.embedding


# ==============================================================================
# 3. Gateway Tests
# ==============================================================================

@pytest.mark.anyio
async def test_gateway_resolves_mock_provider():
    settings = Settings(EMBEDDING_PROVIDER="mock", EMBEDDING_MODEL="mock-model", EMBEDDING_DIMENSIONS=128)
    gateway = EmbeddingGateway(settings=settings)

    assert isinstance(gateway.provider, MockEmbeddingProvider)
    assert gateway.provider.default_model == "mock-model"
    assert gateway.provider.default_dimensions == 128


@pytest.mark.anyio
async def test_gateway_resolves_test_alias():
    settings = Settings(EMBEDDING_PROVIDER="test", EMBEDDING_MODEL="test-model", EMBEDDING_DIMENSIONS=64)
    gateway = EmbeddingGateway(settings=settings)

    assert isinstance(gateway.provider, MockEmbeddingProvider)
    assert gateway.provider.default_model == "test-model"


def test_gateway_unsupported_provider_raises_configuration_error():
    settings = Settings(EMBEDDING_PROVIDER="nonexistent-provider")
    with pytest.raises(EmbeddingConfigurationError, match="Unsupported embedding provider"):
        EmbeddingGateway(settings=settings)


@pytest.mark.anyio
async def test_gateway_successful_embedding_with_defaults():
    settings = Settings(
        EMBEDDING_PROVIDER="mock",
        EMBEDDING_MODEL="env-default-model",
        EMBEDDING_DIMENSIONS=100,
    )
    gateway = EmbeddingGateway(settings=settings)

    req = EmbeddingRequest(input="Default configuration embedding test")
    resp = await gateway.embed(req)

    assert resp.dimensions == 100
    assert len(resp.embedding) == 100
    assert resp.model == "env-default-model"
    assert resp.provider == "mock"


@pytest.mark.anyio
async def test_gateway_overrides_defaults_when_specified():
    settings = Settings(
        EMBEDDING_PROVIDER="mock",
        EMBEDDING_MODEL="env-default-model",
        EMBEDDING_DIMENSIONS=100,
    )
    gateway = EmbeddingGateway(settings=settings)

    req = EmbeddingRequest(
        input="Override test",
        model="custom-override-model",
        dimensions=50,
    )
    resp = await gateway.embed(req)

    assert resp.dimensions == 50
    assert len(resp.embedding) == 50
    assert resp.model == "custom-override-model"


@pytest.mark.anyio
async def test_gateway_successful_batch_embedding():
    settings = Settings(EMBEDDING_PROVIDER="mock", EMBEDDING_DIMENSIONS=48)
    gateway = EmbeddingGateway(settings=settings)

    batch_req = EmbeddingBatchRequest(inputs=["Batch item 1", "Batch item 2"])
    batch_resp = await gateway.embed_batch(batch_req)

    assert batch_resp.count == 2
    assert batch_resp.dimensions == 48
    assert len(batch_resp.embeddings) == 2


@pytest.mark.anyio
async def test_gateway_normalizes_unexpected_provider_failure():
    class FailingProvider(BaseEmbeddingProvider):
        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise RuntimeError("Underlying driver crashed")

    gateway = EmbeddingGateway(provider=FailingProvider())
    with pytest.raises(EmbeddingProviderError, match="Embedding could not be generated"):
        await gateway.embed(EmbeddingRequest(input="Will fail"))


@pytest.mark.anyio
async def test_gateway_normalizes_unexpected_batch_failure():
    class FailingBatchProvider(BaseEmbeddingProvider):
        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise RuntimeError("Embed failed")

        async def embed_batch(self, request: EmbeddingBatchRequest) -> EmbeddingBatchResponse:
            raise ConnectionResetError("Socket broken")

    gateway = EmbeddingGateway(provider=FailingBatchProvider())
    with pytest.raises(EmbeddingProviderError, match="Batch embeddings could not be generated"):
        await gateway.embed_batch(EmbeddingBatchRequest(inputs=["Item 1"]))


@pytest.mark.anyio
async def test_gateway_propagates_existing_embedding_error():
    class CustomErrorProvider(BaseEmbeddingProvider):
        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            raise EmbeddingConfigurationError("Custom configuration problem")

    gateway = EmbeddingGateway(provider=CustomErrorProvider())
    with pytest.raises(EmbeddingConfigurationError, match="Custom configuration problem"):
        await gateway.embed(EmbeddingRequest(input="Propagate error"))


def test_get_embedding_gateway_factory(monkeypatch: pytest.MonkeyPatch):
    mock_settings = Settings(
        EMBEDDING_PROVIDER="mock",
        EMBEDDING_MODEL="mock-embedding",
        EMBEDDING_DIMENSIONS=384,
    )
    monkeypatch.setattr("app.embeddings.gateway.default_settings", mock_settings)
    gw = get_embedding_gateway()
    assert isinstance(gw, EmbeddingGateway)
    assert isinstance(gw.provider, MockEmbeddingProvider)


def test_get_embedding_gateway_factory_gemini(monkeypatch: pytest.MonkeyPatch):
    gemini_settings = Settings(
        EMBEDDING_PROVIDER="gemini",
        EMBEDDING_MODEL="gemini-embedding-001",
        EMBEDDING_DIMENSIONS=384,
        GEMINI_API_KEY="test-gemini-key",
    )
    monkeypatch.setattr("app.embeddings.gateway.default_settings", gemini_settings)
    gw = get_embedding_gateway()
    assert isinstance(gw, EmbeddingGateway)
    assert isinstance(gw.provider, GeminiEmbeddingProvider)
    assert gw.provider.default_model == "gemini-embedding-001"
    assert gw.provider.default_dimensions == 384


# ==============================================================================
# 4. Gemini Embedding Provider Tests (Mocked HTTP Transport)
# ==============================================================================


@pytest.mark.anyio
async def test_gemini_embed_valid_384_query():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"embedding": {"values": [0.05] * 384}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        resp = await provider.embed(EmbeddingRequest(input="What is ORVEX?"))

    assert resp.provider == "gemini"
    assert resp.model == "gemini-embedding-001"
    assert resp.dimensions == 384
    assert len(resp.embedding) == 384
    assert captured["url"].endswith("/models/gemini-embedding-001:embedContent")
    assert captured["headers"]["x-goog-api-key"] == "secret-test-key"
    assert "secret-test-key" not in captured["url"]
    assert captured["body"]["taskType"] == "RETRIEVAL_QUERY"
    assert captured["body"]["outputDimensionality"] == 384


@pytest.mark.anyio
async def test_gemini_embed_explicit_retrieval_document_task_type():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"embedding": {"values": [0.1] * 384}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        resp = await provider.embed(
            EmbeddingRequest(input="Document body", task_type="RETRIEVAL_DOCUMENT")
        )

    assert resp.dimensions == 384
    assert captured["body"]["taskType"] == "RETRIEVAL_DOCUMENT"


@pytest.mark.anyio
async def test_gemini_batch_embedding_uses_retrieval_document():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "embeddings": [
                    {"values": [0.1] * 384},
                    {"values": [0.2] * 384},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        resp = await provider.embed_batch(
            EmbeddingBatchRequest(inputs=["chunk one", "chunk two"])
        )

    assert resp.provider == "gemini"
    assert resp.model == "gemini-embedding-001"
    assert resp.dimensions == 384
    assert resp.count == 2
    assert len(resp.embeddings) == 2
    assert captured["url"].endswith("/models/gemini-embedding-001:batchEmbedContents")
    assert len(captured["body"]["requests"]) == 2
    for req_item in captured["body"]["requests"]:
        assert req_item["taskType"] == "RETRIEVAL_DOCUMENT"
        assert req_item["outputDimensionality"] == 384


@pytest.mark.anyio
async def test_gemini_missing_api_key_rejected():
    provider = GeminiEmbeddingProvider(api_key=None)
    with pytest.raises(EmbeddingConfigurationError, match="missing credentials"):
        await provider.embed(EmbeddingRequest(input="Hello"))

    provider_blank = GeminiEmbeddingProvider(api_key="   ")
    with pytest.raises(EmbeddingConfigurationError, match="missing credentials"):
        await provider_blank.embed_batch(EmbeddingBatchRequest(inputs=["Hello"]))


@pytest.mark.anyio
async def test_gemini_invalid_requested_dimensions_rejected():
    with pytest.raises(EmbeddingConfigurationError, match="384"):
        GeminiEmbeddingProvider(api_key="k", default_dimensions=768)

    provider = GeminiEmbeddingProvider(api_key="k")
    with pytest.raises(EmbeddingConfigurationError, match="384"):
        await provider.embed(EmbeddingRequest(input="Hello", dimensions=128))


@pytest.mark.anyio
async def test_gemini_response_invalid_dimensions_rejected():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embedding": {"values": [0.1] * 128}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="invalid vector"):
            await provider.embed(EmbeddingRequest(input="Wrong dims"))


@pytest.mark.anyio
@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
async def test_gemini_response_nan_and_inf_rejected(bad_val: float):
    # Note: standard json.dumps allows NaN/Infinity; simulate malformed upstream float payload
    bad_vector = [0.1] * 383 + [bad_val]
    raw_body = json.dumps({"embedding": {"values": bad_vector}}, allow_nan=True).encode("utf-8")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="invalid vector"):
            await provider.embed(EmbeddingRequest(input="Non finite"))


@pytest.mark.anyio
async def test_gemini_malformed_response_rejected():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": "payload"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="missing embedding values"):
            await provider.embed(EmbeddingRequest(input="Malformed"))


@pytest.mark.anyio
async def test_gemini_api_error_handling():
    def handler_401(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_401)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingConfigurationError, match="authentication failed") as exc_info:
            await provider.embed(EmbeddingRequest(input="Unauthorized"))
        assert "secret-test-key" not in str(exc_info.value)

    def handler_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "rate limit"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="rate limit"):
            await provider.embed(EmbeddingRequest(input="Rate limited"))

    def handler_500(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "server error"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_500)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="error response"):
            await provider.embed(EmbeddingRequest(input="Server error"))


@pytest.mark.anyio
async def test_gemini_batch_count_mismatch_rejected():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [{"values": [0.1] * 384}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="mismatched batch embedding count"):
            await provider.embed_batch(EmbeddingBatchRequest(inputs=["one", "two"]))


def test_gateway_resolves_gemini_provider():
    settings = Settings(
        EMBEDDING_PROVIDER="gemini",
        EMBEDDING_MODEL="mock-embedding",
        EMBEDDING_DIMENSIONS=384,
        GEMINI_API_KEY="test-gemini-key",
    )
    gateway = EmbeddingGateway(settings=settings)
    assert isinstance(gateway.provider, GeminiEmbeddingProvider)
    assert gateway.provider.default_model == "gemini-embedding-001"
    assert gateway.provider.default_dimensions == 384


@pytest.mark.anyio
async def test_gateway_gemini_does_not_fallback_to_llm_api_key():
    settings = Settings(
        EMBEDDING_PROVIDER="gemini",
        EMBEDDING_DIMENSIONS=384,
        GEMINI_API_KEY=None,
        LLM_API_KEY="unrelated-llm-key",
    )
    gateway = EmbeddingGateway(settings=settings)
    assert isinstance(gateway.provider, GeminiEmbeddingProvider)
    with pytest.raises(EmbeddingConfigurationError, match="missing credentials"):
        await gateway.embed(EmbeddingRequest(input="Should fail without GEMINI_API_KEY"))


@pytest.mark.anyio
async def test_gateway_gemini_single_and_batch_execution():
    captured_requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append({"url": str(request.url), "body": body})
        if str(request.url).endswith(":embedContent"):
            return httpx.Response(200, json={"embedding": {"values": [0.25] * 384}})
        return httpx.Response(
            200,
            json={
                "embeddings": [
                    {"values": [0.1] * 384},
                    {"values": [0.2] * 384},
                ]
            },
        )

    settings = Settings(
        EMBEDDING_PROVIDER="gemini",
        EMBEDDING_MODEL="mock-embedding",
        EMBEDDING_DIMENSIONS=384,
        GEMINI_API_KEY="test-gemini-key",
    )
    gateway = EmbeddingGateway(settings=settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway.provider._client = client

        single_resp = await gateway.embed(
            EmbeddingRequest(input="Query text", task_type="RETRIEVAL_QUERY")
        )
        batch_resp = await gateway.embed_batch(
            EmbeddingBatchRequest(inputs=["Doc 1", "Doc 2"], task_type="RETRIEVAL_DOCUMENT")
        )

    assert single_resp.provider == "gemini"
    assert single_resp.model == "gemini-embedding-001"
    assert single_resp.dimensions == 384
    assert batch_resp.provider == "gemini"
    assert batch_resp.model == "gemini-embedding-001"
    assert batch_resp.count == 2
    assert captured_requests[0]["body"]["taskType"] == "RETRIEVAL_QUERY"
    assert captured_requests[1]["body"]["requests"][0]["taskType"] == "RETRIEVAL_DOCUMENT"


@pytest.mark.anyio
async def test_base_embed_batch_preserves_task_type():
    seen_task_types: list[str | None] = []

    class RecordingProvider(BaseEmbeddingProvider):
        default_model = "rec-model"
        provider_name = "recording"

        async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
            seen_task_types.append(request.task_type)
            return EmbeddingResponse(
                embedding=[0.5, 0.5],
                dimensions=2,
                model=request.model or self.default_model,
                provider=self.provider_name,
            )

    provider = RecordingProvider()
    resp = await provider.embed_batch(
        EmbeddingBatchRequest(
            inputs=["alpha", "beta"],
            model="custom-model",
            dimensions=2,
            task_type="RETRIEVAL_DOCUMENT",
        )
    )
    assert resp.count == 2
    assert seen_task_types == ["RETRIEVAL_DOCUMENT", "RETRIEVAL_DOCUMENT"]


@pytest.mark.anyio
async def test_gemini_batch_chunks_over_100_inputs():
    batch_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        reqs = body["requests"]
        batch_sizes.append(len(reqs))
        return httpx.Response(
            200,
            json={"embeddings": [{"values": [0.01 * (i + 1)] * 384} for i in range(len(reqs))]},
        )

    inputs = [f"document chunk {i}" for i in range(105)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        resp = await provider.embed_batch(EmbeddingBatchRequest(inputs=inputs))

    assert batch_sizes == [100, 5]
    assert resp.count == 105
    assert len(resp.embeddings) == 105
    assert resp.dimensions == 384


@pytest.mark.anyio
async def test_gemini_http_403_timeout_and_connect_errors():
    def handler_403(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "forbidden"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_403)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingConfigurationError, match="authentication failed") as exc_info:
            await provider.embed(EmbeddingRequest(input="Forbidden"))
        assert "secret-test-key" not in str(exc_info.value)

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_timeout)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="timed out") as exc_info:
            await provider.embed(EmbeddingRequest(input="Timeout"))
        assert exc_info.value.status_code == 504

    def handler_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_connect)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="temporarily unavailable") as exc_info:
            await provider.embed(EmbeddingRequest(input="Connect error"))
        assert exc_info.value.status_code == 503


@pytest.mark.anyio
async def test_gemini_malformed_and_non_dict_json_rejected():
    def handler_bad_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not-valid-json", headers={"Content-Type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bad_json)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="malformed JSON"):
            await provider.embed(EmbeddingRequest(input="Bad JSON"))

    def handler_list_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2, 3])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_list_json)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="unexpected response format"):
            await provider.embed(EmbeddingRequest(input="List JSON"))


@pytest.mark.anyio
async def test_gemini_invalid_task_type_rejected():
    provider = GeminiEmbeddingProvider(api_key="secret-test-key")
    with pytest.raises(EmbeddingConfigurationError, match="Unsupported embedding task_type"):
        await provider.embed(EmbeddingRequest(input="Hello", task_type="CLASSIFICATION"))

    with pytest.raises(EmbeddingConfigurationError, match="Unsupported embedding task_type"):
        await provider.embed_batch(
            EmbeddingBatchRequest(inputs=["Hello"], task_type="SEMANTIC_SIMILARITY")
        )


@pytest.mark.anyio
async def test_gemini_batch_invalid_vectors_rejected():
    def handler_missing_values(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [{"wrong_key": [0.1] * 384}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_missing_values)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="batch item missing values"):
            await provider.embed_batch(EmbeddingBatchRequest(inputs=["one"]))

    def handler_bad_dims(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [{"values": [0.1] * 384}, {"values": [0.2] * 10}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_bad_dims)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="invalid vector"):
            await provider.embed_batch(EmbeddingBatchRequest(inputs=["one", "two"]))

    bad_vec = [0.1] * 383 + [math.nan]
    raw_body = json.dumps({"embeddings": [{"values": bad_vec}]}, allow_nan=True).encode("utf-8")

    def handler_nan(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw_body, headers={"Content-Type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_nan)) as client:
        provider = GeminiEmbeddingProvider(api_key="secret-test-key", client=client)
        with pytest.raises(EmbeddingProviderError, match="invalid vector"):
            await provider.embed_batch(EmbeddingBatchRequest(inputs=["one"]))
