"""WeCom attachments sent by the AI bot stream: encrypted, decrypted into a spool and published only once valid."""

from __future__ import annotations

import base64
import random
import tracemalloc
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from app.services.channels import wecom_media
from app.services.channels.media_limits import EVENT_MAX_BYTES, READ_CHUNK_BYTES, MediaBudget, too_large_note
from app.services.channels.stream_source import stream_source
from app.services.document_parser import IMAGE_UPLOAD_MAX_BYTES
from channel_media_fixtures import spool_files
from channel_source_fixtures import Chunked, bounded_body_reads, fingerprint, make_channel, slices, x_fingerprint

__all__ = ["bounded_body_reads", "make_channel", "spool_files"]

KEY = b"k" * 32
ENCODED = base64.b64encode(KEY).decode().rstrip("=")


def encrypt(plaintext: bytes) -> bytes:
    return AES.new(KEY, AES.MODE_CBC, KEY[:16]).encrypt(pad(plaintext, 32))


@pytest.fixture
def stream(make_channel, monkeypatch):
    """A WeCom channel whose events come from the SDK stream: signed URL and key, no acknowledgement deadline."""
    channel = make_channel("wecom")
    monkeypatch.setattr(wecom_media, "authorize_stream_source", AsyncMock())
    event = replace(channel.event, stream_source=stream_source(channel.config))

    async def deliver(name: str, *, kind: str = "file", key: str = ENCODED, budget: MediaBudget | None = None) -> None:
        media = wecom_media.WeComMedia(kind, name, url=wecom_media.WECOM_STREAM_ORIGIN + "/signed", aes_key=key)
        await wecom_media.accept_wecom_media(event, channel.config, (media,), budget=budget)

    return SimpleNamespace(channel=channel, deliver=deliver)


async def test_the_stream_path_publishes_only_the_plaintext_from_its_spool(stream, bounded_body_reads, spool_files):
    # Given: an encrypted body that arrives in chunks which split cipher blocks
    plaintext = random.Random(1).randbytes(200_000)
    stream.channel.handler = lambda _: httpx.Response(200, stream=Chunked(slices(encrypt(plaintext), 5000)))
    budget = MediaBudget()
    # When
    await stream.deliver("report.docx", budget=budget)
    # Then: the stored bytes are the plaintext, published as one source create read back in bounded blocks
    assert stream.channel.stored() == {"report.docx": fingerprint(plaintext)}
    assert budget.remaining == EVENT_MAX_BYTES - len(plaintext)
    assert stream.channel.storage.events == ["source store"]
    assert bounded_body_reads
    assert stream.channel.text() == f"caption\n{stream.channel.reference('report.docx')}"
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize("split", [1, 5, 16, 17, 31])
async def test_a_final_block_split_across_chunks_is_decrypted(stream, split):
    # Given: a ciphertext whose last ``split`` bytes arrive in a chunk of their own
    ciphertext = encrypt(b"office-document")
    stream.channel.handler = lambda _: httpx.Response(200, stream=Chunked([ciphertext[:-split], ciphertext[-split:]]))
    # When
    await stream.deliver("report.docx")
    # Then
    assert stream.channel.stored() == {"report.docx": fingerprint(b"office-document")}


async def test_the_stream_path_decrypts_with_bounded_memory(stream):
    # Given: an 8 MiB file, encrypted and cut into wire chunks before any measuring starts
    plaintext = b"y" * (8 * 1024 * 1024)
    chunks = slices(encrypt(plaintext), 64 * 1024)
    stream.channel.handler = lambda _: httpx.Response(200, stream=Chunked(chunks))
    # When
    tracemalloc.start()
    try:
        await stream.deliver("big.bin")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Then: the file is intact and no stage held anything near its size
    assert stream.channel.stored() == {"big.bin": fingerprint(plaintext)}
    assert peak < len(plaintext) // 2


@pytest.mark.parametrize("extra", [0, 1])
async def test_padding_is_not_counted_as_plaintext_at_the_ceiling(stream, spool_files, extra):
    # Given: an image of exactly its ceiling (a ciphertext 32 bytes longer), or one byte more
    length = IMAGE_UPLOAD_MAX_BYTES + extra
    stream.channel.handler = lambda _: httpx.Response(200, stream=Chunked(slices(encrypt(b"x" * length), 65536)))
    # When
    await stream.deliver("photo.jpg", kind="image")
    # Then: the first is published whole, the second is refused with its note and nothing is published
    if extra == 0:
        assert stream.channel.stored() == {"photo.jpg": x_fingerprint(length)}
        assert stream.channel.text() == f"caption\n{stream.channel.reference('photo.jpg')}"
    else:
        assert (stream.channel.stored(), stream.channel.storage.events) == ({}, [])
        assert stream.channel.text() == f"caption\n{too_large_note('photo.jpg', IMAGE_UPLOAD_MAX_BYTES)}"
    assert len(spool_files) == 1
    assert spool_files[0].closed


