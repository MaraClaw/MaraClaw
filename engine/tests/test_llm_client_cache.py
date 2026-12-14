"""LLM client factory cache and shared HTTP pool."""

from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

import httpx
import pytest
from tests.llm_retry_fakes import install_provider_health, trip

from app.config import get_settings
from app.core.security import encrypt_data
from app.core.stored_credentials import seal_credential
from app.dao.credential_contexts import model_key_context
from app.records.llm import LLMModelRecord
from app.services.llm import create_llm_client, create_llm_client_from_model
from app.services.llm.client_cache import reset_llm_client_cache
from app.services.llm.http_pool import aclose_http_pool, acquire_httpx
from app.services.llm.provider_health import is_unavailable
from app.services.llm.providers.openai_compatible import OpenAICompatibleClient
from app.services.llm.providers.openai_responses import OpenAIResponsesClient


@dataclass(frozen=True, slots=True)
class _CacheModel:
    id: UUID | str
    auth_kind: str
    api_key_encrypted: str
    oauth_account_id: str | None
    provider: str
    model: str
    base_url: str
    request_timeout: int


@pytest.fixture(autouse=True)
def _reset_clients():
    reset_llm_client_cache()
    yield
    reset_llm_client_cache()


def test_create_llm_client_reuses_same_wrapper_for_identical_config():
    first = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=30)
    second = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=30)
    other_key = create_llm_client("openai", "sk-other", "gpt-6.2-sol", timeout=30)
    other_timeout = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=60)
    assert first is second
    assert first is not other_key
    assert first is not other_timeout


def test_create_llm_client_from_model_reuses_row_and_skips_rebuild():
    row_id = UUID("11111111-1111-1111-1111-111111111111")
    row = _CacheModel(
        id=row_id,
        auth_kind="api_key",
        api_key_encrypted=seal_credential("key", model_key_context(None, row_id)),
        oauth_account_id=None,
        provider="openai",
        model="gpt-6.2-sol",
        base_url="https://api.openai.com/v1",
        request_timeout=45,
    )
    first = create_llm_client_from_model(row)
    second = create_llm_client_from_model(row)
    rotated = replace(row, api_key_encrypted=seal_credential("key-rotated", model_key_context(None, row_id)))
    third = create_llm_client_from_model(rotated)
    assert first is second
    assert first is not third
    assert type(first) is OpenAICompatibleClient


def test_chatgpt_subscription_cache_includes_account_and_kind():
    row = _CacheModel(
        id="22222222-2222-2222-2222-222222222222",
        auth_kind="chatgpt_subscription",
        api_key_encrypted=encrypt_data("oa", get_settings().SECRET_KEY),
        oauth_account_id="acct-a",
        provider="openai",
        model="gpt-5.4",
        base_url="https://chatgpt.com/backend-api/codex",
        request_timeout=120,
    )
    first = create_llm_client_from_model(row)
    second = create_llm_client_from_model(row)
    other_acct = replace(row, oauth_account_id="acct-b")
    third = create_llm_client_from_model(other_acct)
    assert type(first) is OpenAIResponsesClient
    assert first is second
    assert first is not third


@pytest.mark.asyncio
async def test_close_does_not_destroy_pooled_http_or_cached_wrapper():
    client = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=12)
    assert type(client) is OpenAICompatibleClient
    http = await client._get_client()
    assert http is acquire_httpx(12)
    await client.close()
    assert client._client is None
    again = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=12)
    assert again is client
    reused = await client._get_client()
    assert reused is http
    assert reused.is_closed is False


async def test_pooled_client_sends_no_set_cookie_back_on_a_redirect_or_a_later_request(
    monkeypatch: pytest.MonkeyPatch,
):
    seen: list[httpx.Request] = []

    async def answer(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        headers = {"Set-Cookie": "session=tenant-a"}
        if request.url.path == "/v1/start":
            return httpx.Response(302, headers={**headers, "Location": "/v1/final"})
        return httpx.Response(200, headers=headers)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    client = acquire_httpx(7.5)
    try:
        redirected = await client.get("https://llm.example/v1/start")
        await client.get("https://llm.example/v1/later")
    finally:
        await aclose_http_pool()

    assert redirected.status_code == 200
    assert [request.url.path for request in seen] == ["/v1/start", "/v1/final", "/v1/later"]
    assert [request.headers.get("Cookie") for request in seen] == [None, None, None]


def test_cache_expires_and_wipes_api_key(monkeypatch):
    from app.services.llm import client_cache

    monkeypatch.setattr(client_cache, "_TTL_SECONDS", 0)
    first = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=8)
    assert first.api_key == "sk-live"
    second = create_llm_client("openai", "sk-live", "gpt-6.2-sol", timeout=8)
    assert second is not first
    assert first.api_key == ""


def _model_row(row_id: UUID) -> LLMModelRecord:
    return LLMModelRecord(
        id=row_id,
        provider="openai",
        model="gpt-6.2-sol",
        base_url="https://api.openai.com/v1",
        api_key_encrypted=seal_credential("key", model_key_context(None, row_id)),
        label="row",
        request_timeout=45,
    )


def test_a_rebuilt_wrapper_keeps_its_rows_circuit_and_a_neighbour_row_is_unaffected(
    monkeypatch: pytest.MonkeyPatch,
):
    # Given two rows with the same provider, model and key, and the first one's circuit open.
    tracker, clock = install_provider_health(monkeypatch)
    sick = _model_row(UUID("22222222-2222-2222-2222-222222222222"))
    neighbour = _model_row(UUID("33333333-3333-3333-3333-333333333333"))
    first = create_llm_client_from_model(sick)
    trip(tracker, sick)
    # When the cache drops and rebuilds the wrapper.
    reset_llm_client_cache()
    rebuilt = create_llm_client_from_model(sick)
    # Then the circuit belongs to the row, not the wrapper: it is still open and the neighbour is not.
    assert rebuilt is not first
    assert is_unavailable(sick)
    assert not is_unavailable(neighbour)
    clock.advance(30)
    assert not is_unavailable(sick)


def test_an_expired_wrapper_does_not_reset_the_circuit(monkeypatch: pytest.MonkeyPatch):
    from app.services.llm import client_cache

    tracker, _clock = install_provider_health(monkeypatch)
    row = _model_row(UUID("44444444-4444-4444-4444-444444444444"))
    monkeypatch.setattr(client_cache, "_TTL_SECONDS", 0)
    first = create_llm_client_from_model(row)
    trip(tracker, row)
    second = create_llm_client_from_model(row)
    assert second is not first
    assert is_unavailable(row)
