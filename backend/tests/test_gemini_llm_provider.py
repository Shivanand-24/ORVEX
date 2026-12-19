import json
import httpx
import pytest

from app.llm.errors import (
    ConfigurationError,
    ProviderRequestError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RateLimitError,
)
from app.llm.providers.gemini import GeminiLLMProvider
from app.llm.schemas import LLMMessage, LLMRequest


@pytest.mark.anyio
async def test_gemini_native_request_contract_and_response_parsing():
    captured: dict = {}
    secret_key = "secret-gemini-api-key-do-not-leak"

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "Hello from "}, {"text": "native Gemini!"}],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 8,
                    "totalTokenCount": 20,
                },
                "modelVersion": "gemini-3.8-flash",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiLLMProvider(
            api_key=secret_key,
            default_model="gemini-3.8-flash",
            client=client,
        )
        req = LLMRequest(
            messages=[
                LLMMessage(role="system", content="Extra system rule."),
                LLMMessage(role="user", content="First question"),
                LLMMessage(role="assistant", content="First answer"),
                LLMMessage(role="user", content="Follow-up question"),
            ],
            system_instruction="Primary persona.",
            temperature=0.3,
            max_tokens=512,
        )
        resp = await provider.generate(req)

    assert captured["method"] == "POST"
    assert captured["url"] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"
    assert captured["headers"]["x-goog-api-key"] == secret_key
    assert "authorization" not in captured["headers"]
    assert secret_key not in captured["url"]

    body = captured["body"]
    assert body["systemInstruction"] == {
        "parts": [{"text": "Primary persona."}, {"text": "Extra system rule."}]
    }
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "First question"}]},
        {"role": "model", "parts": [{"text": "First answer"}]},
        {"role": "user", "parts": [{"text": "Follow-up question"}]},
    ]
    assert body["generationConfig"] == {"temperature": 0.3, "maxOutputTokens": 512}

    assert resp.content == "Hello from native Gemini!"
    assert resp.provider == "gemini"
    assert resp.model == "gemini-3.8-flash"
    assert resp.finish_reason == "STOP"
    assert resp.usage.input_tokens == 12
    assert resp.usage.output_tokens == 8
    assert resp.usage.total_tokens == 20


@pytest.mark.anyio
async def test_gemini_model_override_and_missing_usage_metadata():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "OK"}]},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiLLMProvider(api_key="test-key", client=client)
        resp = await provider.generate(
            LLMRequest(
                messages=[LLMMessage(role="user", content="Ping")],
                model="models/gemini-3.1-flash-lite-preview",
            )
        )

    assert captured["url"].endswith("/models/gemini-3.1-flash-lite-preview:generateContent")
    assert resp.model == "gemini-3.1-flash-lite-preview"
    assert resp.usage.input_tokens == 0
    assert resp.usage.output_tokens == 0
    assert resp.usage.total_tokens == 0


@pytest.mark.anyio
async def test_gemini_missing_api_key_raises_configuration_error():
    provider = GeminiLLMProvider(api_key=None)
    with pytest.raises(ConfigurationError, match="missing credentials"):
        await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))

    provider_blank = GeminiLLMProvider(api_key="   ")
    with pytest.raises(ConfigurationError, match="missing credentials"):
        await provider_blank.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))


