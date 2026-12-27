"""What the source company's secrets look like in an agent's databases: the login rows, and copies of a key elsewhere.

A key can come up in a chat message, a tool result or a search index, where no rule about tables finds it. So the engine
collects the secrets it knows, and has every copy of one replaced (`company_transfer_credentials.scrub_credentials`).
Most of them come from files that the guest writes. That is why there are limits here: a guest that names a common word
as a key, or thousands of them, changes its own texts with it and nothing else.

OpenClaw compresses a long event and an old session with zstd, and leaves a key in one piece in some of them. A marker
written there would be the end of the text, so it is unpacked, and packed again without its secrets. That goes piece by
piece, since a whole session can be longer than there is memory.
"""

import re
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence, Set as AbstractSet
from compression import zstd
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from io import BytesIO
from itertools import chain, islice, pairwise
from typing import Final, final, overload, override
from urllib.parse import unquote

from app.core.json_types import JsonObject, is_any_list, is_str_dict, json_loads_value, json_object_from

# Shorter than any secret, so none can be in it, and of characters that need no escape in JSON.
MARKER: Final = "[removed]"
SHORTEST_SECRET: Final = 16
_LONGEST_SECRET: Final = 8_192
_MOST_SECRETS: Final = 200  # each one is looked for in every value
_FRAME: Final = b"\x28\xb5\x2f\xfd"  # how a text that zstd has compressed starts
_PIECE: Final = 1024 * 1024  # of a text that is unpacked, and of what it is unpacked from
_LONGEST_TEXT: Final = 1024**3  # of a frame, whose few bytes can stand for any number
READ_AGAIN: Final = 32 * 1024  # bytes; no secret is as long
_MANY_SECRETS: Final = 40
_SHORTEST_WORD: Final = 6  # of what a trace is made of; shorter ones come up by chance
# An address, the name of a variable, a folder of the container and a time zone stand in the config beside the keys.
_IS_NO_SECRET: Final = re.compile(
    r"[a-z][a-z0-9+.-]*://|\$\{|/home/"
    r"|(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[a-z_/]+\Z",
    re.IGNORECASE,
).match
# ``${NAME}`` or ``${NAME:-what to take without it}`` in OpenClaw's config, and with one more ``$`` no variable.
_VARIABLE: Final = re.compile(r"\$(\$?)\{([A-Z_][A-Z0-9_]*)(?::-([^${}]*))?\}")
_NOT_IN_A_NAME: Final = re.compile(r"[^a-z0-9]+")
_SECRET_NAMES: Final = frozenset(
    {
        "access",
        "accesstoken",
        "apikey",
        "clientsecret",
        "idtoken",
        "key",
        "password",
        "refresh",
        "refreshtoken",
        "secret",
        "token",
    }
)
# What else stands before one in the arguments of a program, or in a header among them. Not the end of another word:
# `--compat` names no secret.
_WORDS_BEFORE_A_SECRET: Final = frozenset({"auth", "authorization", "basic", "bearer", "pass", "passwd", "pat", "pwd"})
_PLAIN_HEADERS: Final = frozenset({"accept", "accept-language", "content-type", "user-agent"})
# The user and the password, the path and the query. `urlsplit` refuses an address that is only a little wrong.
_ADDRESS: Final = re.compile(
    r"\s*[a-z][a-z0-9+.-]*://(?:([^/?#]*)@)?[^/?#]*([^?#]*)(?:\?([^#]*))?", re.IGNORECASE
).match
# A header and JSON are one argument. An address or a variable in them is one word.
_WORDS: Final = re.compile(r"\$\{[^{}]*\}|[a-z][a-z0-9+.-]*://[^\s\"'`]+|[^\s\"'`{}\[\],;:=]+", re.IGNORECASE).findall
# An option and a package, with the numbers of their versions, come up in honest texts as well.
_OF_A_PROGRAM: Final = re.compile(
    r"--[a-z][a-z0-9-]*|@[\w.-]+/[\w.-]+(?:@[\w.~^-]+)?|[a-z0-9._-]+@[~^]?\d+\.[\w.-]+"
).fullmatch
_DIGIT: Final = re.compile(r"\d").search
_STORE_OF_THE_USER: Final = "secret_store_entries"
ARCHIVE: Final = "archive_blob"  # the column in which OpenClaw keeps a session that nobody has used for long
OF_AN_ARCHIVE: Final = frozenset({"archive_name", "archive_sha256", "archive_bytes"})
LOGIN_TABLES: Final = frozenset(
    {
        "auth_profile_store",
        "auth_profile_state",
        "config_machine_state",
        "mcp_oauth_stores",
        "mcp_oauth_pending_authorizations",
        _STORE_OF_THE_USER,
    }
)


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


