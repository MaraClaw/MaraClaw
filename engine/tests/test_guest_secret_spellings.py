import json
import pickle
import random
from base64 import b64decode, b64encode, encodebytes, urlsafe_b64encode
from collections.abc import Callable
from hashlib import sha256
from itertools import batched
from operator import ne
from string import ascii_letters, digits
from urllib.parse import quote
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, generate_private_key
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from cryptography.hazmat.primitives.serialization.pkcs12 import serialize_key_and_certificates

from app.services import guest_secret_spellings as spellings
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.isolated_calls import IsolatedCalls
from guest_config_fakes import another_process
from secret_copy_fakes import KINDS, NAMED, NOT_NAMED, WRITTEN, WRITTEN_WITH_OTHERS, hidden, make_key, rows

__all__ = ["another_process"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", WRITTEN)
def test_a_key_is_hidden_in_every_way_to_write_it(kind: str, way: str) -> None:
    # Given a key of the company in the middle of another text.
    key = make_key(kind)
    text = f"Before it.\n{WRITTEN[way](key)}\nAnd behind it."
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(text.encode())
    # Then other letters stand in place of its own, and nothing else has changed.
    assert clean.decode() == f"Before it.\n{WRITTEN[way](hidden(key))}\nAnd behind it."


@pytest.mark.parametrize("sign", ["%2F", "%2f"])
def test_a_key_full_of_signs_is_hidden_in_an_address(sign: str) -> None:
    # Given a key with a slash after every third letter, for which an address has two more letters in either size.
    key = "/".join(rows(make_key("mistral"), 3))
    text = f"https://example.com/?key={key.replace('/', sign)}&next=1"
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(text.encode())
    # Then it still is an address of the same length.
    assert clean.decode() == f"https://example.com/?key={hidden(key).replace('/', sign)}&next=1"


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


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("before", ["", "b:", "bob:", '{"auth":"'])
@pytest.mark.parametrize(
    "encode", [b64encode, urlsafe_b64encode, encodebytes, lambda text: json.dumps(encodebytes(text).decode()).encode()]
)
def test_a_key_is_hidden_in_base64(kind: str, before: str, encode: Callable[[bytes], bytes]) -> None:
    # Given a key that was encoded together with what stands before it and behind it.
    key = make_key(kind)
    encoded = encode(f'{before}{key}"}}'.encode())
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(encoded)
    # Then it still can be decoded, and what comes out is the hidden key; the letters of base64 at its two ends belong
    # to the text beside it as well, so they stay.
    assert len(clean) == len(encoded)
    text = b64decode(
        clean.replace(rb"\n", b"").strip(b'"'), altchars=b"-_" if encode is urlsafe_b64encode else None
    ).decode()
    assert text.startswith(before)
    assert text.endswith('"}')
    found = text.removeprefix(before).removesuffix('"}')
    assert found[1:-1] == hidden(key)[1:-1]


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


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", _AS_NUMBERS)
def test_a_key_is_hidden_in_hex(kind: str, way: str) -> None:
    # Given a key of which somebody printed the bytes.
    key = make_key(kind)
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(_AS_NUMBERS[way](key.encode()).encode())
    # Then they are the bytes of the hidden key.
    assert clean.decode() == _AS_NUMBERS[way](hidden(key).encode())


def _dump(text: str) -> str:
    """What ``xxd`` prints: 16 bytes in a line, each of them in hex, and what they show behind that."""
    lines = enumerate(batched(text.encode(), 16, strict=False))
    return "\n".join(f"{16 * n:08x}: {bytes(line).hex(' ', 2):39}  {bytes(line).decode()}" for n, line in lines)


@pytest.mark.parametrize("kind", KINDS)
def test_a_key_is_hidden_in_a_dump(kind: str) -> None:
    # Given a file with a key, as a program prints its bytes, of which there are at least four in the last line.
    key = make_key(kind)
    key = key[: len(key) - len(key) % 16 + 10]
    # When its copies are hidden.
    clean = SpelledSecrets([key]).masked(_dump(f"KEY={key}").encode()).decode()
    # Then it is hidden in both columns, but for a letter at the ends of a line that is the right one by chance.
    expected = _dump(f"KEY={hidden(key)}")
    wrong = sum(map(ne, clean, expected, strict=True))
    assert wrong <= 2 * len(expected.splitlines())


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("indent", [None, 2])
def test_a_key_is_hidden_in_a_list_of_its_bytes(kind: str, indent: int | None) -> None:
    # Given a key as JavaScript writes a buffer in JSON.
    key = make_key(kind).encode()
    text = json.dumps({"type": "Buffer", "data": [*key]}, indent=indent)
    # When its copies are hidden.
    clean = SpelledSecrets([key.decode()]).masked(text.encode())
    # Then the list has other numbers of the same length in place of its letters.
    assert len(clean) == len(text)
    found = json.loads(clean)["data"]
    assert all(new == old if not chr(old).isalnum() else new in {88, 111} for new, old in zip(found, key, strict=True))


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
    [("abcd12efgh34ijkl", True), ("abcde12fghijk345", False), ("abc1def2", True), ("abcd12ef", False)],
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


def test_another_private_key_of_the_same_kind_stays() -> None:
    # Given two private keys, which start in the same way and have the same exponent in the middle.
    ours, theirs = (
        generate_private_key(65537, 2048).private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
        for _ in range(2)
    )
    secrets = SpelledSecrets([b64encode(ours).decode()])
    # When the copies of one are hidden in a file that has both.
    files = encodebytes(ours), encodebytes(theirs)
    found = [secrets.masked(file) for file in files]
    # Then only that one is.
    assert found[0] != files[0]
    assert found[1] is files[1]


def _pem(der: bytes) -> str:
    return encodebytes(der).decode()


type _PrivateKey = RSAPrivateKey | EllipticCurvePrivateKey | Ed25519PrivateKey


_MAKE_PRIVATE: dict[str, Callable[[], _PrivateKey]] = {
    "rsa": lambda: generate_private_key(65537, 2048),
    "ec": lambda: ec.generate_private_key(ec.SECP256R1()),
    "ec384": lambda: ec.generate_private_key(ec.SECP384R1()),
    "ec521": lambda: ec.generate_private_key(ec.SECP521R1()),
    "ed25519": Ed25519PrivateKey.generate,
}


@pytest.mark.parametrize(
    "private_format", [PrivateFormat.PKCS8, PrivateFormat.TraditionalOpenSSL, PrivateFormat.OpenSSH]
)
@pytest.mark.parametrize("kind", _MAKE_PRIVATE)
def test_the_public_half_of_a_private_key_stays(kind: str, private_format: PrivateFormat) -> None:
    # Given a private key, whose file has its public half in it.
    key = _MAKE_PRIVATE[kind]()
    if private_format is PrivateFormat.OpenSSH:
        lines = key.private_bytes(Encoding.PEM, private_format, NoEncryption()).decode().splitlines()[1:-1]
        ours = b64decode("".join(lines))
    elif kind == "ed25519" and private_format is PrivateFormat.TraditionalOpenSSL:
        pytest.skip("there is no such format")
    else:
        ours = key.private_bytes(Encoding.DER, private_format, NoEncryption())
    secrets = SpelledSecrets([b64encode(ours).decode()])
    # When its copies are hidden in its own file, and in those that anybody may have.
    public = key.public_key()
    info = public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    texts = [public.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode() + " bob@example.com\n"]
    texts += [_pem(b"-" * before + info + b"-" * 9) for before in range(3)]
    found = [secrets.masked(text.encode()).decode() for text in (*texts, _pem(ours))]
    # Then only the private key is hidden.
    assert found[:-1] == texts
    assert found[-1] != _pem(ours)
    # And also where only the lines are left that no public half has.
    seed = _pem(ours)[-200:] if kind == "rsa" else _pem(ours)
    assert secrets.shown(seed.encode())


@pytest.mark.parametrize("private_format", [PrivateFormat.PKCS8, PrivateFormat.TraditionalOpenSSL])
@pytest.mark.parametrize("kind", ["rsa", "ec", "ec384", "ec521"])
def test_a_private_key_with_other_signs_at_its_end_is_the_same_one(kind: str, private_format: PrivateFormat) -> None:
    # Given two private keys of a kind, of which one is a secret, as it is left where a sign ends a word, or with too many.
    ours, theirs = (
        b64encode(_MAKE_PRIVATE[kind]().private_bytes(Encoding.DER, private_format, NoEncryption())).decode()
        for _ in range(2)
    )
    written = [ours.rstrip("=")[: len(ours) - less] for less in range(6)] + [ours + "=" * more for more in range(1, 5)]
    secrets = [SpelledSecrets(of_guest=[key]) for key in written]
    # When its copies are hidden in both.
    clean = [[some.masked(key.encode()).decode() for key in (theirs, ours)] for some in secrets]
    # Then the other one stays, and what is left of the first one is no key any more.
    assert [some[0] for some in clean] == [theirs] * len(secrets)
    assert not [some[1] for some in clean if some[1][-300:-10] == ours[-300:-10]]


@pytest.mark.parametrize("private_format", [PrivateFormat.PKCS8, PrivateFormat.OpenSSH])
@pytest.mark.parametrize("kind", _MAKE_PRIVATE)
def test_a_private_key_that_ends_anywhere_leaves_those_of_others_as_they_are(
    kind: str, private_format: PrivateFormat
) -> None:
    # Given two private keys of a kind, and as a secret only the start of the first one.
    ours, theirs = (
        "".join(
            _MAKE_PRIVATE[kind]()
            .private_bytes(Encoding.PEM, private_format, NoEncryption())
            .decode()
            .splitlines()[1:-1]
        )
        for _ in range(2)
    )
    # When the engine looks for copies of that in the second one, wherever the first one ends.
    sizes = range(40, len(ours), 1 + len(ours) // 400)
    clean = {SpelledSecrets(of_guest=[ours[:size]]).masked(theirs.encode()) for size in sizes}
    # Then there is none.
    assert clean == {theirs.encode()}


def _letters_of(file: bytes, part: int) -> bytes:
    """The letters in base64 that stand for nothing but a number in a ``file``."""
    number = part.to_bytes((part.bit_length() + 7) // 8)
    at = file.index(number)
    return b64encode(file)[-(-4 * at // 3) : 4 * (at + len(number)) // 3]


@pytest.mark.parametrize("private_format", [PrivateFormat.PKCS8, PrivateFormat.TraditionalOpenSSL])
def test_each_secret_number_of_a_private_key_is_a_copy_by_itself(private_format: PrivateFormat) -> None:
    # Given a private key with six numbers that its public half has not.
    key = generate_private_key(65537, 2048)
    ours, numbers = key.private_bytes(Encoding.DER, private_format, NoEncryption()), key.private_numbers()
    secrets = SpelledSecrets(of_guest=[b64encode(ours).decode()])
    # When the engine looks for copies where each of its numbers stands alone.
    own = numbers.d, numbers.p, numbers.q, numbers.dmp1, numbers.dmq1, numbers.iqmp
    found = [secrets.shown(_letters_of(ours, number)) for number in (*own, numbers.public_numbers.n)]
    # Then each is one but for that of the public half.
    assert found == [*[True] * len(own), False]


@pytest.mark.parametrize(
    "public",
    [
        lambda key: key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo),
        lambda key: _der(
            0x30, _der(0x30, _der(0xA0, _der(2, b"\2")), _der(4, _der(4, b"of all of a kind"))), _der(3, b"\0")
        ),
    ],
    ids=["a public key", "a certificate"],
)
def test_what_has_no_private_half_is_no_secret(public: Callable[[RSAPrivateKey], bytes]) -> None:
    # Given a public key or a certificate that a guest names as a secret, and one that starts in the same way.
    ours, theirs = (b64encode(public(generate_private_key(65537, 2048))).decode() for _ in range(2))
    secrets = SpelledSecrets(of_guest=[ours])
    # When its copies are hidden in both.
    clean = [secrets.masked(text.encode()).decode() for text in (ours, theirs)]
    # Then there is none.
    assert clean == [ours, theirs]


def _with_a_password(key: _PrivateKey, file: str) -> str:
    """The lines of a file with this key, as OpenSSL or OpenSSH writes one, or a browser that gives out a login."""
    password = BestAvailableEncryption(b"a password")
    if file == "p12":
        return _pem(serialize_key_and_certificates(b"a login", key, None, None, password))
    file_format = PrivateFormat.OpenSSH if file == "ssh" else PrivateFormat.PKCS8
    return "\n".join(key.private_bytes(Encoding.PEM, file_format, password).decode().splitlines()[1:-1]) + "\n"


@pytest.mark.parametrize("file", ["pem", "ssh", "p12"])
@pytest.mark.parametrize("kind", _MAKE_PRIVATE)
def test_only_what_is_encrypted_counts_in_a_private_key_with_a_password(kind: str, file: str) -> None:
    # Given two private keys with a password, whose files say in the same way how to open them, and the public half of
    # the first one.
    keys = [_MAKE_PRIVATE[kind]() for _ in range(2)]
    ours, theirs = (_with_a_password(key, file) for key in keys)
    public = keys[0].public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode() + " bob@example.com\n"
    # When the copies of the first one are hidden.
    secrets = SpelledSecrets([ours.replace("\n", "")])
    clean = [secrets.masked(text.encode()).decode() for text in (ours, theirs, public)]
    # Then only that one is.
    assert clean[1:] == [theirs, public]
    changed = sum(map(ne, clean[0], ours, strict=True))
    assert changed > len(ours) / 4
    # And nobody finds anything of it any more.
    assert not secrets.shown(clean[0].encode())


@pytest.mark.parametrize("file", ["pem", "ssh", "p12"])
def test_a_piece_of_what_is_encrypted_in_a_private_key_is_a_copy(file: str) -> None:
    # Given a private key with a password, whose file is encrypted for the most part.
    ours = _with_a_password(_MAKE_PRIVATE["rsa"](), file).replace("\n", "")
    # When the engine looks for copies in a piece out of the middle.
    middle = len(ours) // 2
    found = SpelledSecrets(of_guest=[ours]).shown(ours[middle : middle + 40].encode())
    # Then it is one.
    assert found


def _der(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = [len(body)] if len(body) < 128 else [0x82, *len(body).to_bytes(2)]
    return bytes([tag, *size]) + body


def _on_a_curve_without_a_name(number: int, *, pkcs8: bool) -> bytes:
    """A private key as the OpenSSL of a Mac writes it: with all the numbers of its curve, which others have as well."""
    of_the_curve, own = random.Random("a curve"), random.Random(number)
    prime, one, other, point, order = (of_the_curve.randbytes(66) for _ in range(5))
    curve = _der(
        0x30,
        _der(2, b"\1"),
        _der(0x30, _der(6, bytes.fromhex("2a8648ce3d0101")), _der(2, prime)),
        _der(0x30, _der(4, one), _der(4, other)),
        _der(4, b"\4", point),
        _der(2, order),
    )
    key = _der(2, b"\1"), _der(4, own.randbytes(66))
    public = _der(0xA1, _der(3, b"\0\4", own.randbytes(132)))
    if not pkcs8:
        return _der(0x30, *key, _der(0xA0, curve), public)
    kind = _der(0x30, _der(6, bytes.fromhex("2a8648ce3d0201")), curve)
    return _der(0x30, _der(2, b"\0"), kind, _der(4, _der(0x30, *key, public)))


@pytest.mark.parametrize("pkcs8", [False, True])
def test_the_numbers_of_a_curve_do_not_count_in_a_private_key(pkcs8: bool) -> None:
    # Given a private key with the numbers of its curve in it, which the library does not read, and one of a user.
    ours, theirs = (_pem(_on_a_curve_without_a_name(number, pkcs8=pkcs8)) for number in range(2))
    secrets = SpelledSecrets(of_guest=[ours.replace("\n", "")])
    # When the copies of the first one are hidden.
    clean = [secrets.masked(text.encode()).decode() for text in (theirs, ours)]
    # Then the other one stays, and what only the first one has is gone.
    assert clean[0] == theirs
    secret = random.Random(0).randbytes(66)
    assert (secret in b64decode(ours), secret in b64decode(clean[1])) == (True, False)


def _for_openssh(*values: bytes) -> bytes:
    return b"".join(len(value).to_bytes(4) + value for value in values)


def _of_openssh(public: bytes, *private: bytes) -> bytes:
    """The file of a private key without a password, whose public half is in it as well."""
    private_half = bytes(8) + _for_openssh(*private, b"bob@example.com") + bytes(range(1, 8))
    head = b"openssh-key-v1\0" + _for_openssh(b"none", b"none", b"") + b"\0\0\0\1"
    return head + _for_openssh(public, private_half)


def _of_dsa(number: int, file: str) -> tuple[bytes, bytes, bytes]:
    """The file of a private key, the one of its public half, and the number that only the first one has."""
    of_all, own = random.Random("of all"), random.Random(number)
    prime, order, base = (b"\0" + of_all.randbytes(size) for size in (128, 20, 127))
    public, secret = own.randbytes(128), own.randbytes(20)
    if file == "OpenSSH":
        half = b"ssh-dss", prime, order, base, public
        return _of_openssh(_for_openssh(*half), *half, secret), _for_openssh(*half), secret
    kind = _der(
        0x30, _der(6, bytes.fromhex("2a8648ce380401")), _der(0x30, _der(2, prime), _der(2, order), _der(2, base))
    )
    ours = (
        _der(0x30, _der(2, b"\0"), kind, _der(4, _der(2, secret)))
        if file == "PKCS 8"
        else _der(0x30, *(_der(2, value) for value in (b"\0", prime, order, base, public, secret)))
    )
    return ours, _der(0x30, kind, _der(3, b"\0", _der(2, public))), secret


@pytest.mark.parametrize("file", ["PKCS 8", "OpenSSL", "OpenSSH"])
def test_only_one_number_counts_in_a_private_key_of_dsa(file: str) -> None:
    # Given two private keys with numbers that they have in common, as nobody makes them any more.
    (ours, public, secret), (theirs, _, _) = (_of_dsa(number, file) for number in range(2))
    secrets = SpelledSecrets(of_guest=[b64encode(ours).decode()])
    # When the copies of the first one are hidden in both and in its public half.
    clean = [secrets.masked(_pem(some).encode()).decode() for some in (theirs, public, ours)]
    # Then the first one has changed, and what only that has is gone.
    assert clean[:2] == [_pem(theirs), _pem(public)]
    assert (secret in ours, secret in b64decode(clean[2])) == (True, False)


def test_a_private_key_of_a_kind_that_is_not_known_counts_without_its_name() -> None:
    # Given two private keys of a kind with a long name, as a new one can have it.
    kind = b"ssh-northwind-2026-with-a-long-name@keys.example.com"
    halves = [[random.Random(f"{number} {half}").randbytes(64) for half in range(2)] for number in range(2)]
    ours, theirs = (_of_openssh(_for_openssh(kind, public), kind, public, secret) for public, secret in halves)
    secrets = SpelledSecrets(of_guest=[b64encode(ours).decode()])
    # When the copies of the first one are hidden in both.
    clean = [secrets.masked(_pem(key).encode()).decode() for key in (theirs, ours)]
    # Then the other one stays, and what only the first one has is gone.
    assert clean[0] == _pem(theirs)
    assert (halves[0][1] in ours, halves[0][1] in b64decode(clean[1])) == (True, False)


def test_what_every_private_key_of_a_kind_starts_with_does_not_count() -> None:
    # Given a private key, whose first 22 letters say what kind of one it is.
    der = Ed25519PrivateKey.from_private_bytes(bytes(range(65, 97)))
    key = b64encode(der.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())).decode()
    # When the engine looks for copies in what is left of one.
    found = [SpelledSecrets([key]).shown(key[: 22 + size].encode()) for size in (15, 16)]
    # Then as much of the key itself has to be there as of any other one.
    assert found == [False, True]


def _named_as_another_kind() -> bytes:
    der = Ed25519PrivateKey.generate().private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    return der.replace(b"\x2b\x65\x70", b"\x2b\x65\x71")


def _with_half_a_point() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    lines = key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).splitlines()[1:-1]
    return b64decode(b"".join(lines)).replace(b"\0\0\0\x41\x04", b"\0\0\0\x41\x02")


@pytest.mark.parametrize("make", [_named_as_another_kind, _with_half_a_point])
def test_a_private_key_with_something_wrong_in_it_is_hidden_as_any_other_one(make: Callable[[], bytes]) -> None:
    # Given a key that no library would read, each for a reason of its own.
    text = _pem(make())
    ours = text.replace("\n", "")
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=[ours]).masked(text.encode())
    # Then that works. A 0x in it can be taken for the start of a byte in hex, which is no letter of the key.
    assert sum(map(ne, clean.decode().replace("\n", ""), hidden(ours), strict=True)) <= 2


@pytest.mark.parametrize(
    "secret",
    [
        # Something like the file of a private key: a value with nothing in it at the end, or a size that is too large.
        *(b64encode(bytes.fromhex(der)).decode() for der in ("30020400", "3006040a01020304")),
        b64encode(bytes.fromhex("3084ffffffff0400")).decode(),
        # A signature, which is made of two numbers.
        b64encode(b"".join([b"\x30\x44", *(b"\2\x20" + sha256(b"%d" % n).digest() for n in range(2))])).decode(),
        b64encode(b"openssh-key-v1\0" + b"\xff" * 40).decode(),
    ],
)
def test_a_secret_that_only_looks_like_a_file_stops_nothing(secret: str) -> None:
    # Given a text that a guest names as a secret.
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=[secret]).masked(f"API_KEY={secret}\n".encode())
    # Then that works.
    assert clean.decode() == f"API_KEY={hidden(secret)}\n"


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


def _with_another_letter(key: str, place: int) -> str:
    """``key`` with another letter at that ``place`` among its letters, one that is not like it in base64 either."""
    at = [n for n, sign in enumerate(key) if sign.isalnum()][place]
    other = "Z" if key[at].isdigit() else "01"[ord(key[at]) % 16 == 0]
    return f"{key[:at]}{other}{key[at + 1 :]}"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", WRITTEN)
def test_only_all_the_letters_of_a_whole_are_a_copy(kind: str, way: str) -> None:
    # Given a secret of which others can have a part, and three of these, in which only one letter is another one.
    key = make_key(kind)
    others = [_with_another_letter(key, place) for place in (0, 20, -1)]
    secrets = SpelledSecrets(whole=[key])
    # When its copies are hidden.
    texts = [f"Before it.\n{WRITTEN[way](text)}\nAnd behind it.".encode() for text in (key, *others)]
    clean = [secrets.masked(text) for text in texts]
    # Then the first one is, and the others are not.
    assert clean[0].decode() == f"Before it.\n{WRITTEN[way](hidden(key))}\nAnd behind it."
    assert all(one is other for one, other in zip(clean[1:], texts[1:], strict=True))


def test_a_secret_counts_as_what_is_said_of_it_at_best() -> None:
    # Given a key that is a secret in one place, and of which another place only says that all of it is one.
    key = make_key("openrouter")
    text = f"see {key[20:60]}".encode()
    # When the engine looks for a part of it.
    shown = [SpelledSecrets(whole=[key], **of).shown(text) for of in ({"of_company": [key]}, {"of_guest": [key]}, {})]
    # Then that is a copy as soon as one of them says so.
    assert shown == [True, True, False]


def test_a_key_of_the_company_counts_as_one_when_a_guest_has_it_too() -> None:
    # Given a key of words, which would only be a password if a guest had named it.
    key = "northwind-schools-secret"
    # When the engine looks for it in a sentence.
    shown = [SpelledSecrets(keys, of_guest=[key]).shown(f"It is {key}.".encode()) for keys in ([key], [])]
    # Then it is one of the company's all the same.
    assert shown == [True, False]


def test_secrets_that_are_almost_the_same_are_found_each_as_a_whole() -> None:
    # Given many signatures for one store, each with only its end of its own, and one more that is no secret.
    signed = [
        f"sv=2022-11-02&srt=sco&se=2027-01-31&spr=https&sig={make_key('mistral', number)}" for number in range(31)
    ]
    secrets = SpelledSecrets(whole=signed[:30])
    # When their copies are hidden, also in base64.
    clean = [secrets.masked(f"see {text}".encode()).decode() for text in signed]
    in_base64 = [secrets.shown(b64encode(f"see {text}".encode())) for text in signed]
    # Then each of them is, and nothing of the last one.
    assert clean == [*(f"see {hidden(text)}" for text in signed[:30]), f"see {signed[30]}"]
    assert in_base64 == [*[True] * 30, False]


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


@pytest.mark.parametrize("secret", ["hunter2", "Summer2024!", "123456", "a1-b2-c3", "northwind-schools-2024"])
@pytest.mark.parametrize("others", [0, 30])
@pytest.mark.parametrize("text", NAMED)
def test_a_password_that_can_be_a_word_is_hidden_behind_its_name(secret: str, others: int, text: str) -> None:
    # Given a password in a text that says what it is, alone or as one of many.
    before = text.replace("SECRET", secret)
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=[*(f"another-{n}" for n in range(others)), secret]).masked(before.encode())
    # Then this one is.
    assert clean.decode() == text.replace("SECRET", hidden(secret))


