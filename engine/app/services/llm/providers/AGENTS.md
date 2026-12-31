# app/services/llm/providers

Provider-specific LLM clients live here. They translate external protocols into the shared `LLMClient`, `LLMResponse`, and `LLMStreamChunk` contracts from the parent package.

## Provider Files

| Provider/protocol | Location | Notes |
|---|---|---|
| Anthropic | `anthropic.py` | Native payloads, prompt cache-control, thinking/signature streaming |
| Gemini | `gemini.py` | Native Gemini API plus OpenAI-compatible fallback for `/openai` base URLs |
| OpenAI-compatible | `openai_compatible.py` | Shared parser for OpenAI-style chat/stream endpoints and vendor flags |
| OpenAI Responses | `openai_responses.py` | Responses API protocol client |

## Conventions

- Add new protocol client construction in `app/services/llm/factory.py`; callers should not branch on provider names directly.
- Normalize provider output into parent-package DTOs. Do not leak provider-native response shapes above this layer.
- Streaming must preserve `on_chunk`, `on_tool_delta`, and `on_thinking` callbacks where the provider exposes those signals.
- Normalize finish reasons consistently: tool calls become tool-call completion, while stop/length/content-filter cases map to shared finish fields.
- Preserve usage normalization, including provider-specific cache/read/write token fields when available.
- Respect registry feature flags such as `supports_tool_choice`; OpenAI-compatible does not mean every endpoint supports every OpenAI option.
- Retries: wrap each request attempt in `retry_policy.call_with_retry` (`complete` posts through `raise_for_status`; `stream` is a thin wrapper holding a `StreamDelivery` around `_stream_once`, whose accumulators are local so a retry starts clean, and which raises `stream_http_error` for an error status). OpenAI Responses `stream` delegates to `complete`, so it inherits the retries, except with `stream_only` (subscription backends), where `stream` parses SSE in `_stream_once` under `StreamDelivery` and `complete` delegates to it. Pass every callback the stream can fire to `StreamDelivery`.
- Total deadline: every streamed line loop reads `deadline_lines(resp.aiter_lines(), request_timeout=self.timeout)` (`../stream_deadline.py`), so keepalives cannot hold a stream open past one wall-clock bound. Its `StreamDeadlineError` is an `LLMError` outside `RETRYABLE_TRANSPORT_ERRORS`: do not catch it, retry it or widen the retryable set for it, and give a new provider's stream the same wrapper.
- Completion: `_stream_once` returns only after its wire's own final event and otherwise raises `StreamIncompleteError(provider, final_event)`; never return what arrived. Anthropic ends at `message_stop` (a closed content block or a `message_delta` stop reason is not the end; an `error` event raises). OpenAI-compatible ends at the answer choice's `finish_reason` or `[DONE]`; a usage chunk after either is optional. A truthy `error` of that choice or its `finish_reason` of `error` (no detail needed) raises `LLMError` like a top-level `error`, while `length` and `content_filter` stay answers and another index's failure is ignored. OpenAI Responses ends at `response.completed`; `response.failed` and `response.incomplete` always raise (`_extract_api_error`), and an item or its arguments being `done` is not the end. Gemini ends at the answer candidate's `finishReason` other than `FINISH_REASON_UNSPECIFIED` and sends no `[DONE]`; `promptFeedback.blockReason` raises a content-policy `LLMError`. Valid stop reasons (`length`, `content_filter`, `max_tokens`, a finish without text) are answers, not errors. A stream that interleaves several candidates or choices (the app never asks for more than one) is read through `../answer_entry.py`: only index 0 (an entry without an `index` is at its list position) supplies text, tool calls and the finish, so another index finishing never finishes it; `usage` and `error` beside the array are still read from every event, and non-streaming parsing keeps `[0]`.
- First output: every `_stream_once` calls `app/core/work_metrics.mark_first_output()` when the first text, reasoning or tool call arrives, with or without a callback (it records once per measured call). Do not measure by wrapping `StreamDelivery` callbacks: a callback that was missing must stay `None`, or the stream counts as delivered and is not retried.

## Provider-Specific Gotchas

- Anthropic prompt cache-control applies to selected system, last-user, and tool blocks. Keep cache annotations sparse and intentional.
- Qwen explicit caching (the direct provider, and `qwen/` models on OpenRouter when the request has tools) marks at most three places in `_messages_to_openai_payload`: the fixed part of the first system message with text, the end of the previous request (the last message with text before the last assistant message) and the newest message with text, tool results included. The provider honors the last four markers and looks back 20 content blocks from each, so keep the marker at the previous end: a round of parallel results can be longer. Work out the positions from the message list, never from state on the client (agents share it). Never mark `dynamic_content` or tool definitions, and never change a stored message: markers go on copies.
- `_usage_from_json` of the OpenAI-compatible client keeps whole numbers and lifts the nested `cached_tokens` and `cache_write_tokens` to top-level names, unless the provider already reports that counter there: `extract_token_usage` adds all the names up.
- Anthropic thinking streams can include signatures; do not discard them unless the parent contract changes.
- Gemini native tool/function calls and usage chunks need normalization before they reach `caller.py`.
- OpenAI-compatible streaming parsers must tolerate partial JSON deltas, empty chunks, and vendor-specific reasoning fields.

## Avoid

- Keep provider parsing and the decision to retry in the owning provider modules; the shared policy is `../retry_policy.py`. No sleeps or retry loops in `caller.py`, `failover.py` or `http_pool.py`.
- Do not bypass the parent `finish` tool protocol or tool-call sanitization from provider code.
- HTTP is acquired from `app.services.llm.http_pool`. Wrapper `close()` detaches only; do not `aclose()` the pooled transport.
- Do not log API keys, request headers, raw credentials, or full prompt payloads in any log record at any level, provider errors included. A debug line about a request holds the model, counts and sizes.
- Do not require live provider credentials in unit tests. Use fake HTTP/stream clients and deterministic response fragments.
