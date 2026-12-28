import json
import random
from base64 import b64encode
from collections.abc import Callable
from hashlib import sha256
from itertools import batched
from operator import ne
from string import ascii_letters, digits
from uuid import UUID

import pytest

from app.services import guest_secret_spellings as spellings
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.isolated_calls import IsolatedCalls
from guest_config_fakes import another_process
from secret_copy_fakes import KINDS, WRITTEN, WRITTEN_WITH_OTHERS, hidden, make_key, rows

__all__ = ["another_process"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", WRITTEN_WITH_OTHERS)
def test_a_key_is_hidden_in_a_text_that_has_other_letters_between_its_own(kind: str, way: str) -> None:
    # Given a key in several lines, each with something else before it.
    key = make_key(kind)
    text = WRITTEN_WITH_OTHERS[way](key)
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(text.encode()).decode()
    # Then at most two letters in a line are not the right ones: one that is the same by chance, and the one it is for.
    wrong = sum(map(ne, clean, WRITTEN_WITH_OTHERS[way](hidden(key)), strict=True))
    assert wrong <= 2 * (len(rows(key, 24)) - 1)


@pytest.mark.parametrize("first", ["a1B2c3D4e5F6g7H7", "a1B2c7"])
def test_a_letter_beside_a_piece_that_is_the_right_one_by_chance_stays(first: str) -> None:
    # Given a key in two lines of a log, of which the first may be too short to be found first. The time before the
    # second one ends with the letter that comes before that in the key, and the date behind the first one starts with
    # the letter that comes next.
    second = "2x9Y8w7V6u5T4s3R"
    text = "{}\n2026-12-27 10:17\t{}\n"
    # When its copies are hidden.
    clean = SpelledSecrets([first + second]).masked(text.format(first, second).encode())
    # Then all of it is, and the time is still right.
    assert clean.decode() == text.format(hidden(first), hidden(second))


_AS_NUMBERS: dict[str, Callable[[bytes], str]] = {
    "hex": bytes.hex,
    "capitals": lambda key: key.hex(":").upper(),
    "all of it escaped in an address": lambda key: "".join(f"%{byte:02X}" for byte in key),
    "a string of C": lambda key: "".join(f"\\x{byte:02x}" for byte in key),
    "a list of C": lambda key: ", ".join(f"0x{byte:02x}" for byte in key),
}


def _dump(text: str) -> str:
    """What ``xxd`` prints: 16 bytes in a line, each of them in hex, and what they show behind that."""
    lines = enumerate(batched(text.encode(), 16, strict=False))
    return "\n".join(f"{16 * n:08x}: {bytes(line).hex(' ', 2):39}  {bytes(line).decode()}" for n, line in lines)


def test_a_key_is_hidden_in_a_file_of_windows() -> None:
    # Given a key in UTF-16.
    key = make_key()
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(f"$env:API_KEY = '{key}'".encode("utf-16"))
    # Then the file still is in UTF-16.
    assert clean.decode("utf-16") == f"$env:API_KEY = '{hidden(key)}'"


@pytest.mark.parametrize("kind", ["openai", "openrouter", "azure"])
def test_a_large_piece_of_a_key_is_hidden(kind: str) -> None:
    # Given a key of which only the first or the last two thirds are there, and one with a wrong letter.
    key = make_key(kind)
    third = len(key) // 3
    texts = (f"{key[: 2 * third]}...", f"...{key[third:]}", f"{key[:third]}~{key[third + 1 :]}")
    # When its copies are hidden.
    found = [SpelledSecrets([key]).masked(text.encode()).decode() for text in texts]
    # Then those are hidden as well.
    assert found == [hidden(text) for text in texts]


@pytest.mark.parametrize(("length", "least"), [(96, 16), (256, 32)])
def test_a_piece_of_a_key_is_a_copy_when_it_is_long_enough(length: int, least: int) -> None:
    # Given a key, and two pieces of it, of which one is a letter shorter than what counts.
    key = "".join(random.Random(length).choices(ascii_letters + digits, k=length))
    pieces = [f"({key[40 : 40 + size]})".encode() for size in (least - 1, least)]
    # When the engine looks for copies.
    found = [SpelledSecrets([key]).shown(piece) for piece in pieces]
    # Then it finds the other one, and of a long key it takes twice as much, since that can have more in it than a key.
    assert found == [False, True]


@pytest.mark.parametrize(
    ("text", "is_one"),
    [("abcd12efgh34ijkl", True), ("abcde12fghijk345", False), ("abcd12ef", False)],
)
def test_a_key_changes_between_letters_and_numbers_more_often_than_a_name(text: str, is_one: bool) -> None:
    # Given what a guest names as a secret, and a text that says nothing of one.
    # When the engine looks for copies in that.
    found = SpelledSecrets(of_guest=[text]).shown(f"It is {text}.".encode())
    # Then it finds only what can be no name.
    assert found is is_one


def test_another_long_token_of_the_same_account_stays() -> None:
    # Given two tokens that start with the same account, and with what it may do.
    source = random.Random(3)
    account, ours, theirs = ("".join(source.choices(ascii_letters + digits, k=size)) for size in (150, 500, 500))
    secrets = SpelledSecrets([f"0.{account}{ours}"])
    # When the copies of one are hidden.
    found = [secrets.masked(f"0.{account}{rest}".encode()).decode() for rest in (ours, theirs)]
    # Then the other one is as it was.
    assert found[0].endswith(hidden(ours)[50:])
    assert found[1] == f"0.{account}{theirs}"


@pytest.mark.parametrize("kind", KINDS)
def test_another_key_of_the_same_vendor_stays(kind: str) -> None:
    # Given a key, and another one of the same vendor in every way to write it.
    known, other = make_key(kind), make_key(kind, 1)
    ways = [way(other) for way in (*WRITTEN.values(), *WRITTEN_WITH_OTHERS.values(), _dump)]
    ways += [way(other.encode()) for way in _AS_NUMBERS.values()]
    ways += [b64encode(f"{before}{other}".encode()).decode() for before in ("", "b:", "bob:")]
    text = "\n".join([*ways, json.dumps([*other.encode()])]).encode()
    # When the copies of the first one are hidden.
    clean = SpelledSecrets([known]).masked(text)
    # Then there is none.
    assert clean is text


def test_the_key_for_the_browser_stays_when_the_one_for_the_server_is_a_secret() -> None:
    # Given the two keys of one account, which start with its name.
    account = make_key("mistral")[:16]
    ours, theirs = (
        f"{kind}_live_51{account}{make_key(number=number)[8:98]}" for number, kind in enumerate(("sk", "pk"))
    )
    # When the copies of the first one are hidden.
    text = f"STRIPE_SECRET_KEY={ours}\nSTRIPE_PUBLIC_KEY={theirs}\n"
    clean = SpelledSecrets([ours]).masked(text.encode())
    # Then only that one is.
    assert clean.decode() == f"STRIPE_SECRET_KEY={hidden(ours)}\nSTRIPE_PUBLIC_KEY={theirs}\n"


def test_what_only_looks_like_a_key_stays() -> None:
    # Given keys of all vendors, and a text full of hashes, numbers, names and pictures.
    source = random.Random(5)
    words = [
        "createdAtTimestamp",
        "sk-proj-",
        "gpt-4o-mini-2024-07-18",
        "xoxb-123456789012-3456789012345-",
        "meta-llama/Llama-3.3-70B",
    ]
    words += [sha256(source.randbytes(8)).hexdigest() for _ in range(500)]
    words += [str(UUID(bytes=source.randbytes(16))) for _ in range(500)]
    words += [str(source.randrange(10**12)) for _ in range(2_000)]
    words += [b64encode(source.randbytes(3_000)).decode() for _ in range(50)]
    text = " ".join(words).encode()
    # When the copies of the keys are hidden.
    clean = SpelledSecrets(make_key(kind) for kind in KINDS).masked(text)
    # Then there is none.
    assert clean is text


def test_a_text_that_is_hidden_has_no_copy() -> None:
    # Given a text with copies of all kinds.
    secrets = SpelledSecrets([make_key(kind) for kind in KINDS], of_guest=["hunter2", "s3cr3t!Pw9"])
    ways = [way(make_key(kind)) for kind in KINDS for way in (*WRITTEN.values(), *WRITTEN_WITH_OTHERS.values(), _dump)]
    text = "\n".join([*ways, "password: hunter2", "s3cr3t!Pw9"]).encode()
    # When its copies are hidden.
    clean = secrets.masked(text)
    # Then nobody finds one in it any more.
    assert secrets.shown(text)
    assert not secrets.shown(clean)
    assert secrets.masked(clean) is clean


def test_a_copy_that_goes_on_behind_another_one_is_not_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given two keys in two pieces each, where the second key starts between those of the first one.
    monkeypatch.setattr(spellings, "_AT_ONCE", 1_000)
    monkeypatch.setattr(spellings, "_READ_AGAIN", 100)
    monkeypatch.setattr(spellings, "_LONGEST_COPY", 500)
    one, other = (make_key("mistral", number) for number in range(2))
    secrets, text = SpelledSecrets([one, other]), " ".join((one[:20], other[:20], one[20:], other[20:]))
    for before in range(920, 1_010):
        # When the end of a part comes anywhere in them.
        whole = f"{'.' * before}{text}{'.' * 400}".encode()
        pairs = [*secrets.in_windows(map(bytes, batched(whole, 100, strict=False)))]
        # Then nothing of either is left, though the end of the first one is too short to be found alone.
        assert len(pairs) > 1
        assert b"".join(clean for _, clean in pairs).decode() == f"{'.' * before}{hidden(text)}{'.' * 400}"


def test_a_long_text_without_a_copy_stays_the_same_object(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a text of many parts.
    monkeypatch.setattr(spellings, "_AT_ONCE", 3_000)
    secrets, text = SpelledSecrets([make_key()]), b"no key " * 5_000
    # When its copies are hidden.
    clean = secrets.masked(text)
    # Then nobody has to compare the two.
    assert clean is text
    assert all(part is clean for part, clean in secrets.in_windows([text]))
    assert not secrets.shown(text)


def test_a_secret_in_another_one_does_not_leave_the_rest_of_it() -> None:
    # Given a key, and an address of which it is a part.
    key, other = make_key(), make_key("azure")
    # When the copies of both are hidden, whichever was named first.
    text = f"{other}.{key}".encode()
    found = {SpelledSecrets(secrets).masked(text) for secrets in ([key, text.decode()], [text.decode(), key])}
    # Then all of the longer one is.
    assert found == {hidden(text.decode()).encode()}


@pytest.mark.parametrize("length", [16, 20, 31])
def test_a_key_that_is_also_a_part_of_a_longer_secret_is_hidden_by_itself(length: int) -> None:
    # Given a password, and the address of a database with that password in it.
    key = make_key("mistral")[:length]
    other = f"Server=db-1.example.com;Database=northwind;Uid=app;Pwd={key};Trust=True;Timeout=30;App=reports;".ljust(
        140, "x"
    )
    text = f"SQL_LOGIN={key}\nSQL_CONNECTION={other}\n"
    # When the copies of both are hidden, whichever was named first.
    found = {SpelledSecrets(secrets).masked(text.encode()).decode() for secrets in ([key, other], [other, key])}
    # Then the one that stands alone is, too.
    assert found == {f"SQL_LOGIN={hidden(key)}\nSQL_CONNECTION={hidden(other)}\n"}


def _find(secret: str) -> bytes:
    text = f"password: {secret[1:]}\npassword: {secret}\n"  # the first one is almost a copy
    return SpelledSecrets(of_guest=[secret]).masked(text.encode())


@pytest.mark.parametrize("secret", ["Ab" * 250])
def test_a_secret_that_a_guest_made_up_holds_nobody_up(another_process: IsolatedCalls, secret: str) -> None:
    # Given a long word on which a careless search tries every way to split it.
    # When its copies are hidden.
    clean = another_process.call(10, _find, secret)
    # Then that ends, and the copy is found.
    assert clean.decode().splitlines()[1] == f"password: {hidden(secret)}"
