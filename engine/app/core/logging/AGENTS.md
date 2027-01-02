# app/core/logging

Process-wide logging service. Application modules import `logger` from here, never from `loguru`.

## Public API

- `from app.core.logging import logger` for drop-in `debug` / `info` / `warning` / `error` / `exception` / `opt` / `bind`.
- `get_logger(__name__)` when the module name should be bound without a stack walk for the name.
- `configure_logging()` runs on package import and again in `app.runtime.lifecycle.Runtime.start()` (passes `Settings.LOG_*`). It also installs the stdlib intercept. Records queued before the call are written first, to the sink and in the format they were logged under.
- `get_trace_id` / `set_trace_id` / `new_trace_id` for request and background-task correlation.
- Log ids, counts, codes and error types, not message texts, names, addresses, paths, tool values or provider replies. Instead of a name, give the id of the same thing. Two exceptions tell operators why a provider refused: the text of an LLM provider's error (`app/services/llm/AGENTS.md`) and the code and message of a single sign-on provider's refusal in `auth_provider.py`, never its whole reply. The third is a path: log it only where an operator has to find that file, and never for ordinary work or for a file that needs no repair. An HTTP client that refuses a header quotes its value, so both formatters cut a quoted header value from messages and tracebacks (`_without_header_values`). PostgreSQL quotes the row or the JSON it refused in the detail and the context of its error, so a traceback goes out without both (`_without_refused_rows`), and `map_psycopg_error` keeps only the first line for its own text; any other secret in an error's text is the caller's to leave out.
- Log a traceback with `logger.exception` or `logger.opt(exception=...)`. `traceback.print_exc()` goes past the level, the format, the trace id and the cuts above.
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
