"""Which copies of a secret `SecretCopies` finds in a value of OpenClaw's databases, and what it puts in their place."""

from base64 import b64encode
from compression import zstd

import pytest

from app.services.guest_secret_copies import MARKER, SecretCopies
from secret_copy_fakes import KINDS, WRITTEN, hidden, make_key

SHORT = "hunter2"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", WRITTEN)
def test_a_key_in_a_value_is_replaced_in_every_way_to_write_it(kind: str, way: str) -> None:
    # Given a value of a database with a key in it.
    key = make_key(kind)
    copies, value = SecretCopies([key]), WRITTEN[way](key).encode()
    # When its copies are replaced.
    clean = copies.without(value)
    # Then the one that a search for the key finds gives way to the marker, and any other to letters of the same length.
    assert copies.held(value) is True
    assert clean.decode() == WRITTEN[way](hidden(key)).replace(
        hidden(key), MARKER if key in value.decode() else hidden(key)
    )
    assert copies.held(clean) is False


@pytest.mark.parametrize("secret", [make_key(), SHORT])
def test_a_secret_in_base64_is_replaced_in_a_value_and_in_a_text(secret: str) -> None:
    # Given the header with which a program logs in, as bytes and as text.
    header = f"Authorization: Basic {b64encode(f'bob:{secret}'.encode()).decode()}"
    copies = SecretCopies([secret])
    # When its copies are replaced.
    found = copies.without(header), copies.without(header.encode())
    # Then both are as long as before, and nobody finds the secret in one of them.
    assert found[0] == found[1].decode()
    assert len(found[0]) == len(header)
    assert found[0].startswith("Authorization: Basic ")
    assert copies.held(found[1]) is False


def test_a_key_that_goes_over_two_values_is_in_neither() -> None:
    # Given a row with one half of a piece of a key in each of two columns.
    copies, key = SecretCopies([make_key("mistral")]), make_key("mistral").encode()
    # When the engine asks whether there is a copy in the row, and takes it out of each value.
    values = key[:10], key[10:20]
    held, clean = copies.held(*values), tuple(map(copies.without, values))
    # Then both say the same, or the row would never be clean.
    assert (held, clean) == (False, values)


@pytest.mark.parametrize(("secrets", "shortest"), [([make_key()], 16), ([make_key(), "postgres"], 16), ([], 16)])
def test_the_shortest_value_that_can_hold_a_secret_is_known(secrets: list[str], shortest: int) -> None:
    # Given secrets of several lengths, and a single word, which is none.
    # When the engine asks from which length on it has to look at a value.
    # Then it is that of the shortest one, but never more than of a piece of a key.
    assert SecretCopies(secrets).shortest == shortest


def test_the_names_in_a_schema_stay_when_a_short_secret_is_one_of_them() -> None:
    # Given a company whose password is a word of the schema.
    sql = "CREATE TABLE crm_2024 (password TEXT DEFAULT 'crm_2024')"
    # When the company's secrets are taken out of the schema.
    clean = SecretCopies(["crm_2024", make_key()]).without_company(sql)
    # Then it is the same.
    assert clean == sql


def test_a_file_of_the_user_keeps_its_lengths_and_its_words() -> None:
    # Given a key of the company, and a long word that a guest has named as a secret.
    key, word = make_key(), "customerIdentifierNumber"
    copies = SecretCopies([key], of_guest=[word]).only_hidden()
    value, frame = f"{word} = {key}".encode(), zstd.compress(f"{word} = {key}".encode())
    # When both are taken out of a value, and out of one that is compressed.
    clean, clean_frame = copies.without(value), copies.without(frame)
    # Then the key has other letters, and the word is there: only behind the name of a secret it would be one.
    assert clean == f"{word} = {hidden(key)}".encode()
    assert zstd.decompress(clean_frame) == clean
    assert (copies.held(value), copies.held(frame), copies.held(clean, clean_frame)) == (True, True, False)
    assert not copies.seen(value)