@pytest.mark.anyio
async def test_gemini_empty_candidates_empty_text_and_blocked_responses():
    async def run_with_payload(payload: dict):
        transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=payload))
        async with httpx.AsyncClient(transport=transport) as client:
            provider = GeminiLLMProvider(api_key="test-key", client=client)
            return await provider.generate(
                LLMRequest(messages=[LLMMessage(role="user", content="Test")])
            )

    with pytest.raises(ProviderRequestError, match="empty completion"):
        await run_with_payload({"candidates": []})

    with pytest.raises(ProviderRequestError, match="empty completion"):
        await run_with_payload({"candidates": [{"content": {"parts": [{"text": "   "}]}}]})

    with pytest.raises(ProviderRequestError, match="blocked by safety filters"):
        await run_with_payload({"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}})

    with pytest.raises(ProviderRequestError, match="blocked by safety filters"):
        await run_with_payload(
            {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]}
        )


@pytest.mark.anyio
async def test_gemini_malformed_and_unexpected_json():
    transport_bad_json = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=b"not-json", headers={"Content-Type": "application/json"})
    )
    async with httpx.AsyncClient(transport=transport_bad_json) as client:
        provider = GeminiLLMProvider(api_key="test-key", client=client)
        with pytest.raises(ProviderRequestError, match="unreadable response"):
            await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))

    transport_list_json = httpx.MockTransport(lambda _r: httpx.Response(200, json=["unexpected"]))
    async with httpx.AsyncClient(transport=transport_list_json) as client:
        provider = GeminiLLMProvider(api_key="test-key", client=client)
        with pytest.raises(ProviderRequestError, match="unreadable response"):
            await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (400, ProviderRequestError),
        (401, ConfigurationError),
        (403, ConfigurationError),
        (429, RateLimitError),
        (500, ProviderUnavailableError),
        (503, ProviderUnavailableError),
    ],
)
async def test_gemini_http_error_mapping_and_safe_diagnostics(
    status_code: int,
    expected_exc: type[Exception],
    caplog: pytest.LogCaptureFixture,
):
    secret_key = "secret-key-must-never-appear"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"error": {"code": status_code, "status": "UPSTREAM_ERR", "message": "Upstream error detail"}},
            headers={"Retry-After": "12", "x-goog-request-id": "goog-req-999"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiLLMProvider(api_key=secret_key, client=client)
        with caplog.at_level("WARNING"):
            with pytest.raises(expected_exc) as exc_info:
                await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Secret user prompt")]))

    assert secret_key not in str(exc_info.value)
    assert secret_key not in caplog.text
    assert "Secret user prompt" not in caplog.text
    assert f"status={status_code}" in caplog.text
    assert "retry_after=12" in caplog.text
    assert "request_id=goog-req-999" in caplog.text
    assert "Upstream error detail" in caplog.text


@pytest.mark.anyio
async def test_gemini_timeout_and_connect_errors():
    def timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        provider = GeminiLLMProvider(api_key="test-key", client=client)
        with pytest.raises(ProviderTimeoutError):
            await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))

    def connect_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect_handler)) as client:
        provider = GeminiLLMProvider(api_key="test-key", client=client)
        with pytest.raises(ProviderUnavailableError):
            await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))


def test_gemini_base_url_validation():
    default_provider = GeminiLLMProvider(api_key="test-key")
    assert default_provider.base_url == "https://generativelanguage.googleapis.com/v1beta"

    custom_provider = GeminiLLMProvider(
        api_key="test-key",
        base_url="https://gemini-proxy.internal/v1beta/",
    )
    assert custom_provider.base_url == "https://gemini-proxy.internal/v1beta"

    for bad_url in (
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "https://example.com/v1/chat/completions",
        "ftp://invalid-scheme.local/v1beta",
    ):
        with pytest.raises(ConfigurationError):
            GeminiLLMProvider(api_key="test-key", base_url=bad_url)


@pytest.mark.anyio
async def test_gemini_system_only_messages_rejected():
    provider = GeminiLLMProvider(api_key="test-key")
    req = LLMRequest(messages=[LLMMessage(role="system", content="Only system instruction")])
    with pytest.raises(ProviderRequestError, match="could not be processed"):
        await provider.generate(req)


@pytest.mark.anyio
async def test_gemini_non_json_upstream_error_response(caplog: pytest.LogCaptureFixture):
    def html_502_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            content=b"<html><body>502 Bad Gateway</body></html>",
            headers={"Content-Type": "text/html", "x-goog-request-id": "req-html-502"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(html_502_handler)) as client:
        provider = GeminiLLMProvider(api_key="secret-key", client=client)
        with caplog.at_level("WARNING"):
            with pytest.raises(ProviderUnavailableError):
                await provider.generate(LLMRequest(messages=[LLMMessage(role="user", content="Hi")]))

    assert "status=502" in caplog.text
    assert "request_id=req-html-502" in caplog.text
    assert "<html>" not in caplog.text
    assert "secret-key" not in caplog.text
