"""Copies of a secret that a search for the secret as it is does not find: encoded, or in pieces.

A text is reduced to its letters and digits, and so is a secret: as it is, in base64, in hex, and as the numbers of its
bytes. That undoes at once what JSON, a program or the end of a line put between them. Eight letters in a row that a
secret has as well lead to a copy. It goes on where the next letters of the secret are not far away, as in a dump with
16 bytes in a line.

The letters of a copy are replaced by as many others. So JSON stays JSON, base64 can still be decoded, and a length or
an offset that is kept somewhere else stays right.

Much of what is looked for was named as a secret by a guest, and can be any word. So only what looks like a key counts.
"""

import re
import sys
from array import array
from base64 import b64encode
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property, partial
from itertools import chain, compress, count, pairwise
from string import ascii_letters, digits
from typing import Final, final, override

SHORTEST_PIECE: Final = 16  # characters of a key that are a copy of it
_LONG_KEY: Final = 128  # with more of its own than that, it takes twice as many
_SHORTEST_KEY: Final = 8
_LONGEST_WORD: Final = 512
_LONGEST_ENCODED: Final = 4_096
_MOST_LETTERS: Final = 250_000  # of the keys in all their forms, each of which takes 200 bytes
_MOST_FORMS: Final = 8  # that are tried for the same letters
_RUN: Final = 8  # letters in a row, which are looked at as one number
_STEP: Final = 4  # from run to run in a text; so 11 letters of a key in a row have one of its runs in them
_NEXT: Final = 4  # letters by which the next piece of a copy is known, and by which a word is
_BETWEEN: Final = 64  # letters of something else that there can be between two pieces
_AT_ONCE: Final = 1024 * 1024
_READ_AGAIN: Final = 32 * 1024
_LONGEST_COPY: Final = 256 * 1024  # with all that stands between its letters

_LETTERS: Final = (ascii_letters + digits).encode()
_NO_LETTERS: Final = bytes(set(range(256)).difference(_LETTERS))
_IS_LETTER: Final = bytes(byte in _LETTERS for byte in range(256))
_STAY_IN_AN_ADDRESS: Final = _LETTERS + b"-_.~"
# The letters of an escape are none of the text: the end of a line in JSON, and what C writes before a byte in hex.
_ESCAPES: Final = (
    (b"\\", re.compile(rb"\\u[0-9A-Fa-f]{4}"), b" " * 6),
    (b"\\", re.compile(rb"\\[0-9A-Za-z]"), b" " * 2),
    (b"0x", re.compile(rb"0x(?<![0-9A-Za-z_]0x)(?=[0-9A-Fa-f]{2}\b)"), b" " * 2),
)
# A guest can name any text as a secret, so none of these tries more than one way to split it.
_PARTS: Final = re.compile(rb"[0-9A-Za-z]+")
_WORDS: Final = re.compile(rb"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+").finditer
_IS_OF_WORDS: Final = re.compile(rb"(?:[A-Z]?[a-z]{2,}+|[A-Z]{2,}+)*+[0-9]{0,4}+|[0-9]++").fullmatch
# How the keys of Stripe for a server start. The next characters say whose account it is, as in the key for a browser.
_STARTS_OF_STRIPE: Final = (b"sk_live_51", b"sk_test_51", b"rk_live_51", b"rk_test_51")
_ACCOUNT_OF_STRIPE: Final = 25  # characters with that start
_LONGEST_START: Final = 192


def _without_escapes(text: bytes) -> bytes:
    for sign, escape, blanks in _ESCAPES:
        if sign in text:
            text = escape.sub(blanks, text)
    return text


def _hidden(text: bytes) -> bytes:
    """``text`` with other letters. A part of it that is a number stays one, since JSON may have no quotes around it."""
    return _PARTS.sub(lambda part: (b"1" if part[0].isdigit() else b"x") * len(part[0]), text)


def _own_letters(text: bytes) -> tuple[bytes | None, int]:
    """What `_own_characters` says of ``text``, and how many letters and digits those are."""
    own = _own_characters(text)
    return own, sum(map(int.__and__, own, text.translate(_IS_LETTER), strict=True)) if own is not None else 0


