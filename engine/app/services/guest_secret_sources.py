"""Which values are secrets of the source company: what a config, a login or a file names as one, and what may be one.

Most of them come from files that the guest writes. That is why there are limits here: a guest that names a common word
as a key, or thousands of them, changes its own texts with it and nothing else. A short value is only a secret when the
place it comes from says so.

A value that nothing names as a secret is one as a whole at most, and only when its name does not say what else it is.
Others have a part of it as well: the id of a cloud, the name of a host, or what every file of its kind starts with.
"""

import re
from base64 import b64decode
from collections.abc import Generator, Iterable, Mapping, Sequence
from itertools import chain, islice, pairwise
from string import punctuation, whitespace
from typing import ClassVar, Final, final
from urllib.parse import unquote

from app.core.json_types import is_any_list, is_str_dict, json_loads_value, mapping_from_row
from app.services.guest_secret_spellings import SHORTEST_PIECE, SHORTEST_WORD, looks_like_a_key

_LONGEST_SECRET: Final = 8_192
_LONGEST_VALUE: Final = 128 * 1024  # of a variable or an argument; Linux starts no program with a longer one
_LONGEST_NAME: Final = 128  # of which the end says whether it names a secret
_MOST_SETTINGS: Final = 200  # whose value is looked for in one text

# How the name of a secret ends. The public half of a key is none, nor what .NET calls a token of that.
_ENDS_OF_NAMES: Final = (
    "access",
    r"(?<!public)(?<!public[-_. ])(?<!publishable)(?<!publishable[-_. ])key",
    "passphrase",
    "pass[-_. ]phrase",
    "password",
    "pass[-_. ]word",
    "refresh",
    "salt",
    "secret",
    "(?<!publickey)token",
)
# And with which word of its own. Not with the end of another one: `--compat` names no secret.
_LAST_WORDS_OF_NAMES: Final = (
    "auth",
    "authorization",
    "basic",
    "bearer",
    "pass",
    "passwd",
    "pat",
    "pwd",
    "sig",
    "signature",
)
_NAMED: Final = "|".join(
    [*map("(?<={})".format, _ENDS_OF_NAMES), *map("(?<=(?<![a-z0-9]){})".format, _LAST_WORDS_OF_NAMES)]
)
_IS_NAMED: Final = re.compile(_NAMED, re.IGNORECASE).match
# But the key of a project or of a row says which one it is, and one of nothing can do that too.
_IS_OF_A_THING: Final = re.compile(
    r"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z]))"
    r"(?i:(?:board|cache|foreign|issue|object|parameter|partition|project|range|row|sort|space|tag|team)[-_. ]?key)\Z"
).search
_IS_OF_NOTHING: Final = re.compile(r"\W*key\W*", re.IGNORECASE).fullmatch
# In front of a user and the password in one value, as `curl` takes them.
_NAMED_BOTH: Final = "|".join(map("(?<={})".format, ("auth", "credential", "credentials", "login", "userpwd")))
_NAMES_BOTH: Final = re.compile(rf"(?:\A--?u(?:ser)?|{_NAMED_BOTH})\Z", re.IGNORECASE).search
_NAME_FOR_BOTH: Final = "secret auth"  # and for a secret by itself
_NAMES_IN_A_TEXT: Final = re.compile(
    rf"(?<![\w.-])(?:--?u(?:ser)?(?![\w.-])|[\w.-]++(?:{_NAMED}|{_NAMED_BOTH}))", re.IGNORECASE
).finditer
# The names of a login, in which a secret has one of its own.
_NAMES_OF_A_LOGIN: Final = frozenset(
    {
        "access",
        "accesstoken",
        "apikey",
        "clientsecret",
        "idtoken",
        "key",
        "passphrase",
        "password",
        "refresh",
        "refreshtoken",
        "secret",
        "token",
    }
)
_NOT_IN_A_NAME: Final = re.compile(r"[^a-z0-9]+")
# In the name of what looks like a key and is none, or what others have as well. A key or a secret can have an id that is
# one.
_OF_SOMETHING_ELSE: Final = re.compile(
    r"(?i:(?<!in)voice|model|version|commit|digest|revision|scope|audience|publi(?:c|shable)[-_. ]?key(?:s|token)?"
    r"|(?:bucket|checksum|e-?mail|fingerprint|host(?:name)?|image|rev|sha(?:-?\d+)?|tag|thumbprint|user(?:name)?)\Z"
    r"|(?:uu|gu)id\Z|(?:\A|(?<!key)(?<!secret)(?<!session)[\W_])ids?\Z|-m\Z)"
    r"|(?<=[a-z0-9])(?<!(?i:key))(?<!(?i:secret))(?<!(?i:session))I[dD]s?\Z"
).finditer
# Many a name has the word for a secret somewhere, as in `API_KEY_OF_THE_CRM`. Then what looks like a key is one.
_OF_A_SECRET: Final = re.compile(
    r"api[-_. ]?key|pass(?:word|wd|phrase)|secret|token(?!iz)|credential|(?<![a-z])keys?(?![a-z])", re.IGNORECASE
).finditer
# The names in a private key as JSON has it: of what only it has, and of what its public half has as well.
_OF_THE_PRIVATE_HALF: Final = frozenset({"d", "dp", "dq", "k", "p", "q", "qi"})
_OF_THE_PUBLIC_HALF: Final = frozenset({"n", "e", "x", "y", "kid", "x5c", "x5t", "x5t#S256"})

