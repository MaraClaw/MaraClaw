"""Copies of a secret that a search for the secret as it is does not find: encoded, in pieces, or short.

A text is reduced to its letters and digits, and so is a secret: as it is, in base64, in hex, and as the numbers of its
bytes. That undoes at once what JSON, a program or the end of a line put between them. Eight letters in a row that a
secret has as well lead to a copy. It goes on where the next letters of the secret are not far away, as in a dump with
16 bytes in a line.

The letters of a copy are replaced by as many others. So JSON stays JSON, base64 can still be decoded, and a length or
an offset that is kept somewhere else stays right.

Much of what is looked for was named as a secret by a guest, and can be any word. So only what looks like a key counts
wherever it stands, and only a long one in pieces. A word counts behind the name of a secret, as in ``password: word``.
And of what others can have a part of, only all of it is a copy.
"""

import re
import sys
from array import array
from base64 import b64decode, b64encode
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property, partial
from html.entities import codepoint2name
from itertools import chain, compress, count, islice, pairwise
from string import ascii_letters, digits
from typing import Final, Literal, final, override
from urllib.parse import quote

SHORTEST_PIECE: Final = 16  # characters of a key that are a copy of it
_LONG_KEY: Final = 128  # with more of its own than that, it takes twice as many
_SHORTEST_KEY: Final = 8
SHORTEST_WORD: Final = 4  # of a secret that is looked for only behind the name of one
_LONGEST_WORD: Final = 512
_LONGEST_ENCODED: Final = 4_096
_MOST_LETTERS: Final = 250_000  # of the keys in all their forms, each of which takes 200 bytes
_MOST_FORMS: Final = 8  # that are tried for the same letters
_MOST_WORDS: Final = 40
_MANY_WORDS: Final = 20  # in all their forms, for which one look for some letters of all is quicker than one for each
_RUN: Final = 8  # letters in a row, which are looked at as one number
_STEP: Final = 4  # from run to run in a text; so 11 letters of a key in a row have one of its runs in them
_NEXT: Final = 4  # letters by which the next piece of a copy is known, and by which a word is
_BETWEEN: Final = 64  # letters of something else that there can be between two pieces
_BEFORE: Final = 64  # bytes before a word in which there can be the name of a secret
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
_IS_ONE_WORD: Final = re.compile(rb"[A-Za-z]?[a-z]*|[A-Z]*").fullmatch
_SIGNS_BETWEEN: Final = re.compile(r"\\+|[^\\]").finditer
# How the keys of Stripe for a server start. The next characters say whose account it is, as in the key for a browser.
_STARTS_OF_STRIPE: Final = (b"sk_live_51", b"sk_test_51", b"rk_live_51", b"rk_test_51")
_ACCOUNT_OF_STRIPE: Final = 25  # characters with that start
_LONGEST_START: Final = 192
_OPENSSH: Final = b"openssh-key-v1\0"
# Which values of a private key its public half has not. The first one says what kind of a key it is.
_OWN_OF_OPENSSH: Final = {
    b"ssh-rsa": slice(3, 7),
    b"ssh-ed25519": slice(2, 3),
    b"ssh-dss": slice(5, 6),
    b"ecdsa-sha2-nistp256": slice(3, 4),
    b"ecdsa-sha2-nistp384": slice(3, 4),
    b"ecdsa-sha2-nistp521": slice(3, 4),
}
# How the file of a key starts, also without its end: with the number of a version, or with the name of what follows, as
# in a certificate, a public key, or a private one with a password.
_SIZE: Final = rb"(?:[\x00-\x7f]|\x81[\s\S]|\x82[\s\S]{2}|\x83[\s\S]{3})"
_IS_OF_A_KEY: Final = re.compile(
    rb"openssh-key-v1\x00{4}[\s\S]|\x30%b(?:\x02\x01[\x00-\x03]|\x30%b(?:\x06|\xa0\x03\x02\x01))" % (_SIZE, _SIZE)
).match

