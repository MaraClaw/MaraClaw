"""WeCom resources fetched by media ID: ranged bodies assembled in a spool, and the webhook deadline around them."""

from __future__ import annotations

import math
import re

import anyio
import httpx
import pytest
from fastapi import HTTPException

from app.services.channels.media_limits import deadline_note
from channel_media_fixtures import StalledStream, set_ack_budget, spool_files
from channel_source_fixtures import Chunked, bounded_body_reads, fingerprint, make_channel, slices

__all__ = ["bounded_body_reads", "make_channel", "spool_files"]

RANGE_BYTES = 20 * 1024 * 1024


@pytest.fixture
def wecom(make_channel):
    return make_channel("wecom")


def ranged(payload: bytes):
    """A host that honours ``Range`` and answers each part as a 206 in small chunks."""

    def respond(request: httpx.Request) -> httpx.Response:
        bounds = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"])
        assert bounds is not None
        start, end = int(bounds[1]), min(int(bounds[2]), len(payload) - 1)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            stream=Chunked(slices(payload[start : end + 1], 64 * 1024)),
        )

    return respond


async def test_a_resource_above_20mib_is_assembled_from_aligned_ranges_in_one_spool(
    wecom, bounded_body_reads, spool_files
):
    # Given: a host that serves a 20 MiB + 4 byte resource in ranges
    payload = b"a" * RANGE_BYTES + b"tail"
    wecom.handler = ranged(payload)
    # When
    await wecom.deliver("large.xlsx")
    # Then: both ranges were asked for in order and the file was published whole from one spool
    assert [request.headers["Range"] for request in wecom.requests] == [
        f"bytes=0-{RANGE_BYTES - 1}",
        f"bytes={RANGE_BYTES}-{2 * RANGE_BYTES - 1}",
    ]
    assert wecom.stored() == {"large.xlsx": fingerprint(payload)}
    assert wecom.storage.events == ["source store"]
    assert bounded_body_reads
    assert wecom.text() == f"caption\n{wecom.reference('large.xlsx')}"
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        pytest.param({}, b"0123456789", id="no Content-Range"),
        pytest.param({"Content-Range": "bytes 0-9"}, b"0123456789", id="no total"),
        pytest.param({"Content-Range": "bytes 5-14/100"}, b"0123456789", id="starts past the offset"),
        pytest.param({"Content-Range": f"bytes 0-{RANGE_BYTES}/30000000"}, b"0123456789", id="range of 20 MiB or more"),
        pytest.param({"Content-Range": "bytes 0-9/9"}, b"0123456789", id="ends at the total"),
        pytest.param({"Content-Range": "bytes 0-9/100"}, b"01234", id="shorter than stated"),
        pytest.param({"Content-Range": "bytes 0-9/100"}, b"0123456789ab", id="longer than stated"),
    ],
)
async def test_a_malformed_range_is_refused_before_anything_is_published(wecom, spool_files, headers, body):
    # Given: a host whose first partial answer cannot be what was asked for
    wecom.handler = lambda _: httpx.Response(206, headers=headers, stream=Chunked([body]))
    # When / Then
    with pytest.raises(HTTPException) as raised:
        await wecom.deliver("large.bin")
    assert raised.value.status_code == 503
    assert (wecom.stored(), wecom.storage.events) == ({}, [])
    wecom.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize(
    ("status", "content_range", "reason"),
    [
        pytest.param(200, None, "continuation was not partial", id="not partial"),
        pytest.param(206, "bytes 0-3/20971524", "Invalid WeCom media range response", id="starts at zero again"),
        pytest.param(
            206, f"bytes {RANGE_BYTES}-{RANGE_BYTES + 3}/99999999", "Invalid WeCom media range response", id="new total"
        ),
    ],
)
async def test_a_continuation_that_does_not_follow_the_first_range_publishes_nothing(
    wecom, spool_files, status, content_range, reason
):
    # Given: a first range of 20 MiB, then a second answer that does not continue it
    first = b"a" * RANGE_BYTES

    def respond(request: httpx.Request) -> httpx.Response:
        if request.headers["Range"].startswith("bytes=0-"):
            headers = {"Content-Range": f"bytes 0-{RANGE_BYTES - 1}/{RANGE_BYTES + 4}"}
            return httpx.Response(206, headers=headers, stream=Chunked(slices(first, 64 * 1024)))
        headers = {} if content_range is None else {"Content-Range": content_range}
        return httpx.Response(status, headers=headers, stream=Chunked([b"tail"]))

    wecom.handler = respond
    # When / Then: the 20 MiB already spooled is never published
    with pytest.raises(HTTPException) as raised:
        await wecom.deliver("large.bin")
    assert (raised.value.status_code, reason in str(raised.value.detail)) == (503, True)
    assert (wecom.stored(), wecom.storage.events) == ({}, [])
    wecom.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize("body", [b'{"errcode": 0, "items": [1, 2]}', b'{"name": "report"}', b"[1, 2, 3]"])