# An address, a variable, a folder of the container and a time zone stand in the config beside the keys, and the word
# that a server without a key gets for one (`guest_provider_placeholder`). So does the public key of an SSH server. And a
# program says where it takes a secret from.
_IS_NO_SECRET: Final = re.compile(
    r"[a-z][a-z0-9+.-]*://|/home/|[a-z]+-local\Z|AAAA[a-z0-9+/]{2}(?:NzaC1|VjZHNhL|NrL)"
    r"|(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[a-z_/]+\Z"
    r"|\$[{(]|(?-i:\$[A-Z_][A-Z0-9_]*\Z)|(?:os\.(?:environ|getenv)|(?:process|deno|import\.meta)\.env)\b",
    re.IGNORECASE,
).match
_IS_A_VARIABLE: Final = re.compile(r"\$?[a-z]+(?:[-_][a-z]+)*", re.IGNORECASE).fullmatch
# Where a key is, and how to sign in with it. A key in base64 can start like a path.
_IS_A_PLACE_OR_A_WAY: Final = re.compile(
    r"(?:~|\.{1,2}|[a-z]:)?[\\/][\w.@\\/-]*|[\w.@\\/-]+\.(?:cer|crt|csv|der|env|jks|json|key|p12|p8|pem|pfx|pub|txt|ya?ml)"
    r"|oauth\d|(?:s?cram-)?(?:md|sha-?)\d+(?:-plus)?|[ehpr]s\d{3}",
    re.IGNORECASE,
).fullmatch
_OF_EVERYBODY: Final = frozenset({"d-FL95Q19q7MQmFpd7hHD0Ty", "ZmssLNjJy2998hD4CTg2ejr2"})  # who logs in with `gcloud`
_PLAIN_HEADERS: Final = frozenset({"accept", "accept-language", "content-type", "user-agent"})
# An option, a package and an image with their versions, and the address of a mail come up in honest texts as well.
_OF_A_PROGRAM: Final = re.compile(
    r"--[a-z][a-z0-9-]*|@[\w.-]+/[\w.-]+(?:@[\w.~^-]+)?|[\w.+-]+@[~^]?[\w-]+(?:\.[\w-]+)+"
    r"|[^\s@#]+[@#][0-9a-f]{40}|[^\s@]+@sha\d+:[0-9a-f]+|sha\d+-[a-z0-9+/]+=*",
    re.IGNORECASE,
).fullmatch
_DIGIT: Final = re.compile(r"\d").search
_LETTER_OR_DIGIT: Final = re.compile(r"[^\W_]").search

# The user and the password, the path and the query. `urlsplit` refuses an address that is only a little wrong.
_ADDRESS: Final = re.compile(
    r"\s*(?:jdbc:)?[a-z][a-z0-9+.-]*://(?:([^/?#]*)@)?[^/?#]*([^?#]*)(?:\?([^#]*))?", re.IGNORECASE
).match
_TOKEN_OF_A_BOT: Final = re.compile(r"/bot(\d+:[\w-]{30,})").search  # as Telegram has it in a path
# As a program for MySQL has one, which starts with the user.
_ADDRESS_OF_A_DATABASE: Final = re.compile(r"[^\s:/@]+:(\S+)@(?:tcp|unix)\(").match
# The names and values behind it may be settings: a query, or what the driver of a database wants to know.
_START_OF_AN_ADDRESS: Final = re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*+://[^\s\"'`?;]*+", re.IGNORECASE)
# A header, a command and JSON are one argument each. An address or a variable in them is one word.
_WORDS: Final = re.compile(
    r"\$\{[^{}]*\}|(?:jdbc:)?[a-z][a-z0-9+.-]*://[^\s\"'`]+|[^\s\"'`{}\[\]()<>,;:=|&]+", re.IGNORECASE
).finditer