def _unpacked(value: bytes) -> Generator[bytes]:
    """The text in a value that is one frame of zstd and nothing else, in pieces; `zstd.ZstdError` for any other."""
    unpacker, read = zstd.ZstdDecompressor(), 0
    while not unpacker.eof:
        packed = value[read : read + _PIECE] if unpacker.needs_input else b""
        if unpacker.needs_input and not packed:
            raise zstd.ZstdError("The frame has no end")
        read += len(packed)
        if piece := unpacker.decompress(packed, _PIECE):
            yield piece
    if unpacker.unused_data or read < len(value):
        raise zstd.ZstdError("There is more than one frame")


@dataclass(frozen=True, slots=True)
class _Text:
    """What was found in a text that OpenClaw has compressed; ``held`` is None when it goes on for too long to say."""

    size: int
    held: bool | None


def _hash(archive: bytes) -> str:
    return sha256(archive).hexdigest()


@final
class SecretCopies:
    """Secrets to look for: those of the company, and then what a guest's files name as one, up to `_MOST_SECRETS`.

    It never shows them, in a log or an error.
    """

    __slots__ = ("_cleaned", "_looked", "_may_start", "_of_company", "_replaced", "_secrets", "_traces")

    def __init__(self, of_company: Iterable[str] = (), *, of_guest: Iterable[str] = ()) -> None:
        company = tuple(islice(_new(of_company), _MOST_SECRETS))
        self._secrets = tuple(islice(_new(chain(company, of_guest)), _MOST_SECRETS))
        # One can be the start of another, whose end would be left.
        self._replaced = [(text, text.encode()) for text in sorted(self._secrets, key=len, reverse=True)]
        self._of_company = [text for text, _ in self._replaced if text in company]
        self._may_start = _first_letters([secret for _, secret in self._replaced])
        self._traces = tuple(chain.from_iterable(map(_traces, self._secrets)))
        # The last frame, and what came of it: an archive is asked for again for each column beside it.
        self._looked: tuple[bytes, _Text | None] = b"", None
        self._cleaned: bytes | None = None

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

    def packed(self, *values: bytes) -> bool | None:
        """Whether a secret is in a text that OpenClaw has compressed to one of ``values``.

        None when nobody can say, since one of those goes on for too long.
        """
        found = [text.held for text in map(self._text_in, values) if text is not None]
        return None if None in found else any(found)

    def held(self, *values: bytes | None) -> bool | None:
        """Whether one of ``values`` has a secret in it, `seen` or `packed`; None as for that."""
        given = [value for value in values if value is not None]
        packed = self.packed(*given)
        return any(map(self.seen, given)) if packed is False else packed

    def traced(self, value: bytes | None) -> bool:
        """Whether there may be a part of a secret in ``value``, which is no text but what SQLite makes of texts.

        There may be one in a compressed text, which shows none, and of which a delete can have left a piece.
        """
        return value is not None and (_FRAME in value or any(trace in value for trace in self._traces))

    @overload
    def without(self, value: str) -> str: ...
    @overload
    def without(self, value: bytes) -> bytes: ...
    @overload
    def without(self, value: object) -> object: ...
    def without(self, value: object) -> object:
        """``value`` with the marker in place of each secret, also in a text that OpenClaw has compressed.

        Not for one of which `held` cannot say what is in it.
        """
        if isinstance(value, str):
            for secret, _ in self._replaced:
                value = value.replace(secret, MARKER)
        elif isinstance(value, bytes):
            text = self._text_in(value)
            if text is not None:
                return self._packed_anew(text)
            for _, secret in self._replaced:
                value = value.replace(secret, MARKER.encode())
        return value

    def _text_in(self, value: bytes) -> _Text | None:
        """What is in the text of a value that is one whole frame of zstd; None for any other."""
        if not value.startswith(_FRAME):
            return None
        if value != self._looked[0]:
            self._looked, self._cleaned = (value, self._look_through(value)), None
        return self._looked[1]

    def _look_through(self, frame: bytes) -> _Text | None:
        size, held, last = 0, False, b""
        try:
            for piece in _unpacked(frame):
                size += len(piece)
                if size > _LONGEST_TEXT:
                    return _Text(size, None)
                if not held:
                    last += piece
                    held = self.seen(last)
                    last = last[-READ_AGAIN:]
        except zstd.ZstdError:
            return None
        return _Text(size, held)

    def _packed_anew(self, text: _Text) -> bytes:
        """The last frame without the secrets in its ``text``, and without one that shows only in its own bytes."""
        if text.held is None:
            raise ValueError("Nobody can say what is in a text of this length")
        if self._cleaned is None:
            clean, _ = self._looked
            if text.held or self.seen(clean):
                packer, packed = zstd.ZstdCompressor(options={zstd.CompressionParameter.checksum_flag: 1}), BytesIO()
                packer.set_pledged_input_size(text.size)
                for piece in self._hidden(_unpacked(clean)):
                    _ = packed.write(packer.compress(piece))
                _ = packed.write(packer.flush())
                clean = packed.getvalue()
            self._cleaned = clean  # and not before, since there may be no memory for this
        return self._cleaned

    def _hidden(self, pieces: Iterable[bytes]) -> Generator[bytes]:
        """A text with a marker in place of each secret, the same as if each were replaced in all of it at once.

        A marker is as long as the secret, since OpenClaw has the lengths of an event beside it. No secret has a blank
        in it, so none is in such a marker either.

        What is left of a piece waits for the next one. A secret is replaced only as far as the longer ones, which come
        first, are done: one of those that starts in the middle of it would no longer be found.
        """
        text = bytearray()
        starts = [0] * len(self._replaced)  # from where on each of them was not looked for yet
        for piece in chain(pieces, [b""]):
            text += piece
            found, done = self._may_start(text) is not None, len(text)
            for n, (_, secret) in enumerate(self._replaced):
                if piece:
                    done = max(0, done - len(secret) + 1)
                while found and (at := text.find(secret, starts[n], done + len(secret) - 1)) >= 0:
                    starts[n] = at + len(secret)
                    text[at : starts[n]] = MARKER.encode().ljust(len(secret))
                starts[n] = max(starts[n], done)
            yield bytes(text[:done])
            del text[:done]
            starts = [start - done for start in starts]

    @overload
    def renewed(self, column: str, value: str, archive: object) -> str | int: ...
    @overload
    def renewed(self, column: str, value: object, archive: object) -> object: ...
    def renewed(self, column: str, value: object, archive: object) -> object:
        """`without` for a ``value`` that stands beside an archive: its hash, a name with that, or its length.

        OpenClaw reads no archive that is not the one they say.
        """
        value = self.without(value)
        if column not in OF_AN_ARCHIVE or not isinstance(archive, bytes):
            return value
        clean = self.without(archive)
        if clean == archive:
            return value
        if column == "archive_bytes":
            return len(clean)
        return value.replace(_hash(archive), _hash(clean)) if isinstance(value, str) else value

    def without_company(self, sql: str) -> str:
        """`without` for the schema, but only for the company's: what a guest named can be the name of a table there."""
        for secret in self._of_company:
            sql = sql.replace(secret, MARKER)
        return sql


