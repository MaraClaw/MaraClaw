"""Pool rows become OpenClaw ``models.providers`` entries only where the endpoint leaves the guest default."""

import re
from collections.abc import Mapping
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.core.json_types import JsonObject
from app.core.stored_credentials import seal_credential
from app.dao.credential_contexts import model_key_context
from app.records.llm import LLMModelRecord
from app.services.guest_providers import GuestEndpoints, guest_provider_env_key, resolve_guest_endpoints
from app.services.llm.registry import PROVIDER_REGISTRY
from app.services.service_contracts import OpenClawProviderEntry


def row(
    provider: str,
    name: str = "m1",
    *,
    key: str = "sk-test",
    base_url: str | None = None,
    supports_vision: bool = False,
    max_output_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> LLMModelRecord:
    model_id = uuid4()
    sealed = seal_credential(key, model_key_context(None, model_id)) if key else ""
    return LLMModelRecord(
        model_id,
        provider,
        name,
        sealed,
        name,
        base_url=base_url,
        supports_vision=supports_vision,
        max_output_tokens=max_output_tokens,
        reasoning_effort=reasoning_effort,
    )


PROVIDERS = TypeAdapter(dict[str, OpenClawProviderEntry])


def entries(endpoints: GuestEndpoints, env: Mapping[str, object] | None = None) -> dict[str, OpenClawProviderEntry]:
    return PROVIDERS.validate_python(endpoints.providers(env or {}), strict=True)


def model_ids(entry: OpenClawProviderEntry) -> list[str]:
    return [model["id"] for model in entry.get("models", [])]


def providers(*rows: LLMModelRecord | None) -> dict[str, OpenClawProviderEntry]:
    env: JsonObject = {guest_provider_env_key(r.provider): "secret" for r in rows if r is not None}
    return entries(resolve_guest_endpoints(*rows), env)


@pytest.mark.parametrize(
    ("provider", "default"),
    [
        ("openai", "https://api.openai.com/v1"),
        ("grok", "https://api.x.ai/v1"),
        ("xai", "https://api.x.ai/v1"),
        ("openrouter", "https://openrouter.ai/api/v1"),
        ("vllm", "http://localhost:8000/v1"),
        ("sglang", "http://localhost:30000/v1"),
    ],
)
@pytest.mark.parametrize("spelling", ["{}", "{}/", " {}/ ", None])
def test_a_bundled_id_at_its_default_endpoint_gets_no_entry(provider: str, default: str, spelling: str | None) -> None:
    base_url = spelling.format(default) if spelling is not None else None

    assert providers(row(provider, base_url=base_url)) == {}


@pytest.mark.parametrize(
    ("provider", "guest_id"),
    [
        ("openai", "openai"),
        ("grok", "xai"),
        ("x-ai", "xai"),
        ("openrouter", "openrouter"),
        ("vllm", "vllm"),
        ("sglang", "sglang"),
    ],
)
def test_a_bundled_id_moved_off_its_default_gets_only_a_base_url(provider: str, guest_id: str) -> None:
    assert providers(row(provider, base_url="https://llm.example/v1/")) == {
        guest_id: {"baseUrl": "https://llm.example/v1"}
    }


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "ollama", "azure", "minimax"])
def test_providers_the_guest_cannot_reach_through_an_openai_compatible_entry_get_none(provider: str) -> None:
    assert providers(row(provider, base_url="https://llm.example/v1")) == {}


@pytest.mark.parametrize(
    ("provider", "env_key"),
    [
        ("deepseek", "DEEPSEEK_API_KEY"),
        ("qwen", "QWEN_API_KEY"),
        ("zhipu", "ZHIPU_API_KEY"),
        ("baidu", "BAIDU_API_KEY"),
        ("kimi", "KIMI_API_KEY"),
        ("custom", "CUSTOM_API_KEY"),
    ],
)
def test_a_provider_without_a_bundled_id_gets_a_full_entry(provider: str, env_key: str) -> None:
    result = entries(resolve_guest_endpoints(row(provider, base_url="https://llm.example/v1/")), {env_key: "secret"})

    assert result == {
        provider: {
            "baseUrl": "https://llm.example/v1",
            "api": "openai-completions",
            "apiKey": "${" + env_key + "}",
            "models": [{"id": "m1", "name": "m1"}],
        }
    }


def test_a_provider_without_a_bundled_id_keeps_its_entry_at_the_registry_default() -> None:
    result = providers(row("deepseek", "deepseek-v4-pro", base_url="https://api.deepseek.com/v1"))

    assert result["deepseek"] == {
        "baseUrl": "https://api.deepseek.com/v1",
        "api": "openai-completions",
        "apiKey": "${DEEPSEEK_API_KEY}",
        "models": [{"id": "deepseek-v4-pro", "name": "deepseek-v4-pro"}],
    }


