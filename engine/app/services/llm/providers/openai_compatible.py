"""OpenAI-compatible LLM provider client."""

from __future__ import annotations

import json
import re
from typing import ClassVar, Final, override

import httpx

from app.config import get_settings
from app.core.json_types import (
    JsonObject,
    is_any_list,
    is_str_dict,
    json_as_int,
    json_as_str,
    json_as_str_or,
    json_loads_value,
    json_object_from,
    json_object_from_response,
    object_list_from_row,
)
from app.core.logging import get_logging_service, logger
from app.core.logging.levels import DEBUG
from app.core.work_metrics import mark_first_output
from app.services.llm.answer_entry import answer_entry
from app.services.llm.attribution import openrouter_attribution_headers
from app.services.llm.base import (
    ChunkCallback,
    LLMClient,
    LLMError,
    ThinkingCallback,
    ToolCallback,
    ToolCallbackData,
    ToolDefinition,
)
from app.services.llm.retry_policy import (
    StreamDelivery,
    StreamIncompleteError,
    call_with_retry,
    raise_for_status,
    stream_http_error,
)
from app.services.llm.stream_deadline import deadline_lines
from app.services.llm.types import (
    LLMMessage,
    LLMResponse,
    LLMStreamChunk,
    LLMToolCall,
    LLMUsage,
    OpenRouterCache,
)

# The system prompt has its own marker, so that its dynamic part never gets one.
_UNMARKED_ROLES: Final = frozenset({"system"})
_CACHE_READ_KEYS: Final = ("cached_tokens", "cache_read_tokens", "cache_read_input_tokens")
_CACHE_WRITE_KEYS: Final = ("cache_creation_tokens", "cache_creation_input_tokens")


def _usage_from_json(value: object) -> LLMUsage | None:
    usage_obj = json_object_from(value)
    if not usage_obj:
        return None
    usage: LLMUsage = {}
    for key, raw in usage_obj.items():
        if isinstance(raw, int) and not isinstance(raw, bool):
            usage[key] = raw
    details = json_object_from(usage_obj.get("prompt_tokens_details"))
    if usage.keys().isdisjoint(_CACHE_READ_KEYS) and (read := json_as_int(details.get("cached_tokens"))):
        usage["cached_tokens"] = read
    if usage.keys().isdisjoint(_CACHE_WRITE_KEYS) and (written := json_as_int(details.get("cache_write_tokens"))):
        usage["cache_creation_tokens"] = written
    return usage or None


def _first_json_object(value: object) -> JsonObject:
    if is_any_list(value) and value:
        items = list[object](value)
        return json_object_from(items[0])
    return json_object_from(value)


def _request_chars(messages: list[LLMMessage]) -> int:
    """Characters of text, image data and tool arguments, counted without serializing them."""
    total = 0
    for message in messages:
        total += len(message.dynamic_content or "") + len(message.reasoning_content or "")
        if isinstance(message.content, str):
            total += len(message.content)
        else:
            for part in message.content or []:
                image = part.get("image_url") or {}
                total += len(part.get("text") or "") + len(image.get("url") or "")
        for call in message.tool_calls or []:
            function = call.get("function") or {}
            arguments = function.get("arguments")
            total += len(arguments) if isinstance(arguments, str) else 0
    return total


