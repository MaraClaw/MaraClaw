"""LLM client factory and high-level chat helpers."""

from __future__ import annotations

from typing import Literal, TypedDict, assert_never

from app.services.llm.attribution import is_openrouter_endpoint
from app.services.llm.base import ChunkCallback, LLMClient, LLMError, ThinkingCallback, ToolDefinition
from app.services.llm.client_cache import cache_get, cache_put, fingerprint_secret
from app.services.llm.providers import AnthropicClient, GeminiClient, OpenAICompatibleClient, OpenAIResponsesClient
from app.services.llm.registry import (
    get_max_tokens,
    get_provider_base_url,
    get_provider_spec,
    normalize_provider,
)
from app.services.llm.types import LLMMessage, LLMToolCall, LLMUsage, OpenAIMessage, OpenRouterCache


class UnknownProviderError(LLMError):
    provider: str

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(f"Unregistered LLM provider: {provider!r}")


class ChatChoiceMessage(TypedDict):
    """Assistant message returned by the chat helper surface."""

    role: Literal["assistant"]
    content: str
    tool_calls: list[LLMToolCall] | None


class ChatChoice(TypedDict):
    """OpenAI-style completed chat choice."""

    message: ChatChoiceMessage
    finish_reason: str


class ChatCompletion(TypedDict):
    """OpenAI-style response returned by the chat helper surface."""

    choices: list[ChatChoice]
    model: str
    usage: LLMUsage


def _openrouter_cache(base_url: str | None, model: str) -> OpenRouterCache | None:
    """How a request with tools asks OpenRouter to cache its prompt."""
    if not is_openrouter_endpoint(base_url):
        return None
    model_id = model.strip().lower()
    if model_id.startswith(("anthropic/", "~anthropic/")):
        return "automatic"
    if model_id.startswith("qwen/"):
        return "markers"
    return None


def create_llm_client(
    provider: str,
    api_key: str,
    model: str,
    base_url: str | None = None,
    timeout: float = 120.0,
    stream_only: bool = False,
) -> LLMClient:
    """Create an LLM client for the given provider.

    ``stream_only`` is for subscription backends that reject non-streaming requests: ``complete`` then reads the
    event stream. Anthropic and Gemini clients ignore it.

    Wrappers with the same provider, model, endpoint, timeout, and key are
    reused. HTTP connections live in a process-wide pool, so ``close()`` on a
    wrapper does not drop TLS reuse for the next caller.
    """
    normalized_provider = normalize_provider(provider)
    spec = get_provider_spec(normalized_provider)
    if spec is None:
        raise UnknownProviderError(normalized_provider)
    final_base_url = get_provider_base_url(normalized_provider, base_url)
    cache_key = (
        "factory",
        normalized_provider,
        model,
        final_base_url or "",
        timeout,
        stream_only,
        fingerprint_secret(api_key),
    )
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    built: LLMClient
    match spec.protocol:
        case "anthropic":
            built = AnthropicClient(
                api_key=api_key,
                base_url=final_base_url,
                model=model,
                timeout=timeout,
            )
        case "openai_responses":
            built = OpenAIResponsesClient(
                api_key=api_key,
                base_url=final_base_url,
                model=model,
                timeout=timeout,
                supports_tool_choice=spec.supports_tool_choice,
                stream_only=stream_only,
            )
        case "gemini":
            built = GeminiClient(
                api_key=api_key,
                base_url=final_base_url,
                model=model,
                timeout=timeout,
                supports_tool_choice=spec.supports_tool_choice,
            )
        case "openai_compatible":
            built = OpenAICompatibleClient(
                api_key=api_key,
                base_url=final_base_url,
                model=model,
                timeout=timeout,
                supports_tool_choice=spec.supports_tool_choice,
                supports_cache_control=normalized_provider == "qwen",
                openrouter_cache=_openrouter_cache(final_base_url, model),
                stream_only=stream_only,
            )
        case _:
            assert_never(spec.protocol)
    return cache_put(cache_key, built)


async def chat_complete(
    provider: str,
    api_key: str,
    model: str,
    messages: list[OpenAIMessage],
    base_url: str | None = None,
    tools: list[ToolDefinition] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    request_timeout: float = 120.0,
) -> ChatCompletion:
    """High-level function for non-streaming chat completion."""
    client = create_llm_client(provider, api_key, model, base_url, request_timeout)

    try:
        llm_messages = [
            LLMMessage(
                role=message["role"],
                content=message.get("content"),
                tool_calls=message.get("tool_calls"),
                tool_call_id=message.get("tool_call_id"),
                reasoning_content=message.get("reasoning_content"),
            )
            for message in messages
        ]
        response = await client.complete(
            messages=llm_messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens or get_max_tokens(provider, model),
        )

        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": response.content,
                        "tool_calls": response.tool_calls or None,
                    },
                    "finish_reason": response.finish_reason or "stop",
                }
            ],
            "model": response.model or model,
            "usage": response.usage or {},
        }
    finally:
        await client.close()


async def chat_stream(
    provider: str,
    api_key: str,
    model: str,
    messages: list[OpenAIMessage],
    base_url: str | None = None,
    tools: list[ToolDefinition] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    request_timeout: float = 120.0,
    on_chunk: ChunkCallback | None = None,
    on_thinking: ThinkingCallback | None = None,
) -> ChatCompletion:
    """High-level function for streaming chat completion."""
    client = create_llm_client(provider, api_key, model, base_url, request_timeout)

    try:
        llm_messages = [
            LLMMessage(
                role=message["role"],
                content=message.get("content"),
                tool_calls=message.get("tool_calls"),
                tool_call_id=message.get("tool_call_id"),
                reasoning_content=message.get("reasoning_content"),
            )
            for message in messages
        ]
        response = await client.stream(
            messages=llm_messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens or get_max_tokens(provider, model),
            on_chunk=on_chunk,
            on_thinking=on_thinking,
        )

        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": response.content,
                        "tool_calls": response.tool_calls or None,
                    },
                    "finish_reason": response.finish_reason or "stop",
                }
            ],
            "model": response.model or model,
            "usage": response.usage or {},
        }
    finally:
        await client.close()


__all__ = [
    "UnknownProviderError",
    "chat_complete",
    "chat_stream",
    "create_llm_client",
]
