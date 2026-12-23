"""Board keys: the short name the tickets of a board are numbered under, the ROAD of ROAD-12.

A key is made from the board's name when the board is created and never changes after, so a ticket keeps the name people
know it by when its board is renamed. The upgrade of an older database makes the same keys in SQL
(``scripts/schema_baseline.sql``): a change here needs the same change there.
"""

import re
import unicodedata
from collections.abc import Collection
from itertools import count
from typing import Final

_PREFIX_LENGTH: Final = 4
_NAMELESS_PREFIX: Final = "BOARD"
"""The prefix of a name with no Latin letter in it; longer than any made from a name, so it never meets one."""
_STROKED_D: Final = str.maketrans("\u0111\u0110", "dd")
"""The Vietnamese d with a stroke, which Unicode does not decompose as it does a letter with an accent."""


def board_key(name: str, taken: Collection[str]) -> str:
    """The key for a board called ``name`` in a company that already uses ``taken``.

    It is the name's first Latin letters, without accents and in capitals. When that is taken it gets the smallest free
    number from 2; a digit of the name itself is never kept, so a numbered key is never what another name starts with.
    """
    plain = unicodedata.normalize("NFKD", name).translate(_STROKED_D)
    prefix = re.sub(r"[^A-Za-z]", "", plain)[:_PREFIX_LENGTH].upper() or _NAMELESS_PREFIX
    if prefix not in taken:
        return prefix
    return next(key for number in count(2) if (key := f"{prefix}{number}") not in taken)