# How a value starts behind the name of a setting: with a sign, in the next place of a list, or only behind a blank. In
# XML and in a list of variables, the value has a name of its own.
_BEHIND_A_NAME: Final = re.compile(
    r"(?:[\s\"',\\]{1,16}value)?\\*+[\"'`]?+"
    r"(?:[\])]?+[ \t]*+(?P<sign>=>|:=|[:=])[ \t]*+|(?P<place>\s*+(?:,\s*+|-[ \t]++))|[ \t]++)(?!(?<=[ \t])#)",
    re.IGNORECASE,
).match
# There a `key` has the name of the next one, or of what is in the tag.
_HAS_A_VALUE: Final = re.compile(
    rf"\\*+[\"'`]?+[^\s\"'`<>,;\\]{{1,{_LONGEST_NAME}}}+(?:[\s\"'`,\\]{{1,16}}value\\*+[\"'`]?+\s*+[:=]|[\"']>)",
    re.IGNORECASE,
).match
_TAGS: Final = re.compile(r"<([^<>]++)>\s*+([^\s<>]++)\s*+</").finditer
# The host, the port, the database, the user and the password, as `.pgpass` has them in a line.
_LOGINS_OF_POSTGRES: Final = re.compile(r"^[^\s:]++:(?:\d{4,5}|\*):[^\s:]++:[^\s:]++:(\S++)", re.MULTILINE).finditer
_IN_A_CALL: Final = re.compile(r"\([ \t]?[\"'`]\Z").search
# ``NAME= ./run`` leaves a variable empty: behind such a sign, only a word in quotes or the last one of a line is a value,
# and that not when it is the next variable.
_IS_EMPTY: Final = re.compile(
    r"(?<![ \t])=[ \t]++(?![\"'`])(?:(?:[A-Z_][A-Z0-9_]*+|[a-z_][a-z0-9_-]*+)=(?![=\s]|\Z)|\S++[ \t]++(?![#;\s]|\Z))"
).match
# And ``-e NAME`` gives a program one that is known elsewhere.
_IS_TAKEN_OVER: Final = re.compile(r"(?<!\S)--?[A-Za-z][A-Za-z-]*[ \t]+[A-Z][A-Z0-9_]*\Z").search
_START_OF_A_QUOTE: Final = re.compile(r"(\\*+)[\"'`]").match
# By how many backslashes stand before its quotes: none, or as many as in JSON that is a text of JSON, and so on. A quote
# with more of them is one of its letters. So is one behind which nothing else can stand, since not all write it right.
_QUOTED: Final = {
    signs: re.compile(
        rf"\\{{{signs}}}([\"'`])([^\r\n]{{0,{_LONGEST_SECRET}}}?(?<!\\)(?:\\{{{2 * signs + 2}}})*+)\\{{{signs}}}\1"
        r"(?=[\s,;)\]}#\\]|\Z)"
    ).match
    for signs in (0, 1, 3)
}
_IS_A_NAME: Final = re.compile(r"[\w.-]++").fullmatch
_UP_TO_A_BLANK: Final = re.compile(rf"\S{{1,{_LONGEST_SECRET}}}+").match
_NEXT_SETTING: Final = re.compile(r"(?:[,;&]|(?<!\\)\\++[nrt])[\"'`\\]*+[\w.-]++[\"'`\\]*+[:=]").search
_BEFORE_A_VALUE: Final = "\"'`([{<\\"
_BEHIND_A_VALUE: Final = "\"'`)]}>,;.\\"
_ESCAPE: Final = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|.)")

