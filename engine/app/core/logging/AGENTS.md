# app/core/logging

Process-wide logging service. Application modules import `logger` from here, never from `loguru`.

## Public API

- `from app.core.logging import logger` for drop-in `debug` / `info` / `warning` / `error` / `exception` / `opt` / `bind`.
- `get_logger(__name__)` when the module name should be bound without a stack walk for the name.
- `configure_logging()` runs on package import and again in `app.runtime.lifecycle.Runtime.start()` (passes `Settings.LOG_*`). It also installs the stdlib intercept. Records queued before the call are written first, to the sink and in the format they were logged under.
- `get_trace_id` / `set_trace_id` / `new_trace_id` for request and background-task correlation.
- Log ids, counts, codes and error types, not message texts, names, addresses, tool values or provider replies. Two exceptions tell operators why a provider refused: the text of an LLM provider's error (`app/services/llm/AGENTS.md`) and a single sign-on provider's refusal in `auth_provider.py`. An HTTP client that refuses a header quotes its value, so both formatters cut a quoted header value from messages and tracebacks (`_without_header_values`); any other secret in an error's text is the caller's to leave out.
- Background jobs that are not inside an HTTP request should call `new_trace_id()` before emitting related logs.

## Performance

- Level is checked before message formatting and caller capture. This also holds for library records: the root logger takes the level of the service, and `InterceptHandler` checks it again before formatting.
- A bounded queue (`LOG_QUEUE_SIZE`, default 8192) plus a daemon writer thread keep stdout I/O off the event loop. Overflow is dropped and counted.
- Missing trace ids render as `-`. Do not allocate a UUID per line.
- Exception tracebacks are rendered on the writer thread.
- This package must not import `app.config` (circular: settings → sandbox config → logger).

## Environment

- `LOG_LEVEL` (default `DEBUG` when `DEBUG=true`, otherwise `INFO`)
- `LOG_FORMAT` = `text` | `json`
- `LOG_QUEUE_SIZE`
- `LOG_COLOR` (default: TTY detection)

## Compatibility

- `app.core.logging_config` re-exports this package for older imports.
- Bundled skill-creator payloads under `app/services/skill_creator_files/` may still import `loguru`; do not "fix" those.
- Do not add new `logging.getLogger(...)` call sites in app code.