_NAMES: Final = (
    rb"(?:pass|passwd|password|passcode|passphrase|pwd|\bpw|salt|secret|token|key|auth|authorization|credentials?"
    rb"|\bmk|m\xe1\xba[\xac\xad]t kh\xe1\xba[\xa8\xa9]u|mat khau)"  # in Vietnamese
)
# As they are, and as HTML and an address write them.
_SIGNS: Final = rb"(?:[\s\"'`*\\\[\](){}<>]|&(?:quot|apos|lt|gt|#3[49]);|%(?:2[027]|0[ad])){0,12}"
_IS_NAMED: Final = re.compile(  # in small letters
    rb"(?:"
    # In a config, a program, a table or a sentence. In a manifest, the name and the value have a line each.
    + (_NAMES + rb"(?:[\s\"',\\]{1,16}value)?" + _SIGNS)
    + (rb"(?:=>|:=|[:=|]|%3[ad]|\bis\b|\bla\b|l\xc3[\x80\xa0])" + _SIGNS)
    + (rb"|" + _NAMES + rb"\\*[\"'],\s{0,8}\\*[\"']")
    # In XML, where the tag has the name, or an attribute of it.
    + (rb"|" + _NAMES + rb"(?:[\"']|\s[^<>]{0,30}=[^<>]{0,30})?(?:>|&gt;)" + _SIGNS)
    + rb"|(?:passwd|password|passphrase|pwd|m\xe1\xba[\xac\xad]t kh\xe1\xba[\xa8\xa9]u|mat khau)[\s\"'`*]{1,8}"
    # As an option of a program, also in a list of YAML, and in a header.
    + rb"|--?[a-z-]*(?:pass|passwd|password|pwd|secret|token|key)(?:[\s=]{1,4}|[\"']?\s{1,16}-\s{1,4})[\"']?"
    + rb"|\s-p[\"']?|(?:\blogin|sshpass)\b[^\n]{0,40}\s-p\s[\"']?|(?:bearer|basic)\s{1,4}"
    # Behind the user in an address, in the arguments of curl, and in a line for PostgreSQL.
    + rb"|(?:://|\s-u\s?[\"']?|--user[\s=][\"']?|:(?:\d{4,5}|\*):[^\s:]{1,64}:)[^\s/?#@:]*:"
    + rb")\Z"
).search
_GOES_ON: Final = re.compile(rb"[0-9A-Za-z]|[-_.+/][0-9A-Za-z]|\(").match
_ARE_ONE_WORD: Final = re.compile(rb"[0-9A-Za-z]{2}").match


def _without_escapes(text: bytes) -> bytes:
    for sign, escape, blanks in _ESCAPES:
        if sign in text:
            text = escape.sub(blanks, text)
    return text


def _hidden(text: bytes) -> bytes:
    """``text`` with other letters. A part of it that is a number stays one, since JSON may have no quotes around it."""
    return _PARTS.sub(lambda part: (b"1" if part[0].isdigit() else b"x") * len(part[0]), text)


def _values_of_openssh(data: bytes, at: int) -> Generator[tuple[int, int]]:
    """Where each value from ``at`` on starts and ends. Its size stands before it."""
    while at < len(data):
        start = at + 4
        at = start + int.from_bytes(data[at:start])
        yield start, at


def _own_of_openssh(data: bytes) -> Sequence[tuple[int, int]]:
    """Where a private key in the format of OpenSSH has something that its public half has not."""
    how = [*islice(_values_of_openssh(data, len(_OPENSSH)), 3)]  # it is encrypted; then comes the number of keys
    halves = [*islice(_values_of_openssh(data, how[-1][1] + 4), 2)]
    if len(halves) < 2:  # it was cut off before the private one
        return ()
    if data[slice(*how[0])] != b"none":
        return halves[1:]
    values = [*islice(_values_of_openssh(data, halves[1][0] + 8), 8)]  # behind a number that is there twice
    kind = data[slice(*values[0])] if values else b""
    own = values[_OWN_OF_OPENSSH.get(kind, slice(1, 8))]
    return [(at, at + 32) for at, _ in own] if kind == b"ssh-ed25519" else own  # the public one is behind that again