def test_a_row_with_no_base_url_uses_the_registry_default_when_the_provider_has_no_bundled_id() -> None:
    assert providers(row("qwen"))["qwen"]["baseUrl"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"


def test_a_provider_with_no_default_and_no_base_url_gets_no_entry() -> None:
    assert providers(row("custom")) == {}


def test_a_responses_provider_gets_the_responses_api() -> None:
    result = entries(resolve_guest_endpoints(row("openai-response", base_url="https://llm.example/v1")))

    assert result["openai-response"] == {
        "baseUrl": "https://llm.example/v1",
        "api": "openai-responses",
        "models": [{"id": "m1", "name": "m1"}],
    }


def test_a_keyed_responses_row_references_its_underscore_env_name() -> None:
    endpoints = resolve_guest_endpoints(row("openai-response", base_url="https://llm.example/v1"))

    result = entries(endpoints, {"OPENAI_RESPONSE_API_KEY": "secret"})

    assert result["openai-response"].get("api") == "openai-responses"
    assert result["openai-response"].get("apiKey") == "${OPENAI_RESPONSE_API_KEY}"


def test_an_env_name_the_guest_cannot_resolve_is_never_referenced() -> None:
    endpoints = resolve_guest_endpoints(row("z.ai", base_url="https://llm.example/v1"))

    result = entries(endpoints, {"Z.AI_API_KEY": "secret"})

    assert result["z.ai"].get("api") == "openai-completions"
    assert "apiKey" not in result["z.ai"]


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("openai-response", "OPENAI_RESPONSE_API_KEY"),
        ("openai_response", "OPENAI_RESPONSE_API_KEY"),
        ("grok", "XAI_API_KEY"),
        ("x-ai", "XAI_API_KEY"),
        ("openai", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("deepseek", "DEEPSEEK_API_KEY"),
        ("z.ai", "Z.AI_API_KEY"),
        (" custom ", "CUSTOM_API_KEY"),
        ("", ""),
    ],
)
def test_guest_env_key(provider: str, expected: str) -> None:
    assert guest_provider_env_key(provider) == expected


def test_only_the_xai_and_the_hyphenated_registry_ids_differ_from_their_plain_env_name() -> None:
    differing = {name for name in PROVIDER_REGISTRY if guest_provider_env_key(name) != f"{name.upper()}_API_KEY"}

    assert differing == {"grok", "openai-response"}


def test_every_registry_provider_has_an_env_name_a_reference_can_use() -> None:
    assert all(re.fullmatch(r"[A-Z][A-Z0-9_]*", guest_provider_env_key(name)) for name in PROVIDER_REGISTRY)


def test_a_keyless_row_gets_no_api_key_reference() -> None:
    result = providers(row("custom", key="", base_url="https://llm.example/v1"))

    assert "apiKey" not in result["custom"]


def test_a_key_the_guest_does_not_receive_is_never_referenced() -> None:
    result = entries(resolve_guest_endpoints(row("custom", base_url="https://llm.example/v1")))

    assert "apiKey" not in result["custom"]


def test_model_capabilities_reach_the_entry() -> None:
    result = providers(
        row(
            "custom",
            "vision-1",
            base_url="https://llm.example/v1",
            supports_vision=True,
            max_output_tokens=2048,
            reasoning_effort="high",
        )
    )

    assert result["custom"].get("models") == [
        {"id": "vision-1", "name": "vision-1", "maxTokens": 2048, "input": ["text", "image"], "reasoning": True}
    ]


def test_a_reasoning_effort_of_none_leaves_reasoning_off() -> None:
    result = providers(row("custom", base_url="https://llm.example/v1", reasoning_effort="none"))

    assert result["custom"].get("models") == [{"id": "m1", "name": "m1"}]


def test_primary_and_fallback_on_one_endpoint_share_one_entry() -> None:
    primary = row("custom", "a", base_url="https://llm.example/v1/")
    fallback = row("custom", "b", base_url="https://llm.example/v1")

    endpoints = resolve_guest_endpoints(primary, fallback)

    assert endpoints.conflicts == ()
    assert model_ids(entries(endpoints)["custom"]) == ["a", "b"]


def test_rows_of_one_provider_on_different_endpoints_keep_the_first_and_report_the_conflict() -> None:
    primary = row("custom", "a", base_url="https://one.example/v1")
    fallback = row("custom", "b", base_url="https://two.example/v1")

    endpoints = resolve_guest_endpoints(primary, fallback)

    assert endpoints.conflicts == ("custom",)
    result = entries(endpoints)
    assert result["custom"]["baseUrl"] == "https://one.example/v1"
    assert model_ids(result["custom"]) == ["a"]


def test_a_fallback_moved_off_the_default_does_not_redirect_a_primary_on_it() -> None:
    primary = row("openai")
    fallback = row("openai", "gpt-other", base_url="https://llm.example/v1")

    endpoints = resolve_guest_endpoints(primary, fallback)

    assert entries(endpoints) == {}
    assert endpoints.conflicts == ("openai",)


def test_the_row_that_supplies_the_key_owns_the_endpoint() -> None:
    keyless = row("custom", "a", key="", base_url="https://one.example/v1")
    keyed = row("custom", "b", base_url="https://two.example/v1")

    endpoints = resolve_guest_endpoints(keyless, keyed)

    assert entries(endpoints, {"CUSTOM_API_KEY": "secret"})["custom"]["baseUrl"] == "https://two.example/v1"
    assert endpoints.conflicts == ("custom",)


def test_two_providers_each_get_their_own_entry() -> None:
    result = providers(
        row("openai", base_url="https://one.example/v1"), row("deepseek", base_url="https://two.example/v1")
    )

    assert set(result) == {"openai", "deepseek"}