async def test_a_small_json_file_is_stored_like_any_other(wecom, body):
    # Given: a resource that is JSON but not WeCom's error object
    wecom.handler = lambda _: httpx.Response(200, headers={"Content-Type": "application/json"}, stream=Chunked([body]))
    # When
    await wecom.deliver("data.json")
    # Then
    assert wecom.stored() == {"data.json": fingerprint(body)}


async def test_a_large_json_body_is_a_file_even_when_it_reads_like_an_error(wecom):
    # Given: more JSON than any error answer holds, whose first key says errcode
    body = b'{"errcode": 40007, "rows": "' + b"x" * 70_000 + b'"}'
    wecom.handler = lambda _: httpx.Response(
        200, headers={"Content-Type": "application/json"}, stream=Chunked(slices(body, 4096))
    )
    # When: it is never parsed whole, so it cannot be mistaken for the failure answer
    await wecom.deliver("data.json")
    # Then
    assert wecom.stored() == {"data.json": fingerprint(body)}


async def test_a_stalled_webhook_download_is_cut_off_at_the_acknowledgement_deadline(wecom, monkeypatch, spool_files):
    # Given: a host that accepts the request and never sends a byte, and a deadline of fifty milliseconds
    set_ack_budget(monkeypatch, 0.05)
    wecom.handler = lambda _: httpx.Response(200, stream=StalledStream())
    # When
    await wecom.deliver("report.docx")
    # Then: the file is left out with its note, the message still arrives, and nothing is left behind
    assert wecom.text() == f"caption\n{deadline_note('report.docx')}"
    assert (wecom.stored(), wecom.storage.events) == ({}, [])
    assert len(spool_files) == 1
    assert spool_files[0].closed


async def test_the_deadline_passing_between_fetch_and_store_leaves_the_file_out(wecom, spool_files):
    # Given: a download whose last byte arrives just as the acknowledgement budget runs out
    wecom.handler = lambda _: httpx.Response(
        200, stream=Chunked([b"file bytes"], after=lambda: wecom.clock.advance(3.0))
    )
    # When
    await wecom.deliver("report.docx")
    # Then: no store was started
    assert wecom.text() == f"caption\n{deadline_note('report.docx')}"
    assert (wecom.stored(), wecom.storage.events) == ({}, [])
    assert spool_files[0].closed


async def test_a_store_that_started_before_the_deadline_runs_to_completion_and_is_attached(wecom, spool_files):
    # Given: a store that is already running when the budget runs out, and must not be under a deadline
    async def overrun() -> None:
        assert anyio.current_effective_deadline() == math.inf
        wecom.clock.advance(3.0)

    wecom.storage.before_write = overrun
    wecom.handler = lambda _: httpx.Response(200, stream=Chunked([b"file bytes"]))
    # When
    await wecom.deliver("report.docx")
    # Then: the file landed from the spool and is attached, with no note
    assert wecom.storage.events == ["source store"]
    assert wecom.stored() == {"report.docx": fingerprint(b"file bytes")}
    assert wecom.text() == f"caption\n{wecom.reference('report.docx')}"
    assert spool_files[0].closed