# How the end of a line is written in a key: as it is, or as JSON, a program and YAML do it. In a program and in a list,
# each line can have its own quotes, with a sign between them.
_LINE_END: Final = r"(?:\s|\\++[nr]?+|[\"'`](?:[\s+,.]|\\++[nr]?+)*+[\"'`])"
_LINES_OF_PUTTY: Final = rf"(?:{_LINE_END}++[A-Za-z0-9+/=]{{1,64}}(?![\w-]))++"
# Before the lines can stand how to open it, or which program made it.
_PRIVATE_KEY: Final = re.compile(
    r"-----BEGIN (?P<kind>[A-Z0-9 ]*)PRIVATE KEY(?: BLOCK)?-----"
    rf"(?:{_LINE_END}*+(?:Proc-Type: 4,ENCRYPTED|DEK-Info: [A-Z0-9-]++,[0-9A-F]++|(?:Version|Comment): [^\\\r\n]*+))*+"
    rf"(?P<lines>(?:[A-Za-z0-9+/=]++|{_LINE_END}++)++)-----END"
    rf"|Private-Lines: \d++(?P<of_putty>{_LINES_OF_PUTTY})"
)
_IS_BETWEEN_LINES: Final = re.compile(_LINE_END).sub
_CHECKSUM: Final = re.compile(r"=[A-Za-z0-9+/]{4}\Z").sub  # of OpenPGP, which some programs leave out
# A certificate or the public half of a key, also as OpenSSH and PuTTY have it, and the name of a server in its hash.
_PUBLIC: Final = re.compile(
    r"-{4,5} ?BEGIN (?![A-Z0-9 ]*PRIVATE)[A-Z0-9 ]++-{4,5}(?:[^-]++|-(?!---))*+-{4,5} ?END [A-Z0-9 ]++-{4,5}"
    rf"|Public-Lines: \d++{_LINES_OF_PUTTY}"
    r"|(?<![\w@.-])(?:ssh|ecdsa|sk)-[\w@.-]++[ \t]++AAAA[A-Za-z0-9+/]++=*+"
    r"|\|1(?:\|[A-Za-z0-9+/]{27}=){2}"
).sub
_FOR_AN_ADDRESS: Final = str.maketrans("-_", "+/")  # in base64 for one there are other signs
# The user and the password in a line with nothing else, as a server for the web keeps them.
_HAS_A_LINE_OF_A_LOGIN: Final = re.compile(r"^[^\s:=]++:(?!//)\S++[ \t]*+$", re.MULTILINE).search


class Whole(str):
    """A secret of which only all its letters are a copy, since a part of it may be no secret."""

    __slots__: ClassVar[tuple[str, ...]] = ()


@final
class OfAnything(Whole):
    """A long value out of a place for anything, which nothing there names as a secret.

    It counts in OpenClaw's own databases, and in a file of the user only when it `looks_like_a_key`.
    """

    __slots__: ClassVar[tuple[str, ...]] = ()


def secrets_in(texts: Iterable[str]) -> Generator[str]:
    """What is a secret in ``texts``, each one once and as soon as it comes: there can be more than there is memory for.

    One that something names as a secret only after it came up as less than that comes once more.
    """
    kinds: dict[str, int] = {}
    for text in filter(_is_secret, chain.from_iterable(_taken_apart(text, {}) for text in texts)):
        kind = isinstance(text, Whole) + isinstance(text, OfAnything)
        if kind < kinds.get(text, 3):
            kinds[text] = kind
            yield text


def _is_secret(text: str) -> bool:
    return (
        SHORTEST_WORD <= len(text) <= _LONGEST_SECRET
        and text.isprintable()  # which also says that it has a form in UTF-8
        and " " not in text
        and "-----" not in text  # as before and behind the lines of a key
        and _IS_NO_SECRET(text) is None
        # The name of one stands where it should be, as in ``"apiKey": "OPENAI_API_KEY"`` or after ``--header token``.
        and not (_IS_A_VARIABLE(text) and (_names_a_secret(text) or _NAMES_BOTH(text)))
        and not (_IS_A_PLACE_OR_A_WAY(text) and not looks_like_a_key(text))
        and text not in _OF_EVERYBODY
    )


def _taken_apart(
    text: str, seen: dict[tuple[type[str], bool, str], bool], *, in_base64: bool = False
) -> Generator[str, None, bool]:
    """``text``, or in place of a document, a private key or a file in base64 what is a secret in it; whether there is one.

    Of a file ``in_base64``, a word that nothing names as a secret has to look like a key. ``seen`` has what was said of
    each text before. A guest can have the same one in a file many times, and in that file as often the next one.
    """
    kind = type(text)
    if (kind, in_base64, text) in seen:
        return seen[kind, in_base64, text]
    found = False
    if text.lstrip().startswith(("{", "[")) and (document := _document(text)) is not None:
        for secret in _document_secrets(document):
            found |= yield from _taken_apart(secret, seen, in_base64=in_base64)
    elif keys := [*_private_keys(text)]:
        yield from keys
        found = True
    elif (inside := _text_in_base64(text)) is not None:
        named = not isinstance(text, OfAnything)
        # A program writes that into a file or into a header, where nothing is left of the letters of base64.
        for secret in _value_secrets(_NAME_FOR_BOTH if named else "", inside):
            found |= yield from _taken_apart(secret, seen, in_base64=True)
        found = found or _may_be_a_login(inside)
        if (named or found) and _PUBLIC("", inside).strip():
            yield (Whole if named else OfAnything)("".join(text.split()))
    else:
        word = kind(text.strip())
        if not (in_base64 and isinstance(word, OfAnything)) or looks_like_a_key(word):
            found = _is_secret(word)
            yield word
    seen[kind, in_base64, text] = found
    return found


