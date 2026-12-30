"""The limit on the text of one tool result in the model's history, for every tool loop of the engine."""

from typing import Final

TOOL_RESULT_MAX_CHARS: Final = 60_000
_TAIL_CHARS: Final = 10_000
_NOTE_ROOM: Final = 200
# Tools whose last line is the position of the next page.
_LAST_LINE_KEPT: Final = frozenset({"search_files"})


def clip_tool_result(tool_name: str, result: str) -> str:
    """The text of one tool result that enters the model's history."""
    if len(result) > TOOL_RESULT_MAX_CHARS and tool_name in _LAST_LINE_KEPT:
        body, separator, last_line = result.rpartition("\n")
        return _clip(body) + separator + last_line
    return _clip(result)


def _clip(text: str) -> str:
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    head = TOOL_RESULT_MAX_CHARS - _TAIL_CHARS - _NOTE_ROOM
    omitted = len(text) - head - _TAIL_CHARS
    note = f"\n\n[... {omitted} characters left out here; ask for a smaller part to see them ...]\n\n"
    return text[:head] + note + text[-_TAIL_CHARS:]
