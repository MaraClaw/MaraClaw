import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import FileIO
from typing import override
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest

from app.core.outbound_policy import OutboundPolicyError
from app.services.channels import slack_submissions
from app.services.storage_runtime.upload_source import UploadSource
from channel_media_fixtures import spool_files
from channel_shared_webhook_fixtures import context, pipeline
from provider_download_fixtures import dns_answers, download_wire, ordinary_api, response_bytes
from test_outbound_transport import RecordingBackend, RecordingStream
from test_slack_webhook import slack_acceptance, slack_body

__all__ = ["context", "download_wire", "pipeline", "slack_acceptance", "spool_files"]


@dataclass(frozen=True)
class SlackDownload:
    run: Callable[[str], Awaitable[None]]
    upload: AsyncMock


@pytest.fixture
def slack_download(slack_acceptance, monkeypatch: pytest.MonkeyPatch) -> SlackDownload:
    config, upload, *_ = slack_acceptance

    async def deliver(url: str) -> None:
        await slack_submissions.accept_slack_event(
            config, slack_body([{"id": "F1", "name": "photo.png", "url_private_download": url}])
        )

    ordinary_api(monkeypatch, lambda _: httpx.Response(200, json={"ok": True}))
    return SlackDownload(deliver, upload)


async def test_slack_bearer_stays_on_fixed_origin_across_redirect(
    slack_download: SlackDownload, download_wire: RecordingBackend
) -> None:
    download_wire.responses = [
        response_bytes(b"", status=302, headers="Location: /next.png\r\n"),
        response_bytes(),
    ]

    await slack_download.run("https://files.slack.com/photo.png")

    slack_download.upload.assert_awaited_once()
    assert download_wire.connections == ["8.8.8.8", "8.8.8.8"]
    for stream in download_wire.streams:
        assert b"Host: files.slack.com\r\n" in stream.written
        assert b"Authorization: Bearer xoxb-token\r\n" in stream.written
        assert stream.tls == ("files.slack.com", ssl.CERT_REQUIRED, True)
        assert stream.closed


async def test_slack_stores_the_file_from_its_spool_once_the_download_connection_is_closed(
    slack_download: SlackDownload, download_wire: RecordingBackend
) -> None:
    download_wire.responses = [response_bytes(b"photo-bytes")]
    stores: list[tuple[bool, bytes]] = []
    sources: list[UploadSource] = []

    async def store(
        agent_id: object, filename: str, source: UploadSource, content_type: str | None = None
    ) -> tuple[str, str, None]:
        stores.append((all(stream.closed for stream in download_wire.streams), source.body().read()))
        sources.append(source)
        return "key", f"workspace/uploads/{filename}", None

    slack_download.upload.side_effect = store

    await slack_download.run("https://files.slack.com/photo.png")

    assert stores == [(True, b"photo-bytes")]
    assert sources[0].stream.closed


@pytest.mark.parametrize(
    "target",
    [
        "http://files.slack.com/photo.png",
        "https://files.slack.com:444/photo.png",
        "https://files.slack.com.attacker.example/photo.png",
        "https://attacker.example/photo.png",
        "http://127.0.0.1/secret",
        "https://user:password@files.slack.com/photo.png",
    ],
)
@pytest.mark.parametrize("redirect", [False, True])
async def test_slack_refuses_foreign_initial_and_redirect_targets_before_dial(
    slack_download: SlackDownload, download_wire: RecordingBackend, target: str, redirect: bool
) -> None:
    if redirect:
        download_wire.responses = [response_bytes(b"", status=302, headers=f"Location: {target}\r\n")]

    with pytest.raises(OutboundPolicyError):
        await slack_download.run("https://files.slack.com/photo.png" if redirect else target)

    assert download_wire.connections == (["8.8.8.8"] if redirect else [])
    slack_download.upload.assert_not_awaited()
    assert all(stream.closed for stream in download_wire.streams)


@pytest.mark.parametrize("private_addresses", [("127.0.0.1",), ("8.8.8.8", "10.0.0.1")])
async def test_slack_refuses_private_dns_for_approved_origin(
    slack_download: SlackDownload,
    download_wire: RecordingBackend,
    monkeypatch: pytest.MonkeyPatch,
    private_addresses: tuple[str, ...],
) -> None:
    dns_answers(monkeypatch, lambda _: private_addresses)

    with pytest.raises(OutboundPolicyError):
        await slack_download.run("https://files.slack.com/photo.png")

    assert download_wire.connections == []
    slack_download.upload.assert_not_awaited()


async def test_slack_closes_stream_and_spool_when_download_is_cancelled(
    slack_download: SlackDownload,
    download_wire: RecordingBackend,
    monkeypatch: pytest.MonkeyPatch,
    spool_files: list[FileIO],
) -> None:
    download_wire.responses = [b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n"]
    entered = anyio.Event()

    class BlockingStream(RecordingStream):
        @override
        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self.response:
                return await super().read(max_bytes, timeout)
            entered.set()
            await anyio.sleep_forever()
            raise AssertionError("Cancelled body read resumed")

    monkeypatch.setattr("test_outbound_transport.RecordingStream", BlockingStream)

    async def run_download() -> None:
        await slack_download.run("https://files.slack.com/photo.png")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(run_download)
        await entered.wait()
        tasks.cancel_scope.cancel()

    assert len(download_wire.streams) == 1
    assert download_wire.streams[0].closed
    assert spool_files
    assert all(spool.closed for spool in spool_files)
    slack_download.upload.assert_not_awaited()
