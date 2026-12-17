"""What each provider's spooled attachment download promises beyond the four-channel contract."""

from __future__ import annotations

import gzip
import random
import zlib
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.core.json_types import json_object_from
from app.services.channels import discord_media, google_chat_media, teams_media
from app.services.channels.media_limits import EVENT_MAX_BYTES, MediaBudget, too_large_note
from app.services.document_parser import IMAGE_UPLOAD_MAX_BYTES
from app.services.storage_runtime.agent_files import guess_content_type
from channel_media_fixtures import spool_files
from channel_source_fixtures import (
    SERVICE_URL,
    Chunked,
    ExactStream,
    bounded_body_reads,
    cdn_attachment,
    fingerprint,
    make_channel,
    slices,
)

__all__ = ["bounded_body_reads", "make_channel", "spool_files"]


async def test_discord_never_requests_a_url_that_is_not_its_cdn_resource(make_channel, spool_files):
    # Given: a descriptor whose URL points elsewhere
    discord = make_channel("discord")
    foreign = cdn_attachment(0, "report.docx").model_copy(
        update={"url": "https://evil.example/attachments/1/10/a.docx"}
    )
    # When / Then: it is refused before any request or spool
    with pytest.raises(HTTPException) as raised:
        await discord_media.retrieve_discord_attachment(discord.event, foreign, MediaBudget())
    assert raised.value.status_code == 400
    assert discord.requests == []
    assert spool_files == []


async def test_discord_reports_what_a_file_cost_and_publishes_it_from_the_spool(make_channel, bounded_body_reads):
    # Given: a 90 kB body
    discord = make_channel("discord")
    body = b"abc" * 30_000
    discord.serve(lambda _: httpx.Response(200, stream=Chunked(slices(body, 8192))))
    budget = MediaBudget()
    # When
    outcome = await discord_media.retrieve_discord_attachment(discord.event, cdn_attachment(0, "report.docx"), budget)
    # Then: the per-file result holds the stored reference and the bytes read, the event was charged for them,
    # and the bytes in storage are the body
    assert isinstance(outcome, discord_media.RetrievedFile)
    assert (outcome.ref.path, outcome.read) == ("workspace/uploads/report.docx", len(body))
    assert budget.remaining == EVENT_MAX_BYTES - len(body)
    assert discord.stored() == {"report.docx": fingerprint(body)}
    assert bounded_body_reads


async def test_discord_reports_an_oversize_file_with_what_was_pulled(make_channel):
    # Given: an image five bytes past its ceiling
    discord = make_channel("discord")
    discord.serve(lambda _: httpx.Response(200, stream=ExactStream(IMAGE_UPLOAD_MAX_BYTES + 5)))
    budget = MediaBudget()
    # When
    outcome = await discord_media.retrieve_discord_attachment(discord.event, cdn_attachment(0, "photo.png"), budget)
    # Then: the per-file result is the note and the abandoned read, which the event was charged
    assert isinstance(outcome, discord_media.SkippedFile)
    assert outcome.note == too_large_note("photo.png", IMAGE_UPLOAD_MAX_BYTES)
    assert outcome.read == IMAGE_UPLOAD_MAX_BYTES + 5
    assert budget.remaining == EVENT_MAX_BYTES - outcome.read
    assert discord.storage.events == []


async def test_discord_stores_the_attachments_own_content_type(make_channel):
    # Given: a descriptor that states its content type
    discord = make_channel("discord")
    attachment = cdn_attachment(0, "report.pdf").model_copy(update={"content_type": "application/pdf"})
    discord.serve(lambda _: httpx.Response(200, stream=Chunked([b"%PDF"])))
    # When
    await discord_media.retrieve_discord_attachment(discord.event, attachment, MediaBudget())
    # Then
    assert [write.content_type for write in discord.storage.writes] == ["application/pdf"]


async def test_discord_charges_what_a_failed_read_pulled_before_failing(make_channel, spool_files):
    # Given: a CDN that resets after 5096 bytes
    discord = make_channel("discord")
    reset = httpx.ReadError("connection reset")
    discord.serve(lambda _: httpx.Response(200, stream=Chunked([b"a" * 4096, b"b" * 1000], fail=reset)))
    budget = MediaBudget()
    # When
    with pytest.raises(httpx.ReadError):
        await discord_media.retrieve_discord_attachment(discord.event, cdn_attachment(0, "report.docx"), budget)
    # Then: the aborted read stays charged to the event, nothing was published and the spool is gone
    assert budget.remaining == EVENT_MAX_BYTES - 5096
    assert (discord.stored(), discord.storage.events) == ({}, [])
    assert len(spool_files) == 1
    assert spool_files[0].closed


async def test_discord_charges_the_prefix_of_a_compressed_body_cut_short(make_channel):
    # Given: a gzip body whose wire stops inside its trailer
    discord = make_channel("discord")
    wire = gzip.compress(random.Random(2).randbytes(30_000))[:-5]
    prefix = zlib.decompressobj(zlib.MAX_WBITS | 16).decompress(wire)
    discord.serve(
        lambda _: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Chunked(slices(wire, 4096)))
    )
    budget = MediaBudget()
    # When / Then: the response is refused, not read as a shorter file, and what it pulled stays charged
    with pytest.raises(httpx.DecodingError, match="Truncated"):
        await discord_media.retrieve_discord_attachment(discord.event, cdn_attachment(0, "report.docx"), budget)
    assert budget.remaining == EVENT_MAX_BYTES - len(prefix)
    assert discord.storage.events == []


