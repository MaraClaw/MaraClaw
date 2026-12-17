"""Which entry of a streamed ``candidates`` or ``choices`` array is the answer.

Gemini streams ``candidates`` and OpenAI-style chat streams ``choices``. Each entry names itself with an ``index``, and a
server that was asked for several answers interleaves them. The app asks every provider for one, so the answer is the
entry at ``ANSWER_INDEX``. Another index is another answer: its text, tool calls and finish never reach the caller, and
its finishing does not finish the answer. ``usage``, ``error`` and the other fields beside the array belong to no
entry, so a stream reader still takes them from every event.
"""

from typing import Final

from app.core.json_types import JsonObject, is_any_list, is_str_dict, json_as_int, json_object_from

ANSWER_INDEX: Final = 0


def answer_entry(entries: object) -> JsonObject | None:
    """The entry of ``entries`` at ``ANSWER_INDEX``, or ``None`` when this event carries none.

    An entry without an integer ``index`` is at its position in the array, so a lone entry that names no index is the
    answer, as it always was.
    """
    if not is_any_list(entries):
        return None
    for position, entry in enumerate(list[object](entries)):
        if is_str_dict(entry) and json_as_int(entry.get("index"), position) == ANSWER_INDEX:
            return json_object_from(entry)
    return None
