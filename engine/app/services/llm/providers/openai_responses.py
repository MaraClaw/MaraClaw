"""OpenAI Responses API LLM provider client."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import ClassVar, Literal, TypedDict, override

import httpx

from app.core.json_types import (
    JsonObject,
    JsonValue,
    is_any_list,
    is_str_dict,
    json_as_str,
    json_as_str_or,
    json_loads_object,
    json_object_from,
    json_object_from_response,
    object_list_from_row,
)
from app.core.logging import logger
from app.core.work_metrics import mark_first_output
from app.services.llm.base import ChunkCallback, LLMClient, LLMError, ThinkingCallback, ToolCallback, ToolDefinition
from app.services.llm.retry_policy import (
    StreamDelivery,
    StreamIncompleteError,
    call_with_retry,
    raise_for_status,
    stream_http_error,
)
from app.services.llm.stream_deadline import deadline_lines
from app.services.llm.types import LLMContentPart, LLMMessage, LLMResponse, LLMRole, LLMToolCall, LLMUsage


class ResponsesMessageItem(TypedDict):
    role: LLMRole
    content: object


class ResponsesFunctionCallItem(TypedDict):
    type: Literal["function_call"]
    call_id: str
    name: str
    arguments: str


class ResponsesFunctionCallOutputItem(TypedDict):
    type: Literal["function_call_output"]
    call_id: str
    output: str | list[LLMContentPart]


# A replayed ``provider_items`` entry (encrypted reasoning) passes through as ``dict[str, object]``.
type ResponsesInputItem = (
    ResponsesMessageItem | ResponsesFunctionCallItem | ResponsesFunctionCallOutputItem | dict[str, object]
)


class ResponsesFunctionTool(TypedDict):
    """A function tool; its fields are forwarded unvalidated from the tool definition."""

    type: Literal["function"]
    name: object
    description: object
    parameters: object


def _mapping_str(mapping: Mapping[str, object], key: str, default: str = "") -> str:
    return json_as_str_or(mapping.get(key), default)


def _usage_from_json(value: object) -> LLMUsage | None:
    usage_obj = json_object_from(value)
    if not usage_obj:
        return None
    usage: LLMUsage = {}
    for key, raw in usage_obj.items():
        if isinstance(raw, int) and not isinstance(raw, bool):
            usage[key] = raw
    return usage or None


class OpenAIResponsesClient(LLMClient):
    """Client for OpenAI Responses API (`/v1/responses`)."""

    DEFAULT_BASE_URL: ClassVar[str] = "https://api.openai.com/v1"

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
        supports_tool_choice: bool = True,
        extra_headers: dict[str, str] | None = None,
        stateless: bool = False,
        stream_only: bool = False,
    ):
        super().__init__(api_key, base_url or self.DEFAULT_BASE_URL, model, timeout)
        self.supports_tool_choice: bool = supports_tool_choice
        self.extra_headers: dict[str, str] = extra_headers or {}
        self.stateless: bool = stateless
        self.stream_only: bool = stream_only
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
            **self.extra_headers,
        }

    def _normalize_base_url(self) -> str:
        """Normalize base URL by stripping trailing /responses endpoint."""
        url = (self.base_url or self.DEFAULT_BASE_URL).rstrip("/")
        return url.removesuffix("/responses")

    def _format_content_for_input(self, content: object) -> object:
        """Convert OpenAI chat-style content into Responses API input content."""
        if not is_any_list(content):
            return content

        formatted: list[JsonObject] = []
        for raw_part in content:
            if not is_str_dict(raw_part):
                continue
            part = json_object_from(raw_part)
            ptype = json_as_str(part.get("type"))
            if ptype == "text":
                formatted.append({"type": "input_text", "text": json_as_str_or(part.get("text"))})
            elif ptype == "image_url":
                img = json_object_from(part.get("image_url"))
                formatted.append({"type": "input_image", "image_url": json_as_str_or(img.get("url"))})
            else:
                formatted.append(part)
        return formatted or list(content)

    def _messages_to_input(self, messages: list[LLMMessage]) -> list[ResponsesInputItem]:
        """Convert canonical message format to Responses API input format."""
        input_items: list[ResponsesInputItem] = []

        for msg in messages:
            # Handle system messages with dynamic_content
            if msg.role == "system" and msg.content is not None:
                content = msg.content
                if msg.dynamic_content not in (None, ""):
                    content = f"{content}\n\n{msg.dynamic_content}"
                input_items.append(
                    {
                        "role": msg.role,
                        "content": self._format_content_for_input(content),
                    }
                )
            elif msg.role in {"user", "assistant"} and msg.content is not None:
                input_items.append(
                    {
                        "role": msg.role,
                        "content": self._format_content_for_input(msg.content),
                    }
                )

            if msg.role == "assistant" and msg.provider_items is not None and msg.provider_items:
                for raw_item in msg.provider_items:
                    item = dict(raw_item)
                    if json_as_str(item.get("type")) == "reasoning" and json_as_str(item.get("encrypted_content")) in (
                        None,
                        "",
                    ):
                        continue
                    input_items.append(item)
            if msg.role == "assistant" and msg.tool_calls is not None and msg.tool_calls:
                for tc in msg.tool_calls:
                    fn = tc.get("function", {})
                    args = fn.get("arguments", "{}")
                    if isinstance(args, dict):
                        args = json.dumps(args, ensure_ascii=False)
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": tc.get("id", ""),
                            "name": fn.get("name", ""),
                            "arguments": str(args or "{}"),
                        }
                    )

            if msg.role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": msg.tool_call_id or "",
                        "output": msg.content or "",
                    }
                )

        # Sanitize: ensure every function_call_output has a matching function_call.
        # This prevents "No tool call found for function call output" API errors
        # caused by context window truncation breaking assistant+tool pairs.
        return self._sanitize_input_items(input_items)

    @staticmethod
    def _sanitize_input_items(items: list[ResponsesInputItem]) -> list[ResponsesInputItem]:
        """Remove orphaned function_call_output items that have no matching function_call.

        Also removes function_call items whose function_call_output is missing,
        since the Responses API requires complete pairs.
        """
        # Collect all call_ids from function_call items
        call_ids_with_fc: set[str] = set()
        for item in items:
            call_id = _mapping_str(item, "call_id")
            if _mapping_str(item, "type") == "function_call" and call_id:
                call_ids_with_fc.add(call_id)

        # Collect all call_ids from function_call_output items
        call_ids_with_fco: set[str] = set()
        for item in items:
            call_id = _mapping_str(item, "call_id")
            if _mapping_str(item, "type") == "function_call_output" and call_id:
                call_ids_with_fco.add(call_id)

        # Determine which call_ids are orphaned (output without call, or call without output)
        orphaned_fco = call_ids_with_fco - call_ids_with_fc
        orphaned_fc = call_ids_with_fc - call_ids_with_fco

        if not orphaned_fco and not orphaned_fc:
            return items

        if orphaned_fco:
            logger.warning(
                "[OpenAIResponses] Removing %d orphaned function_call_output item(s) "
                "with no matching function_call: %s",
                len(orphaned_fco),
                orphaned_fco,
            )
        if orphaned_fc:
            logger.warning(
                "[OpenAIResponses] Removing %d orphaned function_call item(s) "
                "with no matching function_call_output: %s",
                len(orphaned_fc),
                orphaned_fc,
            )

        # Filter out orphaned items
        return [
            item
            for item in items
            if not (
                (_mapping_str(item, "type") == "function_call_output" and _mapping_str(item, "call_id") in orphaned_fco)
                or (_mapping_str(item, "type") == "function_call" and _mapping_str(item, "call_id") in orphaned_fc)
            )
        ]

    def _convert_tools(self, tools: Sequence[Mapping[str, object]] | None) -> list[ResponsesFunctionTool] | None:
        """Convert OpenAI tool schema to Responses API function tool schema."""
        if tools is None or not tools:
            return None

        converted: list[ResponsesFunctionTool] = []
        for tool in tools:
            if tool.get("type") != "function":
                continue
            function = tool.get("function")
            if not is_str_dict(function):
                continue
            converted.append(
                {
                    "type": "function",
                    "name": function.get("name", ""),
                    "description": function.get("description", ""),
                    "parameters": function.get("parameters", {"type": "object"}),
                }
            )
        return converted or None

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
        payload: dict[str, object] = {
            "model": self.model,
            "input": self._messages_to_input(messages),
            "stream": stream,
        }
        if temperature is not None and not self.stateless:
            payload["temperature"] = temperature
        if self.stateless:
            payload["store"] = False
            payload["include"] = ["reasoning.encrypted_content"]

        if max_tokens not in (None, 0) and not self.stateless:
            payload["max_output_tokens"] = max_tokens

        converted_tools = self._convert_tools(tools)
        if converted_tools is not None and converted_tools:
            payload["tools"] = converted_tools
            if self.supports_tool_choice:
                payload["tool_choice"] = "auto"

        from app.services.llm.reasoning import apply_reasoning_effort

        provider = str(kwargs.pop("llm_provider", "") or "openai-response")
        if self.stateless:
            provider = "openai-response"
        apply_reasoning_effort(
            payload,
            provider=provider,
            effort=kwargs.pop("reasoning_effort", None),
        )
        payload.update(kwargs)
        return payload

    def _parse_response_data(self, data: JsonObject) -> LLMResponse:
        """Convert Responses API payload into canonical LLMResponse."""
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[LLMToolCall] = []
        provider_items: list[dict[str, object]] = []

        for item_raw in object_list_from_row(data.get("output")):
            item = json_object_from(item_raw)
            item_type = json_as_str(item.get("type"))
            if item_type == "reasoning":
                encrypted = json_as_str(item.get("encrypted_content")) or ""
                if encrypted:
                    replay: dict[str, object] = {"type": "reasoning", "encrypted_content": encrypted}
                    rid = json_as_str(item.get("id"))
                    if rid not in (None, ""):
                        replay["id"] = rid
                    provider_items.append(replay)
                summary = item.get("summary")
                if isinstance(summary, list):
                    for part_raw in summary:
                        part = json_object_from(part_raw)
                        reasoning_parts.append(json_as_str_or(part.get("text")))
                else:
                    reasoning_parts.append(json_as_str_or(summary))
            elif item_type == "message":
                for content_raw in object_list_from_row(item.get("content")):
                    content_item = json_object_from(content_raw)
                    c_type = json_as_str(content_item.get("type"))
                    if c_type in {"output_text", "text"}:
                        content_parts.append(json_as_str_or(content_item.get("text")))
                    elif c_type == "reasoning":
                        reasoning_parts.append(
                            json_as_str_or(content_item.get("summary")) or json_as_str_or(content_item.get("text"))
                        )
            elif item_type == "function_call":
                args_raw: object = item.get("arguments", "{}")
                if is_str_dict(args_raw):
                    args = json.dumps(json_object_from(args_raw), ensure_ascii=False)
                else:
                    args = json_as_str_or(args_raw, "{}")
                tool_calls.append(
                    {
                        "id": json_as_str(item.get("call_id")) or json_as_str_or(item.get("id")),
                        "type": "function",
                        "function": {
                            "name": json_as_str_or(item.get("name")),
                            "arguments": args or "{}",
                        },
                    }
                )

        # Some Responses payloads include a pre-aggregated output_text field.
        # Use it as a fallback when output blocks are empty.
        output_text = json_as_str(data.get("output_text"))
        if not content_parts and output_text not in (None, ""):
            content_parts.append(output_text)

        finish_reason = "tool_calls" if tool_calls else "stop"

        return LLMResponse(
            content="".join(content_parts),
            tool_calls=tool_calls,
            reasoning_content="".join(reasoning_parts) or None,
            provider_items=provider_items or None,
            finish_reason=finish_reason,
            usage=_usage_from_json(data.get("usage")),
            model=json_as_str(data.get("model")),
        )

    def _extract_api_error(self, data: JsonObject) -> str | None:
        """Extract meaningful error message from Responses API payload."""
        # OpenAI Responses often returns `"error": null` on success,
        # so we must only treat it as error when it's truthy.
        err_raw: object = data.get("error")
        if err_raw is not None and err_raw:
            if is_str_dict(err_raw):
                err = json_object_from(err_raw)
                msg = json_as_str(err.get("message")) or str(err_raw)
                err_type = json_as_str(err.get("type"))
                err_code = json_as_str(err.get("code"))
                extra: list[str] = []
                if err_type not in (None, ""):
                    extra.append(f"type={err_type}")
                if err_code not in (None, ""):
                    extra.append(f"code={err_code}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                return f"{msg}{suffix}"
            return str(err_raw)

        status = str(data.get("status") or "").lower()
        if status in {"failed", "incomplete", "cancelled"}:
            last_error = data.get("last_error")
            incomplete = data.get("incomplete_details")
            rid = data.get("id")
            details: list[str] = [f"status={status}"]
            if rid is not None and rid:
                details.append(f"id={rid}")
            if last_error is not None and last_error:
                details.append(f"last_error={last_error}")
            if incomplete is not None and incomplete:
                details.append(f"incomplete_details={incomplete}")
            return "Responses API returned non-success status: " + "; ".join(details)

        return None

    def _build_error_log_context(self, data: JsonObject) -> JsonObject:
        """Build compact context for error logs."""
        return {
            "provider": "openai-response",
            "model": self.model,
            "response_id": data.get("id"),
            "status": data.get("status"),
            "incomplete_details": data.get("incomplete_details"),
            "last_error": data.get("last_error"),
            "has_output": bool(data.get("output")),
        }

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
        url = f"{self._normalize_base_url()}/responses"
        payload = self._build_payload(messages, tools, temperature, max_tokens, stream=False, **kwargs)

        client = await self._get_client()

        async def send() -> httpx.Response:
            response = await client.post(url, json=payload, headers=self._get_headers())
            await raise_for_status(response)
            return response

        response = await call_with_retry(send, provider="openai-responses")

        data = json_object_from_response(response)
        api_error = self._extract_api_error(data)
        if api_error not in (None, ""):
            ctx = self._build_error_log_context(data)
            logger.error(
                "OpenAIResponses API error: %s | context=%s",
                api_error,
                ctx,
            )
            raise LLMError(api_error)

        return self._parse_response_data(data)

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
        """Streaming completion.

        A ``stream_only`` backend streams server-sent events and retries only until its first callback fires.
        Otherwise this falls back to non-streaming and forwards the final text: ``complete`` owns the retries,
        and no callback has fired until it returns, so a failed attempt is always safe to retry.
        """
        if self.stream_only:
            url = f"{self._normalize_base_url()}/responses"
            payload = self._build_payload(messages, tools, temperature, max_tokens, stream=True, **kwargs)
            delivery = StreamDelivery(on_chunk, on_tool_delta, on_thinking)
            return await call_with_retry(
                lambda: self._stream_once(url, payload, delivery.on_chunk, delivery.on_thinking),
                provider="openai-responses",
                delivery=delivery,
            )
        response = await self.complete(
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            **kwargs,
        )
        if on_chunk and response.content:
            await on_chunk(response.content)
        if on_thinking and response.reasoning_content not in (None, ""):
            await on_thinking(response.reasoning_content)
        return response

    async def _stream_once(
        self,
        url: str,
        payload: dict[str, object],
        on_chunk: ChunkCallback | None,
        on_thinking: ThinkingCallback | None,
    ) -> LLMResponse:
        """One streaming attempt. Its accumulators are local, so a retry starts clean.

        The terminal ``response.completed`` event may carry an empty ``output`` when nothing is stored, so the
        finished items are collected from ``response.output_item.done`` and the final event only supplies metadata.
        An item or its arguments completing is not the end: a stream without a terminal event was cut, and
        ``response.failed`` and ``response.incomplete`` are errors whatever their body says.
        """
        items: list[JsonValue] = []
        text_parts: list[str] = []
        final: JsonObject = {}
        terminal = ""
        client = await self._get_client()
        async with client.stream("POST", url, json=payload, headers=self._get_headers()) as resp:
            if resp.status_code >= 400:
                raise await stream_http_error(resp)
            async for line in deadline_lines(resp.aiter_lines(), request_timeout=self.timeout):
                if not line.startswith("data:"):
                    continue
                raw = line.removeprefix("data:").strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    event = json_loads_object(raw)
                except ValueError:
                    continue
                event_type = json_as_str(event.get("type")) or ""
                if event_type.endswith(".delta") or event_type == "response.output_item.done":
                    mark_first_output()
                if event_type == "response.output_text.delta":
                    delta = json_as_str_or(event.get("delta"))
                    if delta:
                        text_parts.append(delta)
                        if on_chunk:
                            await on_chunk(delta)
                elif event_type == "response.reasoning_summary_text.delta":
                    delta = json_as_str_or(event.get("delta"))
                    if delta and on_thinking:
                        await on_thinking(delta)
                elif event_type == "response.output_item.done":
                    item = event.get("item")
                    if item is not None:
                        items.append(item)
                elif event_type in {"response.completed", "response.incomplete", "response.failed"}:
                    terminal = event_type
                    final = json_object_from(event.get("response"))
                    break
                elif event_type == "error":
                    raise LLMError(self._extract_api_error({"error": event}) or "Responses stream error")
        if not terminal:
            raise StreamIncompleteError("openai-responses", "response.completed")
        api_error = self._extract_api_error(final)
        if api_error in (None, "") and terminal != "response.completed":
            api_error = self._extract_api_error({**final, "status": terminal.removeprefix("response.")})
        if api_error not in (None, ""):
            logger.error("OpenAIResponses API error: %s | context=%s", api_error, self._build_error_log_context(final))
            raise LLMError(api_error)
        data: JsonObject = {**final, "output": items or final.get("output")}
        if text_parts:
            data["output_text"] = "".join(text_parts)
        return self._parse_response_data(data)

    @override
    async def close(self) -> None:
        """Detach this wrapper. Shared HTTP transports stay open."""
        self._client = None