def _private_keys(text: str) -> Generator[str]:
    """Each private key without its first line and its last one, which all have, and without the ends of the others."""
    for key in _PRIVATE_KEY.finditer(text):
        lines = _IS_BETWEEN_LINES("", key["lines"] or key["of_putty"])
        # OpenPGP has the public half in it as well, and says what kind of a key it is in the same way as everybody.
        yield Whole(_CHECKSUM("", lines)) if "PGP" in (key["kind"] or "") else lines


def _text_in_base64(text: str) -> str | None:
    """The text that ``text`` has in base64, maybe in lines; None for anything else, like most keys."""
    letters = "".join(text.split()).translate(_FOR_AN_ADDRESS).rstrip("=")
    try:
        return b64decode(letters + "=" * (-len(letters) % 4), validate=True).decode()
    except ValueError:  # it is no base64, or none of a text
        return None


def _is_a_file_in_base64(text: str) -> bool:
    """Whether ``text`` can be one, whatever its name says. Many a short word can be read in that way as well."""
    inside = _text_in_base64(text)
    return inside is not None and len(inside) >= SHORTEST_PIECE


def _may_be_a_login(inside: str) -> bool:
    """Whether a file with this ``inside`` can have a secret that nothing in it names as one."""
    return len(inside.split(maxsplit=1)) == 1 or _HAS_A_LINE_OF_A_LOGIN(inside) is not None


def _names_a_secret(name: str) -> bool:
    name = name[-_LONGEST_NAME:].rstrip(punctuation + whitespace)
    return _IS_NAMED(name, len(name)) is not None and _IS_OF_A_THING(name) is None


def _last_words(name: str) -> tuple[int, int]:
    """Where the last word in ``name`` ends that is for a secret, and the last one that is for something else, or -1."""
    of_a_secret, of_something_else = (
        max((word.end() for word in words(name[-_LONGEST_NAME:])), default=-1)
        for words in (_OF_A_SECRET, _OF_SOMETHING_ELSE)
    )
    return of_a_secret, of_something_else


def _long(name: str, word: str, written: str = "") -> Generator[str]:
    """``word`` when it can be a key, out of a place where anything can be, and as what its ``name`` makes of it.

    The last word of that says what it is: `MODEL_API_KEY_1` has one, and `API_KEY_VERSION` has not. In an address it can
    be ``written`` in another way.
    """
    of_a_secret, of_something_else = _last_words(name)
    if 0 <= of_something_else >= of_a_secret or _OF_A_PROGRAM(word):
        return
    kind = str if of_a_secret >= 0 and looks_like_a_key(word) else OfAnything
    yield from (text for text in (kind(word), OfAnything(written)) if len(text) >= SHORTEST_PIECE)


def _strings(values: Iterable[object]) -> Generator[str]:
    """The texts among ``values`` that a program can get. Any longer one would take twenty times its length in words."""
    return (value for value in values if isinstance(value, str) and len(value) <= _LONGEST_VALUE)


def _value_secrets(name: str, value: str) -> Generator[str]:
    """What may be a secret in a ``value`` with this ``name``: a key, a file of settings, a program or a command."""
    is_named = _names_a_secret(name)
    is_document = value.lstrip().startswith(("{", "[")) and _document(value) is not None
    if is_document or _is_a_file_in_base64(value):
        yield value if is_named else OfAnything(value)  # which is taken apart
        return
    if _PRIVATE_KEY.search(value):
        yield value  # and here only the keys count
    text = _PUBLIC("\n", _PRIVATE_KEY.sub("\n", value))
    if len(value.split(maxsplit=1)) == 1 and not _ADDRESS(value):
        yield from _word_secrets(name, value.strip(), is_named=is_named)
    settings = _START_OF_AN_ADDRESS.sub("\n", text)
    for setting, at in islice(_places_of_values(settings), _MOST_SETTINGS):
        for some in _values_at(settings, at):
            yield from _word_secrets(setting, some, is_named=_names_a_secret(setting))
    for tag in islice(_TAGS(settings), _MOST_SETTINGS):
        if _names_a_secret(tag[1]):
            yield from _word_secrets(tag[1], tag[2], is_named=True)
    for login in islice(_LOGINS_OF_POSTGRES(settings), _MOST_SETTINGS):
        yield from _as_written_and_read(login[1], 1)
    is_of_a_key = "kty" in value
    for before, word in _words(name, text):
        if address := _ADDRESS(word):
            yield from _address_secrets(address)
        elif _is_a_file_in_base64(word):
            yield OfAnything(word)
        elif is_of_a_key and before in _OF_THE_PRIVATE_HALF:
            yield word
        elif not (is_of_a_key and before in _OF_THE_PUBLIC_HALF):
            yield from filter(looks_like_a_key, _long(before, word))