async def test_teams_publishes_a_file_card_under_its_own_name_with_the_name_guessed_type(make_channel):
    # Given: a file download card
    teams = make_channel("teams")
    teams.serve(lambda _: httpx.Response(200, stream=Chunked([b"docx bytes"])))
    # When
    await teams.deliver("report.docx")
    # Then: it is stored under that name, without the bot credential, typed as its name says
    assert teams.stored() == {"report.docx": fingerprint(b"docx bytes")}
    assert "authorization" not in teams.requests[0].headers
    assert [write.content_type for write in teams.storage.writes] == [guess_content_type("report.docx")]


async def test_teams_inline_images_keep_their_declared_type_and_are_fetched_with_the_bot_credential(make_channel):
    # Given: a nameless inline image on the authenticated service URL
    teams = make_channel("teams")
    activity = {
        "serviceUrl": SERVICE_URL,
        "attachments": [
            {"contentType": "image/png", "contentUrl": f"{SERVICE_URL}v3/attachments/a1/views/original", "name": ""}
        ],
    }
    teams.handler = lambda _: httpx.Response(200, stream=Chunked([b"png bytes"]))
    # When
    await teams_media.accept_teams_media(
        teams.event, teams_media.parse_teams_media(json_object_from(activity)), teams.token
    )
    # Then
    assert teams.requests[0].headers["authorization"] == "Bearer bot-canary"
    assert teams.stored() == {"image.png": fingerprint(b"png bytes")}
    assert [write.content_type for write in teams.storage.writes] == ["image/png"]


@pytest.mark.parametrize("status", [401, 403])
async def test_teams_access_denied_stores_nothing_and_asks_for_the_file_again(make_channel, spool_files, status):
    # Given: a download the sender's link no longer authorizes, with a body that must never be stored
    teams = make_channel("teams")
    teams.serve(lambda _: httpx.Response(status, stream=Chunked([b"denied body"])))
    # When / Then
    with pytest.raises(HTTPException) as raised:
        await teams.deliver("report.docx")
    assert raised.value.status_code == 422
    assert (teams.stored(), teams.storage.events) == ({}, [])
    assert all(spool.closed for spool in spool_files)


async def test_google_chat_retries_a_rejected_token_on_a_fresh_spool_and_stores_only_the_file(
    make_channel, monkeypatch, spool_files
):
    # Given: a first answer that rejects the cached token with a body, then the file
    chat = make_channel("google_chat")
    renew = AsyncMock(return_value="renewed-canary")
    monkeypatch.setattr(google_chat_media.google_chat, "renew_rejected_service_account_token", renew)
    answers = [
        httpx.Response(401, stream=Chunked([b'{"error": "token expired"}'])),
        httpx.Response(200, stream=Chunked([b"office"])),
    ]
    chat.handler = lambda _: answers.pop(0)
    # When
    await chat.deliver("report.docx")
    # Then: the rejected response left nothing behind, so the stored file is exactly the second body
    assert chat.stored() == {"report.docx": fingerprint(b"office")}
    assert chat.storage.events == ["source store"]
    assert [request.headers["authorization"] for request in chat.requests] == [
        "Bearer bot-canary",
        "Bearer renewed-canary",
    ]
    renew.assert_awaited_once()
    assert all(spool.closed for spool in spool_files)


async def test_google_chat_never_stores_an_error_body(make_channel, spool_files):
    # Given: a server error that carries a JSON body
    chat = make_channel("google_chat")
    chat.handler = lambda _: httpx.Response(500, stream=Chunked([b'{"error": "backend failure"}']))
    # When / Then
    with pytest.raises(httpx.HTTPStatusError):
        await chat.deliver("report.docx")
    assert (chat.stored(), chat.storage.events) == ({}, [])
    assert all(spool.closed for spool in spool_files)


@pytest.mark.parametrize("statuses", [[403], [401, 401]], ids=["forbidden", "rejected twice"])
async def test_google_chat_denied_access_is_a_422_with_nothing_stored(make_channel, monkeypatch, spool_files, statuses):
    # Given: a download Google denies, once for good or again after the token was renewed
    chat = make_channel("google_chat")
    monkeypatch.setattr(
        google_chat_media.google_chat, "renew_rejected_service_account_token", AsyncMock(return_value="renewed-canary")
    )
    answers = list(statuses)
    chat.handler = lambda _: httpx.Response(answers.pop(0), stream=Chunked([b"denied body"]))
    # When / Then
    with pytest.raises(HTTPException) as raised:
        await chat.deliver("report.docx")
    assert raised.value.status_code == 422
    assert len(chat.requests) == len(statuses)
    assert (chat.stored(), chat.storage.events) == ({}, [])
    assert all(spool.closed for spool in spool_files)