NO_SECRETS: Final = SecretCopies()


@dataclass(frozen=True, slots=True)
class LoginRule:
    """Which rows of a table are logins: all of them, or those whose ``column`` has a key that ``knows`` finds.

    ``asked`` are the keys by which OpenClaw itself looks for one, as far as they are always the same.
    """

    column: str = ""
    knows: Callable[[str], object] = bool
    asked: tuple[str, ...] = ()

    def covers(self, key: object) -> bool:
        """Whether the row with ``key`` is one, however the guest's schema has SQLite compare or keep that key."""
        if not self.column:
            return True
        return bool(self.knows(_as_text(key).rstrip().lower()))


type LoginRules = Mapping[str, LoginRule]


def login_rules(config: JsonObject, *, free: bool, source_tool_names: Iterable[str]) -> LoginRules:
    """The rule for each table in which a transfer removes logins.

    A paid one leaves the user's own secrets, and the logins at the servers that stay in ``config``.
    """
    rules = {
        "auth_profile_store": LoginRule(),
        "auth_profile_state": LoginRule(),
        "config_machine_state": LoginRule(
            "state_key", re.compile(r"authprofiles\.").match, ("authProfiles.store", "authProfiles.state")
        ),
    }
    if free:
        return rules | dict.fromkeys(
            ("mcp_oauth_stores", "mcp_oauth_pending_authorizations", _STORE_OF_THE_USER), LoginRule()
        )
    # Not the other way round, by the company's servers: one that the guest took out of the config, or changed there, has
    # its login here all the same.
    stay = frozenset(_key_ends(config, but=frozenset(source_tool_names)))
    rule = LoginRule("store_key", partial(_is_elsewhere, stay)) if stay else LoginRule()
    return rules | dict.fromkeys(("mcp_oauth_stores", "mcp_oauth_pending_authorizations"), rule)