def _word_secrets(name: str, word: str, *, is_named: bool) -> Generator[str]:
    """What may be a secret in the value of a setting that is no address."""
    name = name[-_LONGEST_NAME:]
    names_both = _NAMES_BOTH(name) is not None
    if is_named and (_DIGIT(word) or _IS_OF_NOTHING(name) is None):
        # The password behind a user counts by itself. As a part of both, nobody sees where it starts like many others.
        yield Whole(word) if names_both else _in_one(word)
    elif is_named or _DIGIT(word):
        yield from _long(name, word)
    if address := _ADDRESS_OF_A_DATABASE(word):
        yield word[address.start(1) : address.end(1)]
    elif names_both:
        yield from _login_secrets(word)


def _in_one(value: str) -> str:
    """A ``value`` that is named as a secret. One with settings in it has more to say than that, as for a database."""
    return Whole(value) if _NEXT_SETTING(value) else value


def _words(name: str, text: str) -> Generator[tuple[str, str]]:
    """Each word of ``text`` with the one before it, which can be its name. The first one has that of the text."""
    for found in _WORDS(text):
        word = found[0].strip("\\")
        if _LETTER_OR_DIGIT(word):  # and not what stands before each in a list
            yield name, word
            name = word


def _places_of_values(text: str) -> Generator[tuple[str, int]]:
    """Where a value starts behind the name of a secret: in a config, a program, a command or a list of arguments."""
    for name in _NAMES_IN_A_TEXT(text):
        behind = _BEHIND_A_NAME(text, name.end())
        if behind is None or (name[0].lower() == "key" and _HAS_A_VALUE(text, behind.end())):
            continue
        # A list can have nothing but names. An option names the next place of one, and the first argument of a call can
        # name the second.
        is_a_name = name[0].startswith("-") or (
            "," in (behind["place"] or ",") and _IN_A_CALL(text, max(0, name.start() - 3), name.start()) is not None
        )
        if behind["place"] and not is_a_name:
            continue
        if behind["sign"]:
            has_a_value = _IS_EMPTY(text, behind.start("sign")) is None
        else:
            is_taken_over = _IS_TAKEN_OVER(text, max(0, name.start() - _LONGEST_NAME), name.end())
            has_a_value = not (is_taken_over or text.startswith("-", behind.end()))  # which would be the next option
        if has_a_value:
            yield name[0], behind.end()


def _values_at(text: str, at: int) -> Generator[str]:
    """The value that starts ``at``: up to its quote or a blank, and up to where the next setting seems to start."""
    run = _UP_TO_A_BLANK(text, at)
    if run is None:
        return
    is_all = run.end() == len(text) or text[run.end()].isspace()
    quote = _START_OF_A_QUOTE(text, at)
    signs = len(quote[1]) if quote else 0
    quoted = _QUOTED[signs](text, at) if quote and signs in _QUOTED else None
    if quoted:
        escapes = (signs + 1).bit_length()  # how many times it was written as JSON does it
        yield from _as_written_and_read(quoted[2], escapes)
        if is_all and run.end() > quoted.end() and run[0].endswith(quoted[1]):
            yield from _as_written_and_read(Whole(run[0][signs + 1 : -signs - 1]), escapes)
        return
    end = _NEXT_SETTING(run[0])
    value = _without_signs(run[0][: end.start()] if end else run[0])
    if value and (end or is_all):
        yield from _as_written_and_read(value, 1)
        if end and is_all:  # it can all be one password
            yield from _as_written_and_read(Whole(_without_signs(run[0])), 1)


def _without_signs(value: str) -> str:
    return value.lstrip(_BEFORE_A_VALUE).rstrip(_BEHIND_A_VALUE)