@pytest.mark.parametrize("secret", ["hunter2", "northwind-schools-2024"])
@pytest.mark.parametrize("text", NOT_NAMED)
def test_a_password_that_can_be_a_word_stays_where_nothing_says_that_it_is_one(secret: str, text: str) -> None:
    # Given a text in which such a word is only a word, or a part of one.
    before = text.replace("SECRET", secret).encode()
    # When the copies of the password are hidden.
    clean = SpelledSecrets(of_guest=[secret]).masked(before)
    # Then there is none.
    assert clean is before


_SIGNS: dict[str, Callable[[str], str]] = {
    "as it is": str,
    "an address": lambda text: quote(text, safe=""),
    "an address in small letters": lambda text: quote(text, safe="").lower(),
    "JSON": lambda text: json.dumps(text)[1:-1],
    "JSON in JSON": lambda text: json.dumps(json.dumps(text)[1:-1])[1:-1],
    "HTML": lambda text: text.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;"),
    "JSON with other escapes": lambda text: text.replace("&", r"\u0026").replace("<", r"\u003C").replace("/", r"\/"),
}


@pytest.mark.parametrize(
    "secret", ["p@ss/w0rd", 'a"b\\c1&d<2', "mật-khẩu-1", "/p4ss", "<p4&ss", "\\p4ss", "\\\\p4ss", "é4ss"]
)
@pytest.mark.parametrize("way", _SIGNS)
def test_the_signs_of_a_password_can_be_written_in_another_way(secret: str, way: str) -> None:
    # Given a password with signs that JSON, HTML or an address writes in its own way.
    text = f"password: {_SIGNS[way](secret)}\n"
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=[secret]).masked(text.encode())
    # Then its letters are, and the signs stay as they are written.
    assert clean.decode() == f"password: {_SIGNS[way](hidden(secret))}\n"


