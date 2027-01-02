"""Text and JSON formatters for the process logger."""

from __future__ import annotations

import json
import re
import time
import traceback
from typing import ClassVar, Final, Protocol, cast

from app.core.json_types import object_attr
from app.core.logging.levels import CRITICAL, DEBUG, ERROR, INFO, SUCCESS, TRACE, WARNING
from app.core.logging.record import LogRecord

_RESET = "\033[0m"
_GREEN = "\033[32m"
_CYAN = "\033[36m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_BOLD = "\033[1m"
_MAGENTA = "\033[35m"

_LEVEL_COLOR = {
    TRACE: _MAGENTA,
    DEBUG: _CYAN,
    INFO: _BOLD,
    SUCCESS: _GREEN,
    WARNING: _YELLOW,
    ERROR: _RED,
    CRITICAL: _RED,
}


class Formatter(Protocol):
    def format(self, record: LogRecord) -> str: ...


# An HTTP client refuses a header value that is not legal, say a key pasted with a space after it, by quoting it. The
# quote is escaped where the error is logged by its representation.
_QUOTED_HEADER_VALUE: Final = re.compile(r"(header value:? )b?\\*['\"].*")


def _without_header_values(text: str) -> str:
    return _QUOTED_HEADER_VALUE.sub(r"\1(withheld)", text) if "header value" in text else text


# A traceback of an exception group indents every line of the errors in it.
_LINE_BREAK: Final = r"(?:\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029])[ |]*"


def _without_refused_rows(text: str, exc: BaseException) -> str:
    """``text`` without the detail and the context of a PostgreSQL error, which quote the row or JSON it refused."""
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        pending += [error.__cause__, error.__context__]
        diag = object_attr(error, "diag")
        for quoted in (object_attr(diag, "message_detail"), object_attr(diag, "context")):
            if isinstance(quoted, str) and (lines := quoted.strip().splitlines()):
                text = re.sub(_LINE_BREAK.join(map(re.escape, lines)), "(withheld)", text)
        if isinstance(error, BaseExceptionGroup):
            pending += cast("BaseExceptionGroup[BaseException]", error).exceptions
    return text


def _exception_text(exc: BaseException) -> str:
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return _without_header_values(_without_refused_rows(text, exc))


class TextFormatter:
    """Human-readable line matching the previous loguru layout."""

    __slots__: ClassVar[tuple[str, ...]] = ("_color",)

    def __init__(self, *, color: bool) -> None:
        self._color: bool = color

    def format(self, record: LogRecord) -> str:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        trace = f"{record.trace_id:-<12}"
        location = f"{record.name}:{record.lineno}"
        message = _without_header_values(record.message)
        if self._color:
            color = _LEVEL_COLOR.get(record.levelno, "")
            line = (
                f"{_GREEN}{stamp}{_RESET} | {color}{record.levelname}{_RESET} | "
                f"{_CYAN}{trace}{_RESET} | {_CYAN}{location}{_RESET} - "
                f"{color}{message}{_RESET}"
            )
        else:
            line = f"{stamp} | {record.levelname} | {trace} | {location} - {message}"
        if record.exc is not None:
            line = f"{line}\n{_exception_text(record.exc).rstrip()}"
        return line + "\n"


class JsonFormatter:
    """One JSON object per line for log aggregators."""

    __slots__: ClassVar[tuple[str, ...]] = ()

    def format(self, record: LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "trace_id": record.trace_id,
            "logger": record.name,
            "line": record.lineno,
            "msg": _without_header_values(record.message),
        }
        if record.extra is not None and record.extra:
            payload["extra"] = dict(record.extra)
        if record.exc is not None:
            payload["exception"] = _exception_text(record.exc)
        return json.dumps(payload, default=str, ensure_ascii=False) + "\n"