def _is_elsewhere(stay: AbstractSet[str], key: str) -> bool:
    """Whether the login with ``key`` is at none of the servers with these `_key_ends`.

    OpenClaw writes ``-r-`` and 16 letters behind that end when the login is of a single user.
    """
    end = key[-36:-19] if key[-19:-16] == "-r-" else key[-17:]
    return end not in stay


def _servers(config: JsonObject) -> JsonObject:
    return json_object_from(json_object_from(config.get("mcp")).get("servers"))


def _key_ends(config: JsonObject, *, but: AbstractSet[str]) -> Generator[str]:
    """How OpenClaw's key for the login at each server ends, after the name of the server in letters allowed there."""
    env = json_object_from(config.get("env"))
    variables = {**json_object_from(env.get("vars")), **env}
    for name, server in _servers(config).items():
        url = json_object_from(server).get("url")
        if name not in but and isinstance(url, str):
            address = _VARIABLE.sub(partial(_value_of, variables), url).strip()
            yield "-" + sha256(f"{name}\0{address}".encode(errors="replace")).hexdigest()[:16]


def _value_of(variables: JsonObject, place: re.Match[str]) -> str:
    """What OpenClaw writes in place of a variable; only the container knew one that the config does not have."""
    escape, name, otherwise = place.groups()
    if escape:
        return place[0][1:]
    value = variables.get(name)
    if isinstance(value, str) and value.strip():
        return value
    return otherwise if isinstance(otherwise, str) else place[0]


def _as_text(value: object) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def _strings(values: Iterable[object]) -> Generator[str]:
    return (value for value in values if isinstance(value, str))


def _named_secrets(document: object) -> Generator[str]:
    """The strings under the names that a login or a server has for a secret, at any depth."""
    waiting = [document]
    while waiting:
        item = waiting.pop()
        if is_str_dict(item):  # not `is_json_object`, which looks at every value below as well
            for name, value in item.items():
                if not isinstance(value, str):
                    waiting.append(value)
                elif _NOT_IN_A_NAME.sub("", name.lower()) in _SECRET_NAMES:
                    yield value
        elif is_any_list(item):
            waiting.extend(item)