@pytest.mark.parametrize("secret", ["hunter2", "123456", "s3cr3t!Pw9", "northwind-schools-2024"])
@pytest.mark.parametrize("user", ["a", "ab", "abc"])
def test_a_password_is_hidden_in_the_header_that_has_it_in_base64(secret: str, user: str) -> None:
    # Given a password as a program sends it, with the user before it.
    text = b"Authorization: Basic " + b64encode(f"{user}:{secret}".encode())
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=[secret]).masked(text)
    # Then the header still names the user, and all but the letters that belong to the next one as well is hidden.
    found = b64decode(clean.removeprefix(b"Authorization: Basic ")).decode()
    assert found.startswith(f"{user}:")
    assert found[len(user) + 1 : -1] == hidden(secret)[:-1]


def test_a_password_is_hidden_in_a_manifest_that_has_it_in_base64() -> None:
    # Given a password as Kubernetes keeps it.
    text = f"data:\n  password: {b64encode(b'hunter2').decode()}\n  name: {b64encode(b'hunter3').decode()}\n"
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=["hunter2"]).masked(text.encode())
    # Then it still can be decoded.
    assert clean.decode() == text.replace(b64encode(b"hunter2").decode(), b64encode(b"xxxxxxx").decode())


def test_a_short_key_is_hidden_where_it_is_a_word_of_its_own() -> None:
    # Given a key that is too short to look for its pieces, but is no word.
    text = "It is s3cr3t!Pw9, or as an option -ps3cr3t!Pw9; not as3cr3t!Pw9, s3cr3t!Pw90 or s3cr3t."
    # When its copies are hidden.
    clean = SpelledSecrets(of_guest=["s3cr3t!Pw9"]).masked(text.encode())
    # Then the two that are nothing else are.
    assert clean.decode() == "It is xxxxxx!xxx, or as an option -pxxxxxx!xxx; not as3cr3t!Pw9, s3cr3t!Pw90 or s3cr3t."


