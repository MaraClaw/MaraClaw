"""Keys as vendors make them, and the ways in which one is written down somewhere else."""

import json
import random
import re
from base64 import b64encode, urlsafe_b64encode
from collections.abc import Callable, Mapping
from html import escape
from itertools import pairwise
from string import ascii_letters, ascii_lowercase, digits
from typing import Final
from urllib.parse import quote

_ANY: Final = ascii_letters + digits
_HEX: Final = "0123456789abcdef"


def _pick(source: random.Random, letters: str, count: int) -> str:
    return "".join(source.choices(letters, k=count))


def _token(source: random.Random) -> str:
    """A signed one. Before its signature it says of the project what every other one of it says."""
    says = b'{"alg":"HS256","typ":"JWT"}', b'{"iss":"supabase","ref":"project","role":"service_role"}'
    return ".".join(urlsafe_b64encode(part).decode().rstrip("=") for part in (*says, source.randbytes(32)))


def _password(source: random.Random) -> str:
    """One with a sign after every third letter, as a program makes it."""
    return "".join(_pick(source, _ANY, 3) + source.choice("$#@!%&*+/=?<") for _ in range(7))


_KINDS: Final[Mapping[str, Callable[[random.Random], str]]] = {
    "openai": lambda source: "sk-proj-" + _pick(source, _ANY + "-_", 120),
    "openrouter": lambda source: "sk-or-v1-" + _pick(source, _HEX, 64),
    "deepseek": lambda source: "sk-" + _pick(source, _HEX, 32),
    "mistral": lambda source: _pick(source, ascii_lowercase + digits, 32),
    "azure": lambda source: b64encode(source.randbytes(64)).decode(),
    "slack": lambda source: "xoxb-123456789012-3456789012345-" + _pick(source, _ANY, 24),
    "telegram": lambda source: _pick(source, "123456789", 10) + ":AA" + _pick(source, _ANY + "-_", 33),
    "uuid": lambda source: "-".join(_pick(source, _HEX, count) for count in (8, 4, 4, 4, 12)),
    "token": _token,
    "password": _password,
}
KINDS: Final = tuple(_KINDS)


def make_key(kind: str = "openai", number: int = 0) -> str:
    """The same key at each call, and another one of the same kind for another ``number``."""
    return _KINDS[kind](random.Random(f"{kind} {number}"))


def hidden(secret: str) -> str:
    """What stands there once the letters of ``secret`` are hidden; a part of it that is a number stays one."""
    return re.sub("[0-9A-Za-z]+", lambda part: ("1" if part[0].isdigit() else "x") * len(part[0]), secret)


def rows(text: str, length: int) -> list[str]:
    """``text`` in lines of about this length, of which none is much shorter than the others."""
    count = max(2, round(len(text) / length))
    return [text[first:last] for first, last in pairwise(len(text) * n // count for n in range(count + 1))]


def _in_an_address(key: str) -> str:
    return f"https://example.com/v1?key={quote(key, safe='')}&next=1"


def _without_signs(key: str) -> str:
    return "".join(sign if sign.isalnum() else f"\\u{ord(sign):04x}" for sign in key)


# The letters of the key are still there in each of these, with only signs between them.
WRITTEN: Final[Mapping[str, Callable[[str], str]]] = {
    "as it is": str,
    "a variable": lambda key: f"PORT=1\nexport API_KEY={key}\nNEXT=2\n",
    "JSON": lambda key: json.dumps({"key": key, "next": 1}),
    "JSON in JSON in JSON": lambda key: json.dumps(json.dumps(json.dumps({"key": key}))),
    "JSON with other escapes": lambda key: json.dumps(key).replace("/", r"\/").replace("<", r"\u003c"),
    "JSON without a sign": lambda key: f'"{_without_signs(key)}"',
    "an address": _in_an_address,
    "an address in small letters": lambda key: re.sub("%..", lambda sign: sign[0].lower(), _in_an_address(key)),
    "lines": lambda key: "\n".join(rows(key, 30)),
    "lines in JSON": lambda key: json.dumps("\n".join(rows(key, 30))),
    "lines of a comment": lambda key: "\n".join(f"    # {row}" for row in rows(key, 30)),
    "lines of a table": lambda key: "\n".join(f"│ {row:30} │" for row in rows(key, 24)),
    "a line that goes on": lambda key: "\\\n".join(rows(key, 24)),
    "two strings": lambda key: 'key = "' + '" + "'.join(rows(key, len(key) // 2)) + '"',
    "a list": lambda key: json.dumps(rows(key, 24)),
    "a blank after each letter": " ".join,
    "groups": lambda key: " ".join(rows(key, 5)),
}
# In these there are other letters between them, one of which can be the next one of the key by chance.
WRITTEN_WITH_OTHERS: Final[Mapping[str, Callable[[str], str]]] = {
    "HTML": lambda key: f"<td>{escape(key)}</td>",
    "lines with numbers": lambda key: "\n".join(f"{n:6}\t{row}" for n, row in enumerate(rows(key, 24), 1)),
    "lines of a log": lambda key: "\n".join(f"2026-12-27T10:11:12.000Z INFO [gateway] {row}" for row in rows(key, 24)),
    "two variables": lambda key: "\n".join(f'const part{n} = "{row}";' for n, row in enumerate(rows(key, 24))),
    "colors of a terminal": lambda key: json.dumps("\x1b[32m" + "\x1b[0m\x1b[1m".join(rows(key, 24))),
}
