"""What the source company's secrets look like in an agent's databases: copies of a key in any row.

A key can come up in a chat message, a tool result or a search index, where no rule about tables finds it. So the engine
collects the secrets it knows, and has every copy of one replaced (`company_transfer_credentials.scrub_credentials`).
Most of them come from files that the guest writes. That is why there are limits here: a guest that names a common word
as a key, or thousands of them, changes its own texts with it and nothing else.
"""

import re
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from itertools import chain, islice
from typing import Final, final, overload, override

# Shorter than any secret, so none can be in it, and of characters that need no escape in JSON.
MARKER: Final = "[removed]"
SHORTEST_SECRET: Final = 16
_LONGEST_SECRET: Final = 8_192
_MOST_SECRETS: Final = 200  # each one is looked for in every value
READ_AGAIN: Final = 32 * 1024  # bytes; no secret is as long
_MANY_SECRETS: Final = 40
_SHORTEST_WORD: Final = 6  # of what a trace is made of; shorter ones come up by chance
# An address, the name of a variable, a folder of the container and a time zone stand in the config beside the keys.
_IS_NO_SECRET: Final = re.compile(
    r"[a-z][a-z0-9+.-]*://|\$\{|/home/"
    r"|(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[a-z_/]+\Z",
    re.IGNORECASE,
).match


def _is_secret(text: str) -> bool:
    return (
        SHORTEST_SECRET <= len(text) <= _LONGEST_SECRET
        and text.isprintable()  # which also says that it has a form in UTF-8
        and " " not in text
        and _IS_NO_SECRET(text) is None
    )


def _new(texts: Iterable[str]) -> Generator[str]:
    """Each secret once, as soon as it comes: the guest can have a login go on for longer than there is memory."""
    seen: set[str] = set()
    for text in filter(_is_secret, map(str.strip, texts)):
        if text not in seen:
            seen.add(text)
            yield text


def _traces(secret: str) -> Generator[bytes]:
    """What is left of ``secret`` where SQLite does not keep it in one piece.

    A deleted text can go over two pages, and then one half of the secret is whole. A full-text index has its words in
    lower case, and leaves out how a word starts when the one before it starts in the same way.
    """
    middle = len(secret) // 2
    yield secret[:middle].encode()
    yield secret[middle:].encode()
    words = "".join(letter if letter.isalnum() else " " for letter in secret.lower()).split()
    word = max(words, key=len, default="")
    end = word[len(word) // 2 :].encode()
    if len(end) >= _SHORTEST_WORD:
        yield end


def _first_letters(secrets: Sequence[bytes]) -> Callable[[bytes | bytearray], object]:
    """A search for a place where one of ``secrets`` may start, by the first letters of all of them at once.

    It takes as long as a search for each of `_MANY_SECRETS`, and a third of one for each of two hundred. So with fewer
    it answers at once that there may be one.
    """
    if len(secrets) < _MANY_SECRETS:
        return re.compile(b"").search
    places = ({secret[place] for secret in secrets} for place in range(SHORTEST_SECRET))
    return re.compile(b"".join(b"[%b]" % b"".join(b"\\x%02x" % letter for letter in some) for some in places)).search


@final
class SecretCopies:
    """Secrets to look for: those of the company, and then what a guest's files name as one, up to `_MOST_SECRETS`.

    It never shows them, in a log or an error.
    """

    __slots__ = ("_may_start", "_of_company", "_replaced", "_secrets", "_traces")

    def __init__(self, of_company: Iterable[str] = (), *, of_guest: Iterable[str] = ()) -> None:
        company = tuple(islice(_new(of_company), _MOST_SECRETS))
        self._secrets = tuple(islice(_new(chain(company, of_guest)), _MOST_SECRETS))
        # One can be the start of another, whose end would be left.
        self._replaced = [(text, text.encode()) for text in sorted(self._secrets, key=len, reverse=True)]
        self._of_company = [text for text, _ in self._replaced if text in company]
        self._may_start = _first_letters([secret for _, secret in self._replaced])
        self._traces = tuple(chain.from_iterable(map(_traces, self._secrets)))

    def __iter__(self) -> Iterator[str]:
        return iter(self._secrets)

    def __len__(self) -> int:
        return len(self._secrets)

    @override
    def __repr__(self) -> str:
        return f"<{len(self)} secrets>"

    def seen(self, value: bytes) -> bool:
        """Whether a secret is in the bytes of ``value``."""
        return self._may_start(value) is not None and any(secret in value for _, secret in self._replaced)

    def held(self, *values: bytes | None) -> bool:
        """Whether one of ``values`` has a secret in it."""
        return any(self.seen(value) for value in values if value is not None)

    def traced(self, value: bytes | None) -> bool:
        """Whether there may be a part of a secret in ``value``, which is no text but what SQLite makes of texts."""
        return value is not None and any(trace in value for trace in self._traces)

    @overload
    def without(self, value: str) -> str: ...
    @overload
    def without(self, value: bytes) -> bytes: ...
    @overload
    def without(self, value: object) -> object: ...
    def without(self, value: object) -> object:
        """``value`` with the marker in place of each secret."""
        if isinstance(value, str):
            for secret, _ in self._replaced:
                value = value.replace(secret, MARKER)
        elif isinstance(value, bytes):
            for _, secret in self._replaced:
                value = value.replace(secret, MARKER.encode())
        return value

    def without_company(self, sql: str) -> str:
        """`without` for the schema, but only for the company's: what a guest named can be the name of a table there."""
        for secret in self._of_company:
            sql = sql.replace(secret, MARKER)
        return sql


NO_SECRETS: Final = SecretCopies()