def test_a_long_key_of_words_counts_everywhere_only_when_the_company_has_it() -> None:
    # Given a key that is made of words.
    key, text = "northwind-internal-models", b"See northwind-internal-models."
    # When the company says that it is one, and when a guest does.
    found = SpelledSecrets([key]).masked(text), SpelledSecrets(of_guest=[key]).masked(text)
    # Then a guest cannot have a name removed from its texts by that.
    assert found == (b"See xxxxxxxxx-xxxxxxxx-xxxxxx.", text)


@pytest.mark.parametrize("word", ["", "abc", "a-1", "postgres", "Password", "SECRET", "!?&%$#", "111111"])
def test_a_word_that_says_nothing_is_not_looked_for(word: str) -> None:
    # Given what is too short, a single word, or without any letter to hide.
    secrets, text = SpelledSecrets([word], of_guest=[word]), f"password: {word}\n".encode()
    # When its copies are hidden.
    clean = secrets.masked(text)
    # Then there is none, and nobody has to look at any text for it.
    assert clean is text
    assert secrets.shortest > len(text)


def test_the_shortest_text_that_can_have_a_copy_is_known() -> None:
    # Given secrets of several lengths.
    lengths = [
        SpelledSecrets(secrets).shortest for secrets in ([make_key()], [make_key(), "hunter2"], [make_key(), "ab-1"])
    ]
    # Then a shorter text need not be looked at.
    assert lengths == [16, 7, 4]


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