class OpenAICompatibleClient(LLMClient):
    """Client for OpenAI-compatible APIs (OpenAI, DeepSeek, Qwen, etc.)."""

    DEFAULT_BASE_URL: ClassVar[str] = "https://api.openai.com/v1"

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
        supports_tool_choice: bool = True,
        supports_cache_control: bool = False,
        stream_only: bool = False,
        openrouter_cache: OpenRouterCache | None = None,
    ):
        super().__init__(api_key, base_url or self.DEFAULT_BASE_URL, model, timeout)
        self.supports_tool_choice: bool = supports_tool_choice
        self.supports_cache_control: bool = supports_cache_control
        self.stream_only: bool = stream_only
        self.openrouter_cache: OpenRouterCache | None = openrouter_cache
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        from app.services.llm.http_pool import acquire_httpx

        if self._client is None or self._client.is_closed:
            self._client = acquire_httpx(self.timeout)
        return self._client

    @override
    def _get_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            **openrouter_attribution_headers(self._normalize_base_url(), get_settings().APP_NAME),
        }

    def _normalize_base_url(self) -> str:
        """Normalize base URL by stripping trailing /chat/completions."""
        url = (self.base_url or self.DEFAULT_BASE_URL).rstrip("/")
        return url.removesuffix("/chat/completions")

    def _build_payload(
        self,
        messages: list[LLMMessage],
        tools: list[ToolDefinition] | None,
        temperature: float | None,
        max_tokens: int | None,
        stream: bool = False,
        **kwargs: object,
    ) -> dict[str, object]:
        """Build request payload."""
        mark_cache = self.supports_cache_control or (bool(tools) and self.openrouter_cache == "markers")
        messages_payload = self._messages_to_openai_payload(messages, mark_cache=mark_cache)
        if get_logging_service().is_enabled_for(DEBUG):
            logger.debug(
                "[LLM] Request: model={} messages={} chars={}", self.model, len(messages), _request_chars(messages)
            )
        payload: dict[str, object] = {
            "model": self.model,
            "messages": messages_payload,
            "stream": stream,
        }
        if temperature is not None:
            payload["temperature"] = temperature

        # Request usage stats in streaming responses (OpenAI extension)
        if stream:
            payload["stream_options"] = {"include_usage": True}

        if max_tokens not in (None, 0):
            payload["max_tokens"] = max_tokens

        if tools is not None and tools:
            payload["tools"] = tools
            if self.supports_tool_choice:
                payload["tool_choice"] = "auto"
                payload["parallel_tool_calls"] = True
            if self.openrouter_cache == "automatic":
                payload["cache_control"] = {"type": "ephemeral"}

        from app.services.llm.reasoning import apply_reasoning_effort

        apply_reasoning_effort(
            payload,
            provider=str(kwargs.pop("llm_provider", "") or ""),
            effort=kwargs.pop("reasoning_effort", None),
        )
        payload.update(kwargs)

        return payload

    def _messages_to_openai_payload(self, messages: list[LLMMessage], *, mark_cache: bool) -> list[dict[str, object]]:
        """Convert messages, optionally adding DashScope/OpenAI-compatible cache hints."""
        if not mark_cache:
            return [dict(message.to_openai_format()) for message in messages]

        payload: list[dict[str, object]] = []
        system_marked = False

        for msg in messages:
            if msg.role == "system":
                formatted: dict[str, object] = {"role": "system"}
                content_blocks: list[JsonObject] = []

                if isinstance(msg.content, str) and msg.content:
                    content_blocks.append({"type": "text", "text": msg.content})
                elif isinstance(msg.content, list):
                    content_blocks = [dict(json_object_from(part)) for part in msg.content if is_str_dict(part)]
                if not system_marked:
                    system_marked = self._mark_last_text_block_cacheable(content_blocks)

                if msg.dynamic_content not in (None, ""):
                    content_blocks.append(
                        {
                            "type": "text",
                            "text": f"\n\n{msg.dynamic_content}",
                        }
                    )

                if content_blocks:
                    formatted["content"] = content_blocks
                if msg.tool_calls is not None and msg.tool_calls:
                    formatted["tool_calls"] = msg.tool_calls
                payload.append(formatted)
                continue

            payload.append(dict(msg.to_openai_format()))

        # The previous request ended right before the last answer. It keeps a marker, because the provider looks back
        # only 20 content blocks from each one and a round of parallel results can be longer.
        previous_end = max((i for i, m in enumerate(payload) if m.get("role") == "assistant"), default=0)
        self._mark_newest_text(payload, previous_end)
        self._mark_newest_text(payload, len(payload))
        return payload

    def _mark_newest_text(self, payload: list[dict[str, object]], end: int) -> None:
        """Mark the last message before ``end`` that has text."""
        for index in range(end - 1, -1, -1):
            if payload[index].get("role") in _UNMARKED_ROLES:
                continue
            marked = self._with_cache_control_on_message(payload[index])
            if marked is not payload[index]:
                payload[index] = marked
                return

    def _with_cache_control_on_message(self, message: dict[str, object]) -> dict[str, object]:
        content = message.get("content")
        if isinstance(content, str) and content:
            message = dict(message)
            message["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
            return message
        if is_any_list(content):
            blocks: list[JsonObject] = [dict(json_object_from(part)) for part in content if is_str_dict(part)]
            if self._mark_last_text_block_cacheable(blocks):
                message = dict(message)
                message["content"] = blocks
        return message

    def _mark_last_text_block_cacheable(self, blocks: list[JsonObject]) -> bool:
        for part in reversed(blocks):
            if part.get("type") == "text" and (text := part.get("text")) is not None and text:
                part["cache_control"] = {"type": "ephemeral"}
                return True
        return False

    def _parse_stream_line(
        self,
        line: str,
        in_think: bool,
        tag_buffer: str,
        json_buffer: str = "",
    ) -> tuple[LLMStreamChunk, bool, str, str]:
        """Parse a single SSE line from stream.

        Returns (chunk, new_in_think, new_tag_buffer, new_json_buffer).
        The json_buffer accumulates partial JSON from non-standard APIs that
        split a single JSON object across multiple data: lines.
        A top-level ``error``, an ``error`` of the answer choice, or its ``finish_reason`` of ``error`` raises: a
        failed answer is never a finished one (``length`` and ``content_filter`` are answers).
        """
        chunk = LLMStreamChunk()

        # SSE spec: "data:" may or may not have a space after the colon
        if line.startswith("data: "):
            data_str = line[6:]
        elif line.startswith("data:"):
            data_str = line[5:]
        else:
            # Non-data lines (comments, event types, empty) - never buffer
            return chunk, in_think, tag_buffer, json_buffer

        data_str = data_str.strip()
        if not data_str:
            return chunk, in_think, tag_buffer, json_buffer

        if data_str == "[DONE]":
            chunk.is_finished = True
            return chunk, in_think, tag_buffer, ""

        # Accumulate into json_buffer for split JSON handling
        if json_buffer:
            json_buffer += data_str
        else:
            json_buffer = data_str

        try:
            parsed = json_loads_value(json_buffer)
            json_buffer = ""  # Reset on successful parse
        except json.JSONDecodeError:
            # Cap buffer at 64KB to prevent memory leaks
            if len(json_buffer) > 65536:
                logger.warning("[LLM] JSON buffer exceeded 64KB, discarding")
                json_buffer = ""
            return chunk, in_think, tag_buffer, json_buffer

        data = json_object_from(parsed)
        if "error" in data:
            raise LLMError(f"Stream error: {data['error']}")

        # Parse usage from stream (returned in the final chunk with include_usage)
        if (usage := data.get("usage")) is not None and usage:
            chunk.usage = _usage_from_json(data.get("usage"))

        choice = answer_entry(data.get("choices"))
        if choice is None:
            return chunk, in_think, tag_buffer, json_buffer
        if (choice_error := choice.get("error")) is not None and choice_error:
            raise LLMError(f"Stream error: {choice_error}")
        delta = json_object_from(choice.get("delta"))

        finish_reason = json_as_str(choice.get("finish_reason"))
        if finish_reason == "error":
            raise LLMError("Stream error: the provider ended the answer with finish_reason 'error'")
        if finish_reason not in (None, ""):
            chunk.finish_reason = finish_reason

        # Reasoning content (DeepSeek R1)
        reasoning = json_as_str(delta.get("reasoning_content"))
        if reasoning not in (None, ""):
            chunk.reasoning_content = reasoning

        # Regular content with think tag filtering
        text = json_as_str(delta.get("content"))
        if text not in (None, ""):
            chunk.content, in_think, tag_buffer = self._filter_think_tags(text, in_think, tag_buffer)

        # Tool calls
        tool_calls_raw = delta.get("tool_calls")
        if isinstance(tool_calls_raw, list) and tool_calls_raw:
            tool_call_items = list[object](tool_calls_raw)
            tc_obj = json_object_from(tool_call_items[0])
            fn = json_object_from(tc_obj.get("function"))
            args_raw: object = fn.get("arguments")
            if is_str_dict(args_raw):
                arguments: str = json.dumps(json_object_from(args_raw), ensure_ascii=False)
            elif isinstance(args_raw, str):
                arguments = args_raw
            else:
                arguments = json_as_str_or(args_raw)
            chunk.tool_call = {
                "id": json_as_str_or(tc_obj.get("id")),
                "index": json_as_int(tc_obj.get("index")),
                "function": {
                    "name": json_as_str_or(fn.get("name")),
                    "arguments": arguments,
                },
            }

        return chunk, in_think, tag_buffer, json_buffer

    def _filter_think_tags(self, text: str, in_think: bool, tag_buffer: str) -> tuple[str, bool, str]:
        """Filter out <think>...</think> tags from content.

        Returns (filtered_content, new_in_think, new_tag_buffer).
        """
        tag_buffer += text
        emit = ""
        i = 0
        buf = tag_buffer

        while i < len(buf):
            if not in_think:
                # Look for <think open tag
                if buf[i] == "<":
                    tag_candidate = buf[i:]
                    if tag_candidate.startswith("<think>"):
                        in_think = True
                        i += len("<think>")
                        continue
                    if "<think>".startswith(tag_candidate):
                        # Partial match - keep in buffer
                        break
                    emit += buf[i]
                    i += 1
                else:
                    emit += buf[i]
                    i += 1
            else:
                # Inside think - look for </think> close tag
                if buf[i] == "<":
                    tag_candidate = buf[i:]
                    if tag_candidate.startswith("</think>"):
                        in_think = False
                        i += len("</think>")
                        continue
                    if "</think>".startswith(tag_candidate):
                        break
                i += 1

        tag_buffer = buf[i:]
        return emit, in_think, tag_buffer

    @override
    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: object,
    ) -> LLMResponse:
        """Non-streaming completion. A ``stream_only`` backend is read through its event stream instead."""
        if self.stream_only:
            return await self.stream(
                messages, tools, temperature, max_tokens, on_chunk=None, on_tool_delta=None, on_thinking=None, **kwargs
            )
        url = f"{self._normalize_base_url()}/chat/completions"
        payload = self._build_payload(messages, tools, temperature, max_tokens, stream=False, **kwargs)

        client = await self._get_client()

        async def send() -> httpx.Response:
            response = await client.post(url, json=payload, headers=self._get_headers())
            await raise_for_status(response)
            return response

        response = await call_with_retry(send, provider="openai-compatible")

        data = json_object_from_response(response)

        if "error" in data:
            raise LLMError(f"API error: {data['error']}")

        choice = _first_json_object(data.get("choices"))
        msg = json_object_from(choice.get("message"))
        tool_calls: list[LLMToolCall] = []
        for tc_item in object_list_from_row(msg.get("tool_calls")):
            tc_obj = json_object_from(tc_item)
            fn = json_object_from(tc_obj.get("function"))
            args_raw: object = fn.get("arguments")
            if is_str_dict(args_raw):
                arguments = json.dumps(json_object_from(args_raw), ensure_ascii=False)
            elif isinstance(args_raw, str):
                arguments = args_raw
            else:
                arguments = json_as_str_or(args_raw)
            tool_calls.append(
                {
                    "id": json_as_str_or(tc_obj.get("id")),
                    "type": json_as_str_or(tc_obj.get("type"), "function"),
                    "function": {
                        "name": json_as_str_or(fn.get("name")),
                        "arguments": arguments,
                    },
                }
            )

        content_raw: object = msg.get("content")
        content = content_raw if isinstance(content_raw, str) else json_as_str_or(content_raw)

        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=json_as_str(choice.get("finish_reason")),
            usage=_usage_from_json(data.get("usage")),
            model=json_as_str(data.get("model")),
        )

    @override
    async def stream(
        self,
        messages: list[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_chunk: ChunkCallback | None = None,
        on_tool_delta: ToolCallback | None = None,
        on_thinking: ThinkingCallback | None = None,
        **kwargs: object,
    ) -> LLMResponse:
        """Streaming completion. A failed attempt is retried until the first callback fires."""
        url = f"{self._normalize_base_url()}/chat/completions"
        payload = self._build_payload(messages, tools, temperature, max_tokens, stream=True, **kwargs)
        delivery = StreamDelivery(on_chunk, on_tool_delta, on_thinking)
        return await call_with_retry(
            lambda: self._stream_once(url, payload, delivery.on_chunk, delivery.on_tool_delta, delivery.on_thinking),
            provider="openai-compatible",
            delivery=delivery,
        )

    async def _stream_once(
        self,
        url: str,
        payload: dict[str, object],
        on_chunk: ChunkCallback | None,
        on_tool_delta: ToolCallback | None,
        on_thinking: ThinkingCallback | None,
    ) -> LLMResponse:
        """One streaming attempt. Its accumulators are local, so a retry starts clean.

        The stream is finished by the answer choice's ``finish_reason`` (``answer_entry``; another index is another
        answer) or by the ``[DONE]`` marker, whichever arrives; a usage chunk after either is optional.
        """
        completed = False
        full_content = ""
        full_reasoning = ""
        tool_calls_data: list[LLMToolCall] = []
        last_finish_reason: str | None = None
        final_usage: dict[str, int] | None = None

        in_think = False
        tag_buffer = ""
        json_buffer = ""  # Buffer for non-standard APIs with split JSON (inspired by PR #120)

        client = await self._get_client()
        async with client.stream("POST", url, json=payload, headers=self._get_headers()) as resp:
            if resp.status_code >= 400:
                raise await stream_http_error(resp)

            async for line in deadline_lines(resp.aiter_lines(), request_timeout=self.timeout):
                chunk, in_think, tag_buffer, json_buffer = self._parse_stream_line(
                    line, in_think, tag_buffer, json_buffer
                )

                if chunk.is_finished:
                    completed = True
                    break

                # Inline <think> text is streamed reasoning that never reaches chunk.content.
                if chunk.content or chunk.reasoning_content or chunk.tool_call is not None or in_think:
                    mark_first_output()

                if chunk.content:
                    full_content += chunk.content
                    if on_chunk:
                        await on_chunk(chunk.content)

                if chunk.reasoning_content:
                    full_reasoning += chunk.reasoning_content
                    if on_thinking:
                        await on_thinking(chunk.reasoning_content)

                if chunk.tool_call is not None and chunk.tool_call:
                    idx = chunk.tool_call.get("index", 0)
                    while len(tool_calls_data) <= idx:
                        tool_calls_data.append({"id": "", "function": {"name": "", "arguments": ""}})
                    tc = tool_calls_data[idx]
                    delta_id = chunk.tool_call.get("id")
                    if delta_id not in (None, ""):
                        tc["id"] = delta_id
                    fn_delta = chunk.tool_call.get("function") or {}
                    function = tc.get("function") or {}
                    tool_name = function.get("name") or ""
                    current_arguments = function.get("arguments")
                    arguments = current_arguments if isinstance(current_arguments, str) else ""
                    name_delta = fn_delta.get("name")
                    if name_delta not in (None, ""):
                        tool_name += name_delta
                    arg_chunk = fn_delta.get("arguments")
                    if arg_chunk is not None:
                        if isinstance(arg_chunk, dict):
                            arguments = json.dumps(arg_chunk, ensure_ascii=False)
                        else:
                            arguments += str(arg_chunk)
                    tc["function"] = {"name": tool_name, "arguments": arguments}
                    if on_tool_delta and (tool_name or arguments):
                        callback_data: ToolCallbackData = {
                            "id": tc.get("id") or f"draft-{idx}",
                            "index": idx,
                            "name": tool_name,
                            "arguments": arguments,
                        }
                        await on_tool_delta(callback_data)

                if chunk.usage is not None and chunk.usage:
                    final_usage = chunk.usage

                if chunk.finish_reason not in (None, ""):
                    last_finish_reason = chunk.finish_reason
                    completed = True

        if not completed:
            raise StreamIncompleteError("openai-compatible", "a finish_reason or [DONE]")

        # Clean up any remaining think tags
        full_content = re.sub(r"<think>[\s\S]*?</think>\s*", "", full_content).strip()

        return LLMResponse(
            content=full_content,
            tool_calls=tool_calls_data,
            reasoning_content=full_reasoning or None,
            finish_reason=last_finish_reason,
            usage=final_usage,
            model=self.model,
        )

    @override
    async def close(self) -> None:
        """Detach this wrapper. Shared HTTP transports stay open."""
        self._client = None