def _header_secrets(headers: object) -> Generator[str]:
    """What the headers say, each word by itself: the word before a key says what it is for."""
    for name, value in json_object_from(headers).items():
        if isinstance(value, str) and name.lower() not in _PLAIN_HEADERS:
            yield from value.split()


def _address_secrets(address: re.Match[str], *, of_models: bool = False) -> Generator[str]:
    """What may be a key in an address: the password, a value of the query but a version, or a name that has a digit.

    The last does not count in one ``of_models``, where it can be the name of a model.
    """
    user, path, query = address.groups(default="")
    name, _, password = user.partition(":")
    names = () if of_models else filter(_DIGIT, (name, *path.split("/")))
    asked = (part.partition("=") for part in query.split("&"))
    for text in (password, *(value for key, _, value in asked if "version" not in key.lower()), *names):
        yield text
        yield unquote(text)


def _names_a_secret(name: str) -> bool:
    words = _NOT_IN_A_NAME.sub(" ", name.lower()).split()
    return "".join(words).endswith(tuple(_SECRET_NAMES)) or not _WORDS_BEFORE_A_SECRET.isdisjoint(words[-1:])


def _argument_secrets(arguments: Iterable[str]) -> Generator[str]:
    """What may be a key in the arguments of a program: a word with a digit in it, or behind the name of a secret."""
    before = ""
    for argument in arguments:
        if argument.startswith("--"):  # the one before it has no value, like `--no-auth`
            before = ""
        name, _, value = argument.partition("=")
        # Those at the end belong to a key in base64, and behind the name of a secret all of it is one.
        if _ADDRESS(argument) or not value.strip("=") or _names_a_secret(before):
            name, value = before, argument
        for named, word in chain([(name, value)], pairwise([name, *_strings(_WORDS(value))])):
            if address := _ADDRESS(word):
                yield from _address_secrets(address)
            elif _names_a_secret(named) or (_DIGIT(word) and not _OF_A_PROGRAM(word)):
                yield word
        before = argument


def _server_secrets(server: object) -> Generator[str]:
    fields = json_object_from(server)
    yield from _header_secrets(fields.get("headers"))
    yield from _strings(json_object_from(fields.get("env")).values())
    yield from _named_secrets(fields)
    url, arguments = fields.get("url"), fields.get("args")
    if isinstance(url, str) and (address := _ADDRESS(url)):
        yield from _address_secrets(address)
    if is_any_list(arguments):
        yield from _argument_secrets(_strings(arguments))


def config_secrets(config: JsonObject, *, free: bool, source_tool_names: Iterable[str]) -> Generator[str]:
    """What may be a secret of the source company in ``openclaw.json``; for a free transfer also the user's own."""
    servers = _servers(config)
    for name in source_tool_names:
        yield from _server_secrets(servers.get(name))
    for provider in json_object_from(json_object_from(config.get("models")).get("providers")).values():
        fields = json_object_from(provider)
        yield from _strings([fields.get("apiKey")])
        yield from _header_secrets(fields.get("headers"))
        for address in filter(None, map(_ADDRESS, _strings([fields.get("baseUrl")]))):
            yield from _address_secrets(address, of_models=True)
    env = json_object_from(config.get("env"))
    yield from _strings(chain(json_object_from(env.get("vars")).values(), env.values()))
    if free:
        for server in servers.values():
            yield from _server_secrets(server)


def login_secrets(table: str, columns: Sequence[str], row: Sequence[object]) -> Generator[str]:
    """What may be a secret in a row of a login table: a value of the user's store, or in the JSON of a login."""
    for column, value in zip(columns, row, strict=True):
        if not isinstance(value, (str, bytes)):
            continue
        if table == _STORE_OF_THE_USER and column.lower() == "value":
            yield _as_text(value)
        try:
            document = json_loads_value(value)
        except ValueError, RecursionError:  # it is no JSON, or nested too deep to be a login
            continue
        yield from _named_secrets(document)