@pytest.mark.parametrize("size", [1, 50, 700, 5_000, 1_000_000])
def test_a_long_text_is_looked_through_in_parts(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    # Given a text of many parts, in which copies lie over the ends of these.
    monkeypatch.setattr(spellings, "_AT_ONCE", 3_000)
    monkeypatch.setattr(spellings, "_READ_AGAIN", 800)
    monkeypatch.setattr(spellings, "_LONGEST_COPY", 1_500)
    source, keys = random.Random(size), [make_key(kind) for kind in KINDS]
    secrets = SpelledSecrets(keys, of_guest=["hunter2", "s3cr3t!Pw9"])
    ways = [*WRITTEN.values()]
    parts, hiding = [], []
    for _ in range(200):
        honest = " ".join(
            source.choices(["no key", "one more word", "and\nthe next line", "{}"], k=source.randrange(1, 60))
        )
        way, key = source.choice(ways), source.choice(keys)
        parts += [honest, "\n", way(key), "\npassword: hunter2 "]
        hiding += [honest, "\n", way(hidden(key)), "\npassword: xxxxxxx "]
    text = "".join(parts).encode()
    # When it comes in pieces.
    pairs = [*secrets.in_windows(text[at : at + size] for at in range(0, len(text), size))]
    # Then its parts are the text, and what is hidden in them is the same as in one look.
    assert b"".join(part for part, _ in pairs) == text
    assert b"".join(clean for _, clean in pairs) == "".join(hiding).encode()
    assert max(len(part) for part, _ in pairs) <= 2 * 3_000 + 800 + 1_500
    assert (secrets.masked(text), secrets.shown(text)) == ("".join(hiding).encode(), True)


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


def test_the_first_secrets_count_when_there_are_too_many(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given room for the letters of three keys as they are, and for one word.
    keys = [make_key(number=number) for number in range(5)]
    monkeypatch.setattr(spellings, "_MOST_LETTERS", 3 * len(keys[0]))
    monkeypatch.setattr(spellings, "_MOST_WORDS", 1)
    # When a guest names more of them than that.
    secrets = SpelledSecrets(keys[:1], of_guest=[*keys[1:], "hunter2", "hunter3"])
    # Then those of the company are looked for, and then the first ones of the guest.
    assert [secrets.shown(key.encode()) for key in keys] == [True, True, True, False, False]
    assert [secrets.shown(f"password: {word}".encode()) for word in ("hunter2", "hunter3")] == [True, False]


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


def test_secrets_go_to_another_process_without_what_is_made_of_them(another_process: IsolatedCalls) -> None:
    # Given secrets that have been looked for.
    secrets = SpelledSecrets([make_key()], of_guest=["hunter2"])
    assert secrets.shown(make_key().encode())
    # When they are sent to another process.
    clean = another_process.call(10, secrets.masked, f"{make_key()} password: hunter2".encode())
    # Then they arrive, and take no longer than they are.
    assert clean == f"{hidden(make_key())} password: xxxxxxx".encode()
    assert len(pickle.dumps(secrets)) < 500


def _find(secret: str) -> bytes:
    text = f"password: {secret[1:]}\npassword: {secret}\n"  # the first one is almost a copy
    return SpelledSecrets(of_guest=[secret]).masked(text.encode())


@pytest.mark.parametrize(
    "secret", ["a" * 495 + "12345", "Ab" * 250, "a-" * 250 + "1", "\\" * 490 + "ab1", "!" * 490 + "ab1"]
)
def test_a_secret_that_a_guest_made_up_holds_nobody_up(another_process: IsolatedCalls, secret: str) -> None:
    # Given a long word on which a careless search tries every way to split it.
    # When its copies are hidden.
    clean = another_process.call(10, _find, secret)
    # Then that ends, and the copy is found.
    assert clean.decode().splitlines()[1] == f"password: {hidden(secret)}"


@pytest.mark.parametrize("secret", ["!abc123", "\\abc123"])
@pytest.mark.parametrize("sign", ["\\", "%5c", "&#92;"])
def test_a_text_that_a_guest_made_up_holds_nobody_up(another_process: IsolatedCalls, secret: str, sign: str) -> None:
    # Given a secret that starts with a sign, and a text full of what can stand before a sign, or for it.
    text = f"{sign * 300_000}x\npassword: {secret}\n".encode()
    # When its copies are hidden.
    clean = another_process.call(10, SpelledSecrets(of_guest=[secret]).masked, text)
    # Then that ends, and the copy is found.
    assert clean == text.replace(secret.encode(), hidden(secret).encode())


@pytest.mark.parametrize("kind", ["Diffie-Hellman", "DSA", "DSA with a long exponent"])
def test_private_keys_that_a_guest_made_up_hold_nobody_up(another_process: IsolatedCalls, kind: str) -> None:
    # Given keys with a prime number that is much too long, and an honest key. To check such a number takes seconds.
    prime, two = ((n).to_bytes(n.bit_length() // 8 + 1) for n in (2**9_941 - 1, 2))
    long = prime if kind.endswith("exponent") else b"\7" * 20
    of_all = _der(0x30, _der(6, bytes.fromhex("2a864886f70d010301")), _der(0x30, _der(2, prime), _der(2, two)))
    ours = [
        b64encode(
            _der(0x30, _der(2, b"\0"), of_all, _der(4, _der(2, bytes([number]))))
            if kind == "Diffie-Hellman"
            else _der(
                0x30, *(_der(2, value) for value in (b"\0", prime, long, two, prime[:-1], long + bytes([number])))
            )
        ).decode()
        for number in range(1, 40)
    ]
    key = make_key("mistral")
    # When the copies of all are hidden.
    clean = another_process.call(10, SpelledSecrets(of_guest=[*ours, key]).masked, key.encode())
    # Then that ends, and the copy of the honest one is found.
    assert clean == hidden(key).encode()


def test_a_very_long_word_is_not_looked_for(another_process: IsolatedCalls) -> None:
    # Given one that is longer than any password.
    secret = "a" * 8_000 + "12345"
    # When its copies are hidden.
    clean = another_process.call(10, _find, secret)
    # Then that ends at once.
    assert clean.decode() == f"password: {secret[1:]}\npassword: {secret}\n"


_REPEATED: dict[str, tuple[Callable[[], list[str]], Callable[[], bytes]]] = {
    "a few letters": (lambda: ["a1B2" * 1_000 + "z9"], lambda: b"a1B2" * 250_000),
    "a long one, but for its end": (
        lambda: [make_key("azure") * 40],
        lambda: (make_key("azure") * 40)[:-3].encode() * 300,
    ),
    "the start of many": (
        lambda: [f"{'a1B2c3D4' * 100}{make_key(number=number)}" for number in range(40)],
        lambda: b"a1B2c3D4" * 125_000,
    ),
}


def _hide_wholes(secrets: list[str], text: bytes) -> bool:
    return SpelledSecrets(whole=secrets).masked(text) == text


@pytest.mark.parametrize("case", _REPEATED)
def test_a_whole_that_starts_again_and_again_holds_nobody_up(another_process: IsolatedCalls, case: str) -> None:
    # Given a secret of a guest that repeats itself, and a long text in which it starts at each place, and never ends.
    make_secrets, make_text = _REPEATED[case]
    secrets, text = make_secrets(), make_text()
    # When its copies are hidden, in another process.
    is_the_same = another_process.call(20, _hide_wholes, secrets, text)
    # Then that ends, and there was none.
    assert is_the_same is True