async def test_a_refusal_after_decryption_charges_the_plaintext_and_not_its_padding(stream, spool_files):
    # Given: an image one byte past its ceiling; its ciphertext, padded to the next 32, still fits the wire bound
    length = IMAGE_UPLOAD_MAX_BYTES + 1
    stream.channel.handler = lambda _: httpx.Response(200, stream=Chunked(slices(encrypt(b"x" * length), 65536)))
    budget = MediaBudget()
    # When
    await stream.deliver("photo.jpg", kind="image", budget=budget)
    # Then: it is refused with its note and the event is charged the plaintext that was decrypted, as len(data) was
    assert (stream.channel.stored(), stream.channel.storage.events) == ({}, [])
    assert stream.channel.text() == f"caption\n{too_large_note('photo.jpg', IMAGE_UPLOAD_MAX_BYTES)}"
    assert budget.remaining == EVENT_MAX_BYTES - length
    assert all(spool.closed for spool in spool_files)


async def test_a_ciphertext_past_the_ceiling_and_its_padding_is_refused_where_it_crosses(stream):
    # Given: a ciphertext 32 bytes beyond the most an image and its padding can occupy
    body = Chunked(slices(encrypt(b"x" * (IMAGE_UPLOAD_MAX_BYTES + 32)), 65536))
    stream.channel.handler = lambda _: httpx.Response(200, stream=body)
    # When
    await stream.deliver("photo.jpg", kind="image")
    # Then: the read stopped one chunk past that cap and nothing was published
    assert body.consumed <= IMAGE_UPLOAD_MAX_BYTES + 32 + READ_CHUNK_BYTES
    assert stream.channel.stored() == {}
    assert stream.channel.text() == f"caption\n{too_large_note('photo.jpg', IMAGE_UPLOAD_MAX_BYTES)}"


def broken(case: str) -> tuple[bytes, str]:
    """A ciphertext (or key) that fails one of the cipher's checks, and the key to send it with."""
    block = {
        "pad zero": b"a" * 31 + b"\x00",
        "pad above 32": b"a" * 31 + b"\x21",
        "pad mismatch": b"a" * 28 + b"\x01\x02\x03\x04",
    }
    if case in block:
        return AES.new(KEY, AES.MODE_CBC, KEY[:16]).encrypt(block[case]), ENCODED
    if case == "ends inside a block":
        return encrypt(b"office-document")[:-1], ENCODED
    if case == "empty":
        return b"", ENCODED
    return encrypt(b"office-document"), base64.b64encode(b"k" * 16).decode()


@pytest.mark.parametrize(
    "case", ["pad zero", "pad above 32", "pad mismatch", "ends inside a block", "empty", "key too short"]
)
async def test_a_stream_that_fails_a_check_publishes_nothing(stream, spool_files, case):
    # Given: a body, or a key, the cipher cannot accept
    ciphertext, key = broken(case)
    stream.channel.handler = lambda _: httpx.Response(200, stream=Chunked(slices(ciphertext, 7)))
    budget = MediaBudget()
    # When / Then: it is an error before any publication, nothing is charged as plaintext, and its spool is gone
    with pytest.raises(ValueError, match=r"WeCom|decrypt"):
        await stream.deliver("report.docx", key=key, budget=budget)
    assert (stream.channel.stored(), stream.channel.storage.events) == ({}, [])
    assert budget.remaining == EVENT_MAX_BYTES
    stream.channel.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize("headers", [{}, {"content-range": "bytes 0-31/64"}], ids=["bare", "with a range"])
async def test_a_partial_answer_on_the_signed_url_is_refused_unread_and_never_published(stream, spool_files, headers):
    # Given: a signed URL that answers 206 though it was never sent a Range, with a body that would decrypt cleanly
    body = Chunked([encrypt(b"office-document")])
    stream.channel.handler = lambda _: httpx.Response(206, headers=headers, stream=body)
    # When / Then: it is an invalid answer, refused before a byte of it is read, and nothing is published
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await stream.deliver("report.docx")
    assert raised.value.response.status_code == 206
    assert body.consumed == 0
    assert (stream.channel.stored(), stream.channel.storage.events) == ({}, [])
    stream.channel.accept.assert_not_awaited()
    assert all(spool.closed for spool in spool_files)


async def test_the_stream_path_has_no_acknowledgement_deadline(stream):
    # Given: a download that ends long after any webhook acknowledgement budget
    stream.channel.handler = lambda _: httpx.Response(
        200, stream=Chunked([encrypt(b"office-document")], after=lambda: stream.channel.clock.advance(3.0))
    )
    # When
    await stream.deliver("report.docx")
    # Then: the file is published as from a connection that is not racing a webhook
    assert stream.channel.stored() == {"report.docx": fingerprint(b"office-document")}
    assert stream.channel.storage.events == ["source store"]