def _as_written_and_read(value: str, escapes: int) -> Generator[str]:
    """``value`` as it is, and as a program reads it that takes a backslash as the start of an escape."""
    yield value
    while escapes and "\\" in value:
        value, escapes = type(value)(_ESCAPE.sub(_letter, value)), escapes - 1
        yield value


def _letter(escape: re.Match[str]) -> str:
    return escape[0][-1] if escape[1] is None else chr(int(escape[1], 16))


def _login_secrets(login: str) -> Generator[str]:
    """The password behind a user, and a key in the place of the user, as many a service wants it."""
    user, _, password = login.partition(":")
    # Docker takes a user and a group in the same way, by their numbers or by a name that both have.
    if not (user.isdecimal() and password.isdecimal()) and user != password:
        yield password
    if looks_like_a_key(user):
        yield user


def _address_secrets(address: re.Match[str], *, of_models: bool = False) -> Generator[str]:
    """What may be a key in an address: the password, a value of the query, or a name that has a digit.

    The last does not count in one ``of_models``, where it can be the name of a model.
    """
    login, path, query = address.groups(default="")
    user, _, password = login.partition(":")
    asked = [(name, value) for name, _, value in (part.partition("=") for part in query.split("&"))]
    for named in (password, *(value for name, value in asked if _names_a_secret(name))):
        yield unquote(named)
        yield Whole(named)  # in which the start that all keys of a kind have does not look like one
    if bot := _TOKEN_OF_A_BOT(path):
        yield path[bot.start(1) : bot.end(1)]
    names = () if of_models else (pair for pair in pairwise(["", user, *path.split("/")]) if _DIGIT(pair[1]))
    for name, value in chain((pair for pair in asked if not _names_a_secret(pair[0])), names):
        yield from _long(name, unquote(value), value)


def _document(text: str | bytes) -> object:
    """The JSON in ``text``; None when there is none, or one that is nested too deep to be a login."""
    try:
        return json_loads_value(text)
    except ValueError, RecursionError:
        return None


def _document_secrets(document: object) -> Generator[str]:
    """What may be a secret in a document that has other things in it as well, whose names say what they are."""
    waiting = [("", document)]
    while waiting:
        name, item = waiting.pop()
        if isinstance(item, str):
            yield from _value_secrets(name, item)
        elif is_str_dict(item):
            private, public = (_OF_THE_PRIVATE_HALF, _OF_THE_PUBLIC_HALF) if "kty" in item else ((), ())
            waiting.extend(
                ("secret" if key in private else key, value)
                for key, value in _with_its_name(item).items()
                if key not in public
            )
        elif is_any_list(item):
            yield from _argument_secrets(_strings(item), name)
            waiting.extend((name, some) for some in item if not isinstance(some, str))


def _with_its_name(item: Mapping[str, object]) -> Mapping[str, object]:
    """``item`` with the value of a variable under the name that stands beside it, as a list of variables has both."""
    names = {name.lower(): name for name in item}
    of_the_name, of_the_value = names.get("name", names.get("key")), names.get("value")
    if of_the_name is None or of_the_value is None:
        return item
    name = item[of_the_name]
    if not isinstance(name, str) or looks_like_a_key(name):
        return item
    others = {key: value for key, value in item.items() if key not in {of_the_name, of_the_value}}
    return {**others, name: item[of_the_value]}


def _named_secrets(document: object) -> Generator[str]:
    """The strings under the names that a login or a server has for a secret, at any depth."""
    waiting = [document]
    while waiting:
        item = waiting.pop()
        if is_str_dict(item):  # not `is_json_object`, which looks at every value below as well
            for name, value in item.items():
                if not isinstance(value, str):
                    waiting.append(value)
                elif _NOT_IN_A_NAME.sub("", name[-_LONGEST_NAME:].lower()) in _NAMES_OF_A_LOGIN:
                    yield from _strings([value])
        elif is_any_list(item):
            waiting.extend(item)


def _variable_secrets(variables: object) -> Generator[str]:
    for name, given in mapping_from_row(variables).items():
        for value in _strings([given]):
            yield from _value_secrets(name, value)
            if not _DIGIT(value):
                yield from _long(name, value)


def _header_secrets(headers: object) -> Generator[str]:
    """What the headers say, each word by itself: the word before a key says what it is for."""
    for name, given in mapping_from_row(headers).items():
        for value in _strings([given]) if name.lower() not in _PLAIN_HEADERS else ():
            words = _PUBLIC(" ", value).split()  # a proxy can send a certificate along
            if len(words) == 2 and _names_a_secret(name):
                yield words[1]
            yield from _value_secrets(name, value)
            yield from chain.from_iterable(_long(name, word) for word in words)


