"""Take every copy of a secret out of texts that a guest may have written, in a process of their own.

Somebody can make a text in which the search takes a second for each megabyte, and Python lets nothing else of the
engine run meanwhile, not even its event loop.
"""

from collections.abc import Mapping, Sequence
from typing import Final

from app.services.guest_secret_spellings import SpelledSecrets
from app.services.isolated_calls import IsolatedCalls, LostCallError

_SECONDS: Final = 60.0  # for one call, beside what its texts take
_LETTERS_PER_SECOND: Final = 100_000  # in the worst text on a slow host; in most a thousand times as many


def _masked(texts: Sequence[str], secrets: SpelledSecrets) -> list[str | None]:
    """Each of ``texts`` without the copies in it, or None for one that has none."""
    clean: list[str | None] = []
    for text in texts:
        data = text.encode()
        masked = secrets.masked(data)
        clean.append(None if masked is data else masked.decode())
    return clean


def clean_texts(
    texts: Mapping[str, str], secrets: SpelledSecrets, calls: IsolatedCalls
) -> tuple[dict[str, str], list[str]]:
    """Those of ``texts`` that had a copy in them, without it, and the names of those that may have one left.

    That is one which cost two processes, the second of which had nothing else to do. It blocks.
    """
    changed: dict[str, str] = {}
    left: list[str] = []
    waiting = [([*texts], False)] if texts else []
    while waiting:
        names, is_alone = waiting.pop()
        some = [texts[name] for name in names]
        try:
            clean = calls.call(_SECONDS + sum(map(len, some)) / _LETTERS_PER_SECOND, _masked, some, secrets)
        except LostCallError, MemoryError:
            if is_alone:
                left += names
            else:
                waiting += [([name], True) for name in names]
        else:
            changed.update((name, text) for name, text in zip(names, clean, strict=True) if text is not None)
    return changed, left