def _own_characters(text: bytes) -> bytes | None:
    """A 1 for each character of ``text`` that is not the same in others, or None when it can be made of words.

    A key changes between words, capitals and numbers more often than a name does. The words and the numbers at its
    start and its end say what it is for.
    """
    letters = text.translate(None, _NO_LETTERS)
    starts = [word.start() for word in _WORDS(letters)]
    changes = 4 if len(letters) >= SHORTEST_PIECE else 3
    near = (last - first < SHORTEST_PIECE for first, last in zip(starts, starts[changes:], strict=False))
    if len(letters) < _SHORTEST_KEY or not any(near):
        return None
    parts = [part.span() for part in _PARTS.finditer(text) if not _IS_OF_WORDS(part[0])]
    first, last = (parts[0][0], parts[-1][1]) if parts else (0, len(text))
    if text.startswith(b"eyJ"):  # a signed token, which starts with what it says of its user
        first = max(first, text.rfind(b".") + 1)
    elif len(text) > _LONGEST_WORD:
        first = max(first, _LONGEST_START)
    elif text.startswith(_STARTS_OF_STRIPE):
        first = max(first, _ACCOUNT_OF_STRIPE)
    return bytes(first <= at < last for at in range(len(text)))


@dataclass(frozen=True, slots=True, repr=False)
class _Key:
    """A secret of which a piece is a copy as well."""

    text: bytes
    own: bytes  # see `_own_characters`

    def is_shown(self, characters: Iterable[int]) -> bool:
        # What is in the middle of a long one can be in others too, like the name of a cipher in a key with a password.
        least = SHORTEST_PIECE * (1 + (self.own.count(1) > _LONG_KEY))
        return sum(self.own[character] for character in set(characters)) >= least


@dataclass(frozen=True, slots=True, repr=False)
class _Form:
    """The letters of a key in one of the ways to write it."""

    key: _Key
    letters: bytes
    mask: bytes  # what they are for the hidden key
    of: Sequence[int]  # the character of the key that each of them belongs to
    behind_a_sign: Sequence[bool]

    def is_shown(self, pieces: Iterable[_Piece]) -> bool:
        return self.key.is_shown(chain.from_iterable(self.of[low:high] for _, low, high in pieces))


type _Letters = Iterable[tuple[int, int, int]]  # each with its mask, and with the character it belongs to


def _form(key: _Key, written: _Letters) -> _Form:
    all_of_it = [*written]
    places = [place for place, (letter, _, _) in enumerate(all_of_it) if _IS_LETTER[letter]]
    letters, mask, of = ([all_of_it[place][n] for place in places] for n in range(3))
    behind_a_sign = [place - before > 1 for before, place in pairwise([-1, *places])]
    return _Form(key, bytes(letters), bytes(mask), array("H", of), behind_a_sign)


def _spelled(text: bytes, hidden: bytes, spell: Callable[[int], bytes]) -> _Letters:
    for character, (byte, other) in enumerate(zip(text, hidden, strict=True)):
        for letter, mask in zip(spell(byte), spell(other), strict=True):
            yield letter, mask, character