def _with_each_key_in_one(arguments: Iterable[str]) -> Generator[str]:
    """``arguments``, or in place of some that have a line of a key each, all of these lines, also without the last."""
    lines: list[str] = []
    for argument in arguments:
        lines.append(argument)
        if "-----BEGIN" not in lines[0] or "-----END" in argument:
            yield from _strings(["\n".join(lines)])
            lines = []
    if lines:
        yield from _strings(["\n".join(lines)])


def _is_one_value(value: str) -> bool:
    """Whether all of ``value`` belongs to the option before it: a document, or a word that is not the next setting."""
    return value.lstrip().startswith(("{", "[")) or (len(value.split()) == 1 and _NEXT_SETTING(value) is None)


def _argument_secrets(arguments: Iterable[str], name: str = "") -> Generator[str]:
    """What may be a secret in the arguments of a program, or in a list with this ``name``."""
    before = name
    for argument in _with_each_key_in_one(arguments):
        if argument.startswith("--"):  # the one before it has no value, like `--no-auth`
            before = name
        option, _, value = argument.partition("=")
        # Those at the end belong to a key in base64, and behind the name of a secret all of it is one. An address, a
        # document, a command, and a file of a key or of settings can have some as well.
        if not value.strip("=") or _names_a_secret(before) or not (_IS_A_NAME(option) and _is_one_value(value)):
            option, value = before, argument
        yield from _value_secrets(option, value)
        of_a_secret, of_something_else = _last_words(argument)
        names_a_secret = _names_a_secret(argument) and not _IS_TAKEN_OVER(
            f"{before[-_LONGEST_NAME:]} {argument[-_LONGEST_NAME:]}"
        )
        says_something = argument.startswith("-") or names_a_secret or 0 <= of_something_else >= of_a_secret
        # The file of a key starts like an option and ends like the name of a secret, but has more than one word.
        before = argument if says_something and len(argument.split(maxsplit=1)) == 1 else name


def _server_secrets(server: object) -> Generator[str]:
    fields = mapping_from_row(server)
    yield from _header_secrets(fields.get("headers"))
    yield from _variable_secrets(fields.get("env"))
    yield from _named_secrets(fields)
    for address in filter(None, map(_ADDRESS, _strings([fields.get("url")]))):
        yield from _address_secrets(address)
    arguments = fields.get("args")
    if is_any_list(arguments):
        yield from _argument_secrets(_strings(arguments))


def servers_in(config: Mapping[str, object]) -> Mapping[str, object]:
    return mapping_from_row(mapping_from_row(config.get("mcp")).get("servers"))


def config_secrets(config: Mapping[str, object], *, free: bool, source_tool_names: Iterable[str]) -> Generator[str]:
    """What may be a secret of the source company in ``openclaw.json``; for a free transfer also the user's own."""
    servers = servers_in(config)
    for name in source_tool_names:
        yield from _server_secrets(servers.get(name))
    for provider in mapping_from_row(mapping_from_row(config.get("models")).get("providers")).values():
        fields = mapping_from_row(provider)
        yield from _strings([fields.get("apiKey")])
        yield from _header_secrets(fields.get("headers"))
        for address in filter(None, map(_ADDRESS, _strings([fields.get("baseUrl")]))):
            yield from _address_secrets(address, of_models=True)
    env = mapping_from_row(config.get("env"))
    yield from chain(_variable_secrets(env.get("vars")), _variable_secrets(env))
    if free:
        for server in servers.values():
            yield from _server_secrets(server)


def as_text(value: object) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def login_secrets(columns: Sequence[str], row: Sequence[object]) -> Generator[str]:
    """What may be a secret in a row of a login table: a value of the user's store, or in the JSON of a login."""
    for column, value in zip(columns, row, strict=True):
        if not isinstance(value, (str, bytes)):
            continue
        if column == "value":
            yield from _strings([as_text(value)])
        yield from _named_secrets(_document(value))


def file_secrets(name: str, text: bytes, *, free: bool, source_tool_names: Iterable[str]) -> Generator[str]:
    """What may be a secret in a file in which another OpenClaw kept its logins, or in an ``openclaw.json``."""
    document = _document(text)
    if name.startswith("openclaw.json"):
        yield from config_secrets(mapping_from_row(document), free=free, source_tool_names=source_tool_names)
    else:
        yield from _named_secrets(document)
