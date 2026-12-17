"""WeCom's attachment cipher: decrypted as it arrives, with the padding held back until it has been checked."""

from __future__ import annotations

import base64
import hashlib
import random

import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from app.services.channels.media_spool import media_spool
from app.services.channels.wecom_cipher import WeComPlaintext

KEY = b"k" * 32
# WeCom sends the key without its base64 padding.
ENCODED = base64.b64encode(KEY).decode().rstrip("=")


def encrypt(plaintext: bytes) -> bytes:
    return AES.new(KEY, AES.MODE_CBC, KEY[:16]).encrypt(pad(plaintext, 32))


@pytest.mark.parametrize("size", [1, 7, 15, 16, 17, 31, 32, 33, 1000])
@pytest.mark.parametrize("length", [0, 1, 31, 32, 33, 1000, 70_000])
def test_the_plaintext_is_recovered_whatever_size_the_ciphertext_arrives_in(size, length):
    # Given: a ciphertext cut into chunks that split blocks, the last block and the padding at every offset
    plaintext = random.Random(length).randbytes(length)
    ciphertext = encrypt(plaintext)
    # When
    with media_spool() as spool:
        cipher = WeComPlaintext(ENCODED, spool)
        for offset in range(0, len(ciphertext), size):
            cipher.write(ciphertext[offset : offset + size])
        cipher.finish()
        # Then: the spool holds the plaintext and nothing else, and the sink counted the ciphertext it was given
        assert (spool.size, spool.sha256) == (length, hashlib.sha256(plaintext).hexdigest())
        assert cipher.size == len(ciphertext)


def test_none_of_the_last_32_bytes_reaches_the_spool_before_the_padding_is_checked():
    # Given: every byte of a ciphertext, padding included, has been written
    ciphertext = encrypt(b"p" * 1000)
    with media_spool() as spool:
        cipher = WeComPlaintext(ENCODED, spool)
        cipher.write(ciphertext)
        # Then: what was held back covers the whole padding, so a body that fails its check cannot leak any of it
        assert 0 < spool.size <= len(ciphertext) - 32


@pytest.mark.parametrize(
    "block",
    [
        pytest.param(b"a" * 31 + b"\x00", id="pad length zero"),
        pytest.param(b"a" * 31 + b"\x21", id="pad length above 32"),
        pytest.param(b"a" * 28 + b"\x01\x02\x03\x04", id="padding bytes differ"),
        pytest.param(b"a" * 15 + b"\x11", id="pad longer than the plaintext"),
    ],
)
def test_invalid_padding_is_refused_when_the_stream_ends(block):
    # Given: a ciphertext whose last block does not end in PKCS#7 padding
    ciphertext = AES.new(KEY, AES.MODE_CBC, KEY[:16]).encrypt(block)
    with media_spool() as spool:
        cipher = WeComPlaintext(ENCODED, spool)
        cipher.write(ciphertext)
        # When / Then
        with pytest.raises(ValueError, match="padding"):
            cipher.finish()


@pytest.mark.parametrize("ciphertext", [b"", b"x" * 15, b"x" * 17])
def test_an_empty_ciphertext_or_one_ending_inside_a_block_is_refused(ciphertext):
    with media_spool() as spool:
        cipher = WeComPlaintext(ENCODED, spool)
        if ciphertext:
            cipher.write(ciphertext)
        with pytest.raises(ValueError, match="WeCom attachment"):
            cipher.finish()


@pytest.mark.parametrize("key", [base64.b64encode(b"k" * 16).decode(), "not base64!", ""])
def test_a_key_that_is_not_32_bytes_is_refused_before_anything_is_read(key):
    with media_spool() as spool, pytest.raises(ValueError, match=r"32 bytes|base64|padding"):
        WeComPlaintext(key, spool)