def _in_base64(text: bytes, hidden: bytes, before: int) -> _Letters:
    """The letters in which there is nothing but ``text``, when it stands behind so many other bytes."""
    size = before + len(text)
    whole, mask = (b64encode(bytes(before) + some + bytes(-size % 3)) for some in (text, hidden))
    for place in range((8 * before + 5) // 6, 8 * size // 6):
        yield whole[place], mask[place], max(0, 6 * place // 8 - before)


def _in_an_address(escape: bytes, byte: int) -> bytes:
    return bytes([byte]) if byte in _STAY_IN_AN_ADDRESS else escape % byte


def _plain(key: _Key) -> _Form:
    return _form(key, zip(_without_escapes(key.text), _hidden(key.text), range(len(key.text)), strict=True))


def _encoded(key: _Key) -> Generator[_Form]:
    text, hidden = key.text, _hidden(key.text)
    for escape in (b"%%%02X", b"%%%02x"):
        yield _form(key, _spelled(text, hidden, partial(_in_an_address, escape)))
    for before in range(3):
        yield _form(key, _in_base64(text, hidden, before))
    for number in (b"%02x", b"%02X"):
        yield _form(key, _spelled(text, hidden, number.__mod__))
    # Numbers without a zero, since a piece of the mask would be none in JSON when it starts with one.
    as_long = bytes(byte if not _IS_LETTER[byte] else 111 if byte >= 100 else 88 for byte in text)
    yield _form(key, _spelled(text, as_long, b"%d".__mod__))


@final
class _Text:
    """A text in which to look for copies, and its letters."""

    def __init__(self, data: bytes) -> None:
        self.data: bytes = data
        self.plain: bytes = _without_escapes(data)
        self.letters: bytes = self.plain.translate(None, _NO_LETTERS)

    @cached_property
    def places(self) -> Sequence[int]:
        """Where each of the letters is."""
        return array("I", compress(range(len(self.plain)), self.plain.translate(_IS_LETTER)))

    def is_behind_a_sign(self, letter: int) -> bool:
        return self.places[letter] - self.places[letter - 1] > 1


@dataclass(frozen=True, slots=True, repr=False)
class _Copy:
    places: Sequence[int]  # of its letters
    mask: bytes
    begin: int  # from where on one has to read to find it


type _Runs = Mapping[
    int, Sequence[tuple[_Form, int]]
]  # by eight letters as a number: the forms that have them, and where


@dataclass(frozen=True, slots=True, repr=False)
class _Known:
    """What to look for, made of all the secrets."""

    runs: _Runs
    shortest: int


def _numbers(letters: bytes, start: int, size: int) -> memoryview[int]:
    """Each ``size`` letters in a row as one number, from the letter ``start`` on."""
    return memoryview(letters)[start : start + (len(letters) - start) // size * size].cast("Q" if size == _RUN else "I")


def _runs(keys: Sequence[_Key]) -> _Runs:
    forms: dict[bytes, _Form] = {}
    room = _MOST_LETTERS
    encoded = (_encoded(key) for key in keys if len(key.text) <= _LONGEST_ENCODED)
    for form in chain(map(_plain, keys), chain.from_iterable(encoded)):
        room -= len(form.letters)
        if room < 0:
            break
        _ = forms.setdefault(form.letters, form)
    runs: dict[int, list[tuple[_Form, int]]] = {}
    for form in forms.values():
        for at in range(len(form.letters) - _RUN + 1):
            if form.key.own.find(0, form.of[at], form.of[at + _RUN - 1] + 1) < 0:
                known = runs.setdefault(int.from_bytes(form.letters[at : at + _RUN], sys.byteorder), [])
                if len(known) < _MOST_FORMS and all(other is not form for other, _ in known):
                    known.append((form, at))
    return runs


def _known(secrets: Iterable[str]) -> _Known:
    keys: list[_Key] = []
    for text in map(str.encode, secrets):
        own, letters = _own_letters(text)
        if own is not None and letters >= SHORTEST_PIECE:
            keys.append(_Key(text, own))
    runs = _runs(keys)
    return _Known(runs, SHORTEST_PIECE if runs else sys.maxsize)


@final
class SpelledSecrets:
    """Secrets to look for in every way to write them. When there are too many, the first ones count."""

    def __init__(self, of_company: Iterable[str] = (), *, of_guest: Iterable[str] = ()) -> None:
        self._secrets: Sequence[str] = [*dict.fromkeys(chain(of_company, of_guest))]

    @override
    def __getstate__(self) -> dict[str, object]:
        """Without what is made of them, which is long, and quickly made again."""
        return {"_secrets": self._secrets}

    @cached_property
    def _known(self) -> _Known:
        return _known(self._secrets)

    @property
    def shortest(self) -> int:
        """The length in bytes of the shortest text that can have a copy in it."""
        return self._known.shortest

    def shown(self, data: bytes) -> bool:
        """Whether there is a copy in ``data``."""
        if len(data) <= _AT_ONCE:
            return next(self._copies(data), None) is not None
        return any(clean is not part for part, clean in self.in_windows([data]))

    def masked(self, data: bytes) -> bytes:
        """``data`` with other letters in place of those of each copy; the same object when there is none."""
        if len(data) <= _AT_ONCE:
            return _with_masks(data, self._copies(data))
        pairs = [*self.in_windows([data])]
        return data if all(clean is part for part, clean in pairs) else b"".join(clean for _, clean in pairs)

    def in_windows(self, pieces: Iterable[bytes]) -> Generator[tuple[bytes, bytes]]:
        """A text of any length as it is and `masked`, both in the same parts, which are not those of ``pieces``."""
        text = bytearray()
        for piece in chain(
            (some[at : at + _AT_ONCE] for some in pieces for at in range(0, len(some), _AT_ONCE)), [None]
        ):
            text += piece or b""
            if piece is not None and len(text) < _AT_ONCE + _READ_AGAIN:
                continue
            data = bytes(text)
            done = len(data) if piece is None else len(data) - _READ_AGAIN
            copies = sorted(self._copies(data), key=lambda copy: copy.begin, reverse=True)
            for copy in copies:
                # One that goes on behind the end is left for the next time, and found as a whole then.
                if len(data) - _LONGEST_COPY < copy.begin < done <= copy.places[-1]:
                    done = copy.begin
            part, copies = data[:done], [copy for copy in copies if copy.places[0] < done]
            yield part, _with_masks(data, copies)[:done] if copies else part
            del text[:done]

    def _copies(self, data: bytes) -> Generator[_Copy]:
        known = self._known
        if len(data) < known.shortest:
            return
        text = _Text(data)
        yield from _keys_in(text, known.runs)


def _with_masks(data: bytes, copies: Iterable[_Copy]) -> bytes:
    """``data`` with other letters in place of those of ``copies``; the same object when there are none."""
    clean = None
    for copy in copies:
        clean = clean or bytearray(data)
        for place, letter in zip(copy.places, copy.mask, strict=True):
            clean[place] = letter
    return data if clean is None else bytes(clean)


def _keys_in(text: _Text, runs: _Runs) -> Generator[_Copy]:
    done = bytearray()
    for start in range(0, _RUN, _STEP) if runs else ():
        numbers = _numbers(text.letters, start, _RUN)
        if runs.keys().isdisjoint(numbers):
            continue
        done = done or bytearray(len(text.letters))
        for n in compress(count(), map(runs.__contains__, numbers)):
            at = start + _RUN * n
            if done[at]:
                continue
            tried = ((form, _pieces(text, at, form, offset)) for form, offset in runs[numbers[n]])
            copies = [(form, pieces) for form, pieces in tried if form.is_shown(pieces)]
            if copies:
                form, pieces = max(copies, key=lambda copy: sum(high - low for _, low, high in copy[1]))
                for begin, low, high in pieces:
                    done[begin : begin + high - low] = b"\1" * (high - low)
                places = array("I", chain.from_iterable(text.places[at : at + high - low] for at, low, high in pieces))
                yield _Copy(places, b"".join(form.mask[low:high] for _, low, high in pieces), places[0])


type _Piece = tuple[int, int, int]  # where it starts among the letters of a text, and which letters of the key it has


def _pieces(text: _Text, at: int, form: _Form, offset: int) -> list[_Piece]:
    """The pieces of the copy that has the run ``at``, in the order of the text."""
    begin, low = _start(text, at, form, offset)
    high = offset + _same(text, at, form, offset)
    before, behind = _before(text, begin, form, low), _behind(text, begin + high - low, form, high)
    return [*reversed([*before]), (begin, low, high), *behind]


def _before(text: _Text, begin: int, form: _Form, low: int) -> Generator[_Piece]:
    """The pieces that end before the letter ``low`` of the key. A few of its letters can be lost between two of them."""
    while low >= _NEXT:
        for high in range(low, max(low - _NEXT, _NEXT - 1), -1):
            at = text.letters.rfind(form.letters[high - _NEXT : high], max(0, begin - _BETWEEN - _NEXT), begin)
            if at >= 0:
                begin, low = _start(text, at, form, high - _NEXT)
                yield begin, low, high
                break
        else:
            return


def _behind(text: _Text, end: int, form: _Form, high: int) -> Generator[_Piece]:
    """The same for those that start with the letter ``high`` or a few letters after it."""
    while len(form.letters) - high >= _NEXT:
        for low in range(high, min(high + _NEXT, len(form.letters) - _NEXT + 1)):
            at = text.letters.find(form.letters[low : low + _NEXT], end, end + _BETWEEN + _NEXT)
            if at >= 0:
                high = low + _same(text, at, form, low)
                end = at + high - low
                yield at, low, high
                break
        else:
            return


def _start(text: _Text, at: int, form: _Form, offset: int) -> tuple[int, int]:
    """Where the letters before these two places stop being the same.

    A few letters behind a sign that the key does not have there, like the last ones of a line number, do not count:
    they are the same by chance.
    """
    begin, low = at, offset
    while begin and low and text.letters[begin - 1] == form.letters[low - 1]:
        begin, low = begin - 1, low - 1
    for more in range(1, min(_NEXT, at - begin + 1)) if low else ():
        if text.is_behind_a_sign(begin + more) and not form.behind_a_sign[low + more]:
            return begin + more, low + more
    return begin, low


def _same(text: _Text, at: int, form: _Form, offset: int) -> int:
    """How many letters are the same from these two places on, but for a few at the end as in `_start`."""
    size, most = 0, min(len(text.letters) - at, len(form.letters) - offset)
    while size < most and text.letters[at + size] == form.letters[offset + size]:
        size += 1
    for less in range(1, min(_NEXT, size)) if offset + size < len(form.letters) else ():
        if text.is_behind_a_sign(at + size - less) and not form.behind_a_sign[offset + size - less]:
            return size - less
    return size