def _values_of_der(data: bytes, first: int, end: int) -> Sequence[tuple[int, int, int]]:
    """The kind, the start and the end of each value from ``first`` to ``end``, where the last one can be cut off."""
    found: list[tuple[int, int, int]] = []
    at = first
    while at + 2 <= end:
        kind, size = data[at], data[at + 1]
        at += 2
        if size >= 0x80:  # so many bytes have the size
            start = at
            at += size - 0x80
            size = int.from_bytes(data[start:at])
        found.append((kind, at, min(at + size, end)))
        at += size
    return found


def _own_of_der(data: bytes) -> Sequence[tuple[int, int]]:
    """Where a private key in the format of most programs has something that its public half has not.

    With a password that is what is encrypted. What is beside it says how to open it, or whose key it is.
    """
    waiting, own = [(0, len(data))], list[tuple[int, int]]()
    while waiting:
        values = _values_of_der(data, *waiting.pop())
        places = [(at, end) for _, at, end in values]
        match [kind for kind, _, _ in values]:
            case [2, 2, 2, *_]:  # RSA, of which the third number is a short one, or DSA
                first, end = places[2]
                own += places[3 if end - first < SHORTEST_PIECE else 5 :]
            case [2, 4, *_]:  # an elliptic curve, whose numbers others have as well
                own += places[1:2]
            case [2, 0x30, *_] if data[slice(*places[0])] != b"\3":  # what kind it is of, and then the key itself
                waiting += places[2:3]
            case [2]:
                own += places
            case [*_, 3]:  # a public key, or what somebody has signed
                pass
            case _:
                for kind, at, end in values:
                    if kind & 0x20 or _IS_OF_A_KEY(data, at):  # it is made of others
                        waiting.append((at, end))
                    elif kind == 4:  # what is encrypted is one
                        own.append((at, end))
    return own


