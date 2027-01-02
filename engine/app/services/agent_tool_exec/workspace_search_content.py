"""Incremental UTF-8 windows and Python splitlines-compatible logical lines."""

import codecs
import re
from dataclasses import dataclass

from .workspace_search_cursor import FilePosition
from .workspace_search_spill import append_fragment, read_fragments

_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


@dataclass(frozen=True, slots=True)
class SearchLine:
    text: str
    number: int
    last: bool  # the file has nothing left after this line


@dataclass(slots=True)
class OpenWindow:
    """A loaded window read line by line: ``start`` moves through the text, and only ``captured`` copies its rest."""

    position: FilePosition
    start: int = 0
    lines: int = 0

    def captured(self) -> FilePosition:
        if self.start == 0:
            return self.position
        rest = {"text": self.position.text[self.start :], "line": self.position.line + self.lines, "fragments": ""}
        return self.position.model_copy(update=rest)


async def take_line(window: OpenWindow, started: int) -> SearchLine | FilePosition | None:
    position, start = window.position, window.start
    size = len(position.text)
    boundary = _BREAK.search(position.text, start)
    if boundary is None or (boundary.group() == "\r" and boundary.end() == size and not position.eof):
        return await _finish_window(window.captured(), started)
    text = position.text[start : boundary.start()]
    if start == 0 and position.fragments:
        text = await read_fragments(position.fragments) + text
    number = position.line + window.lines
    window.start = boundary.end()
    window.lines += 1
    return SearchLine(text, number, last=position.eof and window.start == size)


async def _finish_window(position: FilePosition, started: int) -> SearchLine | FilePosition | None:
    """Take the final line of the file, or store the unfinished one and ask for more bytes."""
    if position.eof:
        if not position.text and not position.fragments:
            return None
        text = position.text
        if position.fragments:
            text = await read_fragments(position.fragments) + text
        return SearchLine(text, position.line, last=True)
    held = "\r" if position.text.endswith("\r") else ""
    fragment = position.text[: -len(held)] if held else position.text
    tail = await append_fragment(position.fragments, fragment, started) if fragment else position.fragments
    return position.model_copy(update={"text": held, "fragments": tail})


def feed_window(pending: FilePosition, data: bytes, requested: int) -> FilePosition:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="ignore")
    decoder.setstate((bytes.fromhex(pending.utf8), 0))
    eof = len(data) < requested
    text = decoder.decode(data, final=eof)
    buffered, _flag = decoder.getstate()
    return pending.model_copy(
        update={"text": pending.text + text, "offset": pending.offset + len(data), "utf8": buffered.hex(), "eof": eof}
    )
