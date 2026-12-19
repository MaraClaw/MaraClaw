"""Fractional position keys: where a column or a ticket sits among its neighbours, without renumbering them.

A position is a short string that sorts bytewise (a PostgreSQL ``COLLATE "C"`` column) between the positions of the
two rows it goes between, so one insert or move writes one row however long the list is. Only this module makes keys:
the database stores and compares them, and a client sends neighbour ids, never a key.

This is the ``generateKeyBetween`` / ``generateNKeysBetween`` algorithm of the fractional-indexing package (the
Python 0.1.3 release of David Greenspan's design, https://observablehq.com/@dgreensp/implementing-fractional-indexing,
also published for JavaScript by Rocicorp). That work is dedicated to the public domain under CC0 1.0 Universal, so it
is vendored here instead of added as a dependency, with the same base 62 alphabet and the same keys for the same
neighbours: the midpoint digit rounds a half up, as JavaScript's Math.round does, and the recursive midpoint is a loop.
"""

from typing import Final

from app.core.domain.boards import POSITION_REBALANCE_LENGTH

_DIGITS: Final = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ZERO: Final = _DIGITS[0]
_LAST: Final = _DIGITS[-1]
# The smallest integer part has no predecessor, so it cannot be a key; keys below every other key extend it instead.
_SMALLEST_INTEGER: Final = "A" + _ZERO * 26


def needs_rebalance(key: str) -> bool:
    """Whether ``key`` is too long to keep: its writer renumbers the whole list with ``generate_n_keys_between``."""
    return len(key) > POSITION_REBALANCE_LENGTH


def _integer_length(head: str) -> int:
    """Characters in the integer part of a key that starts with ``head``: 2 to 27, longer toward ``z`` and ``A``."""
    if "a" <= head <= "z":
        return ord(head) - ord("a") + 2
    if "A" <= head <= "Z":
        return ord("Z") - ord(head) + 2
    raise ValueError(f"invalid order key head: {head!r}")


def _integer_part(key: str) -> str:
    length = _integer_length(key[:1])
    if length > len(key):
        raise ValueError(f"invalid order key: {key!r}")
    return key[:length]


def _validate_order_key(key: str) -> None:
    if key == _SMALLEST_INTEGER or any(char not in _DIGITS for char in key):
        raise ValueError(f"invalid order key: {key!r}")
    if key[len(_integer_part(key)) :].endswith(_ZERO):
        raise ValueError(f"invalid order key: {key!r}")


def _increment_integer(integer: str) -> str | None:
    """The next integer part, or None after the largest."""
    head, digits = integer[0], list(integer[1:])
    for index in reversed(range(len(digits))):
        value = _DIGITS.index(digits[index]) + 1
        if value < len(_DIGITS):
            digits[index] = _DIGITS[value]
            return head + "".join(digits)
        digits[index] = _ZERO
    if head == "Z":
        return "a" + _ZERO
    if head == "z":
        return None
    head = chr(ord(head) + 1)
    if head > "a":
        digits.append(_ZERO)
    else:
        digits.pop()
    return head + "".join(digits)


def _decrement_integer(integer: str) -> str | None:
    """The previous integer part, or None before the smallest."""
    head, digits = integer[0], list(integer[1:])
    for index in reversed(range(len(digits))):
        value = _DIGITS.index(digits[index]) - 1
        if value >= 0:
            digits[index] = _DIGITS[value]
            return head + "".join(digits)
        digits[index] = _LAST
    if head == "a":
        return "Z" + _LAST
    if head == "A":
        return None
    head = chr(ord(head) - 1)
    if head < "Z":
        digits.append(_LAST)
    else:
        digits.pop()
    return head + "".join(digits)


def _midpoint(lower: str, upper: str | None) -> str:
    """A fraction between ``lower`` (empty for none) and ``upper`` (None for no bound); neither ends in a zero."""
    prefix = ""
    while True:
        if upper is not None:
            # Strip the longest common prefix, padding ``lower`` with zeros: ``upper`` cannot end before it does.
            shared = 0
            while (lower[shared : shared + 1] or _ZERO) == upper[shared : shared + 1]:
                shared += 1
            prefix += upper[:shared]
            lower, upper = lower[shared:], upper[shared:]
        low = _DIGITS.index(lower[0]) if lower else 0
        high = _DIGITS.index(upper[0]) if upper is not None else len(_DIGITS)
        if high - low > 1:
            return prefix + _DIGITS[(low + high + 1) // 2]
        if upper is not None and len(upper) > 1:
            return prefix + upper[0]
        # The first digits are consecutive and ``upper`` has no more to offer: keep ``lower``'s digit, go on below it.
        prefix += _DIGITS[low]
        lower, upper = lower[1:], None


def generate_key_between(lower: str | None, upper: str | None) -> str:
    """A key that sorts strictly between ``lower`` and ``upper``; None stands for the start or the end of the list.

    Raises ValueError for a key this module could not have made, or when ``lower`` does not sort before ``upper``.
    """
    if lower is not None:
        _validate_order_key(lower)
    if upper is not None:
        _validate_order_key(upper)
    if lower is not None and upper is not None and lower >= upper:
        raise ValueError(f"{lower} >= {upper}")
    if lower is None:
        if upper is None:
            return "a" + _ZERO
        integer = _integer_part(upper)
        previous = _decrement_integer(integer)
        if previous is None:
            return integer + _midpoint("", upper[len(integer) :])
        return integer if integer < upper else previous
    lower_integer = _integer_part(lower)
    lower_fraction = lower[len(lower_integer) :]
    next_integer = _increment_integer(lower_integer)
    if upper is None:
        return lower_integer + _midpoint(lower_fraction, None) if next_integer is None else next_integer
    upper_integer = _integer_part(upper)
    if lower_integer == upper_integer:
        return lower_integer + _midpoint(lower_fraction, upper[len(upper_integer) :])
    if next_integer is not None and next_integer < upper:
        return next_integer
    return lower_integer + _midpoint(lower_fraction, None)


def generate_n_keys_between(lower: str | None, upper: str | None, count: int) -> list[str]:
    """``count`` (not negative) distinct ascending keys that sort strictly between ``lower`` and ``upper``.

    With no ``upper`` the keys count up from ``lower`` and with no ``lower`` they count down from ``upper``, so a list
    renumbered from scratch gets ``a0``, ``a1``, and so on; between two keys the gap is halved again and again, which
    keeps the keys short.
    """
    if count == 0:
        return []
    if count == 1:
        return [generate_key_between(lower, upper)]
    if upper is None:
        key = generate_key_between(lower, upper)
        keys = [key]
        for _ in range(count - 1):
            key = generate_key_between(key, upper)
            keys.append(key)
        return keys
    if lower is None:
        key = generate_key_between(lower, upper)
        keys = [key]
        for _ in range(count - 1):
            key = generate_key_between(lower, key)
            keys.append(key)
        keys.reverse()
        return keys
    middle = count // 2
    key = generate_key_between(lower, upper)
    return [*generate_n_keys_between(lower, key, middle), key, *generate_n_keys_between(key, upper, count - middle - 1)]
