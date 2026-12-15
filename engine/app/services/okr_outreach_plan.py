"""The key results an employee's reply promises, read once into a short list that its target then owes.

Only what the reply labels counts, in a reply of at most 2,000 characters read clause by clause (a clause ends at ``;``
or a line break). ``KR: <title>`` (also ``KR1:``, ``KR 2:``, ``Key result:``) is one key result: the title runs to
the end of its clause or the next label and is never split. ``KRs: a, b and c`` (``Key results:``) is a list, split at
``, ``, `` and `` and `` & ``; when nothing follows the label, the bulleted or numbered clauses under it are the list.
The objective and any other text are ignored. A reply that labels no key result promises none, and its target then needs
one recorded key result and a finished run.
"""

import re
from collections.abc import Iterator
from typing import Final

from app.records.okr_outreach import title_key

MAX_KEY_RESULTS: Final = 8
TITLE_CHARS: Final = 100
REPLY_FORMAT: Final = (
    f"Objective: <title>; KR: <key result>; KR: <key result> (one KR clause per key result, at most {MAX_KEY_RESULTS})"
)

_LABEL: Final = re.compile(r"\b(?P<label>krs?|key[ -]results?)[\s\d*_`]*:", re.IGNORECASE)
_BULLET: Final = re.compile(r"\s*(?:[-*\u2022]|\d+[.)])\s+")
_LIST_SEPARATOR: Final = re.compile(r",\s+(?:and\s+)?|\s+and\s+|\s+&\s+", re.IGNORECASE)
_TRIMMED: Final = " \t\"'`*.,:;"


def _titles(reply: str) -> Iterator[str]:
    listing = False
    for clause in reply.replace("\n", ";").split(";"):
        if listing and (bullet := _BULLET.match(clause)):
            yield clause[bullet.end() :]
            continue
        listing = False
        labels = list(_LABEL.finditer(clause))
        for index, label in enumerate(labels):
            end = labels[index + 1].start() if index + 1 < len(labels) else len(clause)
            content = clause[label.end() : end]
            if label["label"].lower().endswith("s"):
                yield from _LIST_SEPARATOR.sub(";", content).split(";")
                listing = not content.strip()
            else:
                yield content


def expected_key_results(reply: str) -> tuple[str, ...]:
    """The key results a reply promises, in order and without repeats: at most MAX_KEY_RESULTS titles, each cut to
    TITLE_CHARS."""
    promised: dict[str, str] = {}
    for raw in _titles(reply):
        if title := " ".join(raw.split()).strip(_TRIMMED)[:TITLE_CHARS].rstrip():
            _ = promised.setdefault(title_key(title), title)
    return tuple(promised.values())[:MAX_KEY_RESULTS]
