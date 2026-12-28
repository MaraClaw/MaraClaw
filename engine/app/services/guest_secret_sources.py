"""Which values are secrets of the source company: what a config or a login names as one, and what may be one.

Most of them come from files that the guest writes. That is why there are limits here: a guest that names a common word
as a key, or thousands of them, changes its own texts with it and nothing else.
"""

import re
from collections.abc import Generator, Iterable, Sequence
from itertools import chain, pairwise
from typing import Final
from urllib.parse import unquote

from app.core.json_types import JsonObject, is_any_list, is_str_dict, json_loads_value, json_object_from

SHORTEST_SECRET: Final = 16
_LONGEST_SECRET: Final = 8_192
# An address, the name of a variable, a folder of the container and a time zone stand in the config beside the keys.
_IS_NO_SECRET: Final = re.compile(
    r"[a-z][a-z0-9+.-]*://|\$\{|/home/"
    r"|(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[a-z_/]+\Z",
    re.IGNORECASE,
).match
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


def _is_secret(text: str) -> bool:
    return (
        SHORTEST_SECRET <= len(text) <= _LONGEST_SECRET
        and text.isprintable()  # which also says that it has a form in UTF-8
        and " " not in text
        and _IS_NO_SECRET(text) is None
    )


def secrets_in(texts: Iterable[str]) -> Generator[str]:
    """Each secret once, as soon as it comes: the guest can have a login go on for longer than there is memory."""
    seen: set[str] = set()
    for text in filter(_is_secret, map(str.strip, texts)):
        if text not in seen:
            seen.add(text)
            yield text


def servers_in(config: JsonObject) -> JsonObject:
    return json_object_from(json_object_from(config.get("mcp")).get("servers"))


def as_text(value: object) -> str:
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
    servers = servers_in(config)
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
            yield as_text(value)
        try:
            document = json_loads_value(value)
        except ValueError, RecursionError:  # it is no JSON, or nested too deep to be a login
            continue
        yield from _named_secrets(document)