def _own_of_a_private_key(text: bytes) -> bytes | None:
    """The same as `_own_characters` for the file of a key, where anybody may have what is in its public half as well.

    It can have lost its end. A public key and a certificate have nothing of their own.
    """
    if not text.startswith((b"M", b"b3BlbnNz")):
        return None
    letters = text.rstrip(b"=")
    letters = letters[:-1] if len(letters) % 4 == 1 else letters
    try:
        data = b64decode(letters + b"=" * (-len(letters) % 4), validate=True)
    except ValueError:
        return None
    if _IS_OF_A_KEY(data) is None:
        return None
    own = bytearray(len(text))
    for at, end in _own_of_openssh(data) if data.startswith(_OPENSSH) else _own_of_der(data):
        for character in range(-(-4 * at // 3), min(4 * end // 3, len(text))):  # each stands for six bits
            own[character] = 1
    return bytes(own)


def _own_letters(text: bytes) -> tuple[bytes | None, int]:
    """What `_own_characters` says of ``text``, and how many letters and digits those are."""
    own = _own_characters(text)
    return own, sum(map(int.__and__, own, text.translate(_IS_LETTER), strict=True)) if own is not None else 0


def looks_like_a_key(text: str) -> bool:
    """Whether ``text`` is a key though nothing says so: long, and random in more than a few letters between words."""
    written = text.encode(errors="replace")  # out of JSON it can have half a letter in it
    parts = (part[0] for part in _PARTS.finditer(_without_escapes(written)))
    return (
        sum(len(part) for part in parts if not _is_a_name(part)) >= SHORTEST_PIECE
        and _own_letters(written)[1] >= SHORTEST_PIECE
    )


def _is_a_name(part: bytes) -> bool:
    """Whether ``part`` is made of words, maybe with a number and a few letters between them: ``S3StorageBackend``."""
    has_capitals_inside = not (part.islower() or part.isupper())
    return _IS_OF_WORDS(part) is not None or (has_capitals_inside and len(part) >= 3 * sum(1 for _ in _WORDS(part)))


def _own_characters(text: bytes) -> bytes | None:
    """A 1 for each character of ``text`` that is not the same in others, or None when it can be made of words.

    A key changes between words, capitals and numbers more often than a name does. The words and the numbers at its
    start and its end say what it is for.
    """
    known = _own_of_a_private_key(text)
    if known is not None:
        return known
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
    """A secret of which a piece is a copy as well, or only the ``whole`` of it."""

    text: bytes
    own: bytes  # see `_own_characters`
    whole: bool = False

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


@dataclass(frozen=True, slots=True, repr=False)
class _Word:
    """A secret that is too short, or too much like a word, to look for pieces of it."""

    part: bytes  # the longest one between two of its signs, which is found quickly
    pattern: re.Pattern[bytes]  # with a group for each of these parts
    masks: Sequence[bytes]
    named: bool  # it counts behind the name of a secret only

    def copies(self, text: _Text) -> Iterable[_Copy]:
        return self._copies(text) if self.part in text.data else ()

    def _copies(self, text: _Text) -> Generator[_Copy]:
        for found in self.pattern.finditer(text.data):
            first, last = found.span()
            if (not self.named and _stands_alone(text.plain, first, last)) or _is_named(text.plain, first, last):
                parts = (range(*found.span(group)) for group in range(1, len(self.masks) + 1))
                yield _Copy(array("I", chain.from_iterable(parts)), b"".join(self.masks), max(0, first - _BEFORE))


@dataclass(frozen=True, slots=True, repr=False)
class _WordInBase64:
    """The same in the middle of a text in base64, where nothing shows what stands before it."""

    letters: bytes
    mask: bytes

    def copies(self, text: _Text) -> Iterable[_Copy]:
        return self._copies(text) if self.letters in text.letters else ()

    def _copies(self, text: _Text) -> Generator[_Copy]:
        at = text.letters.find(self.letters)
        while at >= 0:
            places = text.places[at : at + len(self.letters)]
            yield _Copy(places, self.mask, places[0])
            at = text.letters.find(self.letters, at + len(self.letters))


def _stands_alone(plain: bytes, first: int, last: int) -> bool:
    return not any(at >= 0 and _ARE_ONE_WORD(plain, at) for at in (first - 1, last - 1))


def _is_named(plain: bytes, first: int, last: int) -> bool:
    return _GOES_ON(plain, last) is None and _IS_NAMED(plain[max(0, first - _BEFORE) : first].lower()) is not None


def _written(sign: str, *, is_first: bool) -> bytes:
    """A pattern for a sign as it is, behind a backslash, and as an address, JSON or HTML writes it.

    Backslashes in a row come here as one sign: each of them would try every way to share them with the others. And
    where a search starts with them, it starts with the first one only, or it would look at a long row again and again.
    """
    if sign.startswith("\\"):
        before = rb"(?<!\\)(?<!%5c)(?<!%5C)(?<!&#92;)" if is_first else b""
        return before + rb"(?:\\|(?i:%%5c|&#92;)){%d,}+" % len(sign)
    code, units, quoted = ord(sign), sign.encode("utf-16-be"), quote(sign, safe="")
    row = r"(?<!\\)\\++" if is_first else r"\\++"
    ways = [
        "".join(rf"{row if at == 0 else r'\\++'}u{units[at : at + 2].hex()}" for at in range(0, len(units), 2)),
        f"&(?:#0*+{code}|#x0*+{code:x}|{'apos' if sign == "'" else codepoint2name.get(code, 'none')});",
        *([re.escape(quoted)] if quoted != sign else []),  # and no second way for the first one
    ]
    return rf"(?:(?:{row})?+".encode() + re.escape(sign.encode()) + b"|(?i:" + "|".join(ways).encode() + b"))"


def _words(secret: str, *, named: bool) -> Generator[tuple[bytes, _Word | _WordInBase64]]:
    """What to look for to find ``secret``, each with the letters that are the same in every way to write it."""
    text = secret.encode()
    split = re.split("([0-9A-Za-z]+)", secret)  # each second one is of letters
    parts = [part.encode() for part in split[1::2]]
    written = (
        f"({some})".encode()
        if n % 2
        else b"".join(_written(sign[0], is_first=n == sign.start() == 0) for sign in _SIGNS_BETWEEN(some))
        for n, some in enumerate(split)
    )
    yield text, _Word(max(parts, key=len), re.compile(b"".join(written)), [*map(_hidden, parts)], named)
    if named:
        whole, mask = (b64encode(some).rstrip(b"=") for some in (text, _hidden(text)))
        yield whole, _Word(whole, re.compile(b"(" + re.escape(whole) + b")"), [mask], named)
    # In the middle of another text, a word says too little. But behind a colon it is the password in a header.
    before = b":" if named else b""
    for place in range(3):
        form = _form(_Key(text, b""), _in_base64(before + text, before + _hidden(text), place))
        if len(form.letters) >= _SHORTEST_KEY:
            yield form.letters, _WordInBase64(form.letters, form.mask)


def _says_nothing(text: bytes) -> bool:
    if not SHORTEST_WORD <= len(text) <= _LONGEST_WORD or _hidden(text) == text:
        return True
    return len(text) < SHORTEST_PIECE and _IS_ONE_WORD(text) is not None


type _Runs = Mapping[
    int, Sequence[tuple[_Form, int]]
]  # by eight letters as a number: the forms that have them, and where
type _Words = Mapping[int, Sequence[_Word | _WordInBase64]]  # by four letters of each; those that have none are at 0


@dataclass(frozen=True, slots=True, repr=False)
class _Known:
    """What to look for, made of all the secrets."""

    runs: _Runs
    words: _Words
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


def _by_letters(words: Iterable[tuple[bytes, _Word | _WordInBase64]]) -> _Words:
    found: dict[int, list[_Word | _WordInBase64]] = {}
    for text, word in words:
        # The last ones of a part: the first one can belong to an escape.
        part = max(_PARTS.findall(_without_escapes(text)), key=len, default=b"")[-_NEXT:]
        found.setdefault(int.from_bytes(part, sys.byteorder) if len(part) == _NEXT else 0, []).append(word)
    return found


type _Kind = Literal["of the company", "of the guest", "whole"]


def _known(secrets: Mapping[str, _Kind]) -> _Known:
    keys: list[_Key] = []
    others: list[tuple[str, bool]] = []
    for secret, kind in secrets.items():
        text = secret.encode()
        own, letters = _own_letters(text)
        if own is not None and letters >= SHORTEST_PIECE:
            keys.append(_Key(text, own, whole=kind == "whole"))
        elif (own is None or any(own)) and not _says_nothing(text):
            others.append((secret, own is None and not (kind == "of the company" and len(text) >= SHORTEST_PIECE)))
    others = others[:_MOST_WORDS]
    runs = _runs(keys)
    return _Known(
        runs,
        _by_letters(chain.from_iterable(_words(secret, named=named) for secret, named in others)),
        min([len(secret.encode()) for secret, _ in others] + [SHORTEST_PIECE] * bool(runs), default=sys.maxsize),
    )


@final
class SpelledSecrets:
    """Secrets to look for in every way to write them. When there are too many, the first ones count.

    What a guest named as one can be any word. What the company has is one, but when it is short, it can be a word too.
    Of one that is given as a ``whole``, a part says nothing.
    """

    def __init__(
        self, of_company: Iterable[str] = (), *, of_guest: Iterable[str] = (), whole: Iterable[str] = ()
    ) -> None:
        self._secrets: dict[str, _Kind] = dict.fromkeys(of_company, "of the company")
        for secret in of_guest:
            _ = self._secrets.setdefault(secret, "of the guest")
        for secret in whole:
            _ = self._secrets.setdefault(secret, "whole")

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
        yield from _words_in(text, known.words)


def _with_masks(data: bytes, copies: Iterable[_Copy]) -> bytes:
    """``data`` with other letters in place of those of ``copies``; the same object when there are none."""
    clean = None
    for copy in copies:
        clean = clean or bytearray(data)
        for place, letter in zip(copy.places, copy.mask, strict=True):
            clean[place] = letter
    return data if clean is None else bytes(clean)


def _words_in(text: _Text, words: _Words) -> Generator[_Copy]:
    there = words.keys()
    if len(words) > _MANY_WORDS:
        there = {0}.union(*(words.keys() & _numbers(text.letters, start, _NEXT) for start in range(_NEXT)))
    for word in chain.from_iterable(words.get(number, ()) for number in there):
        yield from word.copies(text)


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
    if form.key.whole:  # one piece, or none
        first, size = at - offset, len(form.letters)
        return [(first, 0, size)] if first >= 0 and text.letters.startswith(form.letters, first) else []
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
