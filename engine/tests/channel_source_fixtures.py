"""Four channels behind one acceptance seam, and the bodies and storage that show how a file reaches storage.

``Channel`` runs Discord's Gateway intake, Teams, Google Chat and WeCom through their real accept functions over a mock
host and a recording local backend, so a test states what a download answers and reads back what was published.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Final, override
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.json_types import json_object_from
from app.services.channels import discord_media, google_chat_media, submissions, teams_media, wecom_media
from app.services.channels.media_limits import READ_CHUNK_BYTES, MediaBudget, file_limit
from app.services.channels.submissions import ChannelEvent
from app.services.document_parser import IMAGE_UPLOAD_MAX_BYTES
from app.services.storage_runtime import agent_files
from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.upload_source import SizedBody, UploadSource
from channel_media_fixtures import REAL_CLIENT, FakeClock
from im_webhook_fixtures import AGENT_ID, channel_config

__all__ = ["bounded_body_reads", "channel", "make_channel"]

CHANNELS: Final = ("discord", "teams", "google_chat", "wecom")
BOUNDED_READ_BYTES: Final = 1024 * 1024
SERVICE_URL: Final = "https://smba.trafficmanager.net/amer/"
# Discord signs CDN links with ``ex``, their expiry as hex Unix seconds.
_LINK_EXPIRY: Final = f"{int(time.time()) + 86400:x}"


class ExactStream(httpx.AsyncByteStream):
    """A body of exactly ``total`` bytes without Content-Length, in read-sized blocks; records how much was pulled."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.consumed = 0

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        block = b"x" * READ_CHUNK_BYTES
        while self.consumed < self.total:
            piece = block[: self.total - self.consumed]
            self.consumed += len(piece)
            yield piece


class Chunked(httpx.AsyncByteStream):
    """A body sent as the given chunks without Content-Length.

    ``after`` runs once the last chunk was read (a test moves its clock there); then ``fail`` is raised, if given.
    """

    def __init__(
        self, chunks: Sequence[bytes], fail: Exception | None = None, after: Callable[[], None] | None = None
    ) -> None:
        self.chunks = tuple(chunks)
        self.fail = fail
        self.after = after
        self.consumed = 0

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.consumed += len(chunk)
            yield chunk
        if self.after is not None:
            self.after()
        if self.fail is not None:
            raise self.fail


def slices(data: bytes, size: int) -> list[bytes]:
    return [data[offset : offset + size] for offset in range(0, len(data), size)]


def fingerprint(data: bytes) -> tuple[int, str]:
    """The size and SHA-256 ``Channel.stored`` reports for a file holding ``data``."""
    return len(data), hashlib.sha256(data).hexdigest()


def x_fingerprint(total: int) -> tuple[int, str]:
    """``fingerprint`` of ``total`` bytes of ``x``, hashed in blocks so a 50 MiB body is never held."""
    digest, block = hashlib.sha256(), b"x" * READ_CHUNK_BYTES
    for offset in range(0, total, READ_CHUNK_BYTES):
        digest.update(block[: total - offset])
    return total, digest.hexdigest()


def cdn_attachment(position: int, name: str, declared: int = 6) -> discord_media.DiscordAttachment:
    """A Discord attachment at its own CDN path; ``declared`` is the size its descriptor states."""
    return discord_media.DiscordAttachment.model_validate(
        {
            "id": str(10 + position),
            "filename": name,
            "url": f"https://cdn.discordapp.com/attachments/1/{10 + position}/{name}?ex={_LINK_EXPIRY}&hm=canary",
            "size": declared,
        }
    )


@dataclass(frozen=True, slots=True)
class SourceWrite:
    key: str
    source: UploadSource
    content_type: str | None
    condition: WriteCondition | None


class RecordingStorage(LocalStorageBackend):
    """The local backend, recording which create each upload used, its source and content type.

    ``before_write`` runs when a create starts, before anything is written, so a test can stall it (to cancel mid-store)
    or fail it (a quota refusal).
    """

    def __init__(self, root: Path) -> None:
        super().__init__(str(root))
        self.events: list[str] = []
        self.writes: list[SourceWrite] = []
        self.before_write: Callable[[], Awaitable[None]] | None = None

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        self.events.append("bytes store")
        if self.before_write is not None:
            await self.before_write()
        return await super().create_bytes_if_absent(key, data, content_type)

    @override
    async def write_source_if_match(
        self,
        key: str,
        source: UploadSource,
        *,
        condition: WriteCondition | None = None,
        content_type: str | None = None,
    ) -> ConditionalWriteResult:
        self.events.append("source store")
        self.writes.append(SourceWrite(key, source, content_type, condition))
        if self.before_write is not None:
            await self.before_write()
        return await super().write_source_if_match(key, source, condition=condition, content_type=content_type)


@pytest.fixture
def bounded_body_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Fail the test when an upload source is read whole or a megabyte at a time; returns the sizes it was read in."""
    reads: list[int] = []
    read = SizedBody.read

    def guarded(self: SizedBody, amt: int | None = -1) -> bytes:
        assert amt is not None, "an upload source was read to its end in one call"
        assert 0 < amt <= BOUNDED_READ_BYTES, f"an upload source was read {amt} bytes at once"
        reads.append(amt)
        return read(self, amt)

    monkeypatch.setattr(SizedBody, "read", guarded)
    return reads


class Channel:
    """One provider's media acceptance, run for real against a mock host and a recording local storage.

    ``serve`` states what each download answers; ``deliver`` accepts one message carrying files of the given names.
    Acknowledgement budgets run on ``clock``, which only the test moves.
    """

    def __init__(self, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.name = name
        self.root = tmp_path
        self.storage = RecordingStorage(tmp_path)
        self.requests: list[httpx.Request] = []
        self.accept = AsyncMock()
        self.token = AsyncMock(return_value="bot-canary")
        self.clock = FakeClock()
        self.config = channel_config(
            {"discord": "discord", "teams": "microsoft_teams", "google_chat": "google_chat", "wecom": "wecom"}[name]
        )
        self.config.extra_config = {
            "service_account_json": {"client_email": "bot@example.com", "private_key": "test-key"}
        }
        self.handler: Callable[[httpx.Request], httpx.Response] = lambda _: httpx.Response(200, content=b"office")
        module: ModuleType = {
            "discord": discord_media,
            "teams": teams_media,
            "google_chat": google_chat_media,
            "wecom": wecom_media,
        }[name]
        replay = AsyncMock(return_value=False)
        monkeypatch.setattr(agent_files, "get_storage_backend", lambda: self.storage)
        monkeypatch.setattr(module, "public_http_client", self._client)
        if name == "wecom":
            monkeypatch.setattr(wecom_media, "is_channel_event_replay", replay)
            monkeypatch.setattr(wecom_media, "accept_channel_event", self.accept)
            monkeypatch.setattr(
                wecom_media, "get_wecom_access_token", AsyncMock(return_value={"access_token": "provider-token"})
            )
        else:
            monkeypatch.setattr(submissions, "is_channel_event_replay", replay)
            monkeypatch.setattr(submissions, "accept_channel_event", self.accept)
        if name == "google_chat":
            monkeypatch.setattr(google_chat_media.google_chat, "_service_account_access_token", self.token)
        original = MediaBudget.for_acknowledgement
        monkeypatch.setattr(MediaBudget, "for_acknowledgement", lambda: original(self.clock))

    def _client(self, **_kwargs: object) -> httpx.AsyncClient:
        return REAL_CLIENT(transport=httpx.MockTransport(self._answer), follow_redirects=False)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def serve(self, answer: Callable[[int], httpx.Response]) -> None:
        """Answer each download with ``answer(n)``, ``n`` being the position of its file in the message."""
        self.handler = lambda request: answer(self.index(request))

    def index(self, request: httpx.Request) -> int:
        match self.name:
            case "discord":
                return int(request.url.path.split("/")[3]) - 10
            case "teams":
                return int(request.url.params["i"])
            case "google_chat":
                return int(request.url.path.rsplit("/A", 1)[1])
            case _:
                return int(request.url.params["media_id"].removeprefix("m")) if "media_id" in request.url.params else 0

    @property
    def event(self) -> ChannelEvent:
        return ChannelEvent(self.config.id, AGENT_ID, self.name, "native", "sender", "room", "caption")

    async def deliver(self, *names: str, declared: int = 6) -> None:
        """Accept one message with a file called each of ``names``; ``declared`` is the size a descriptor states."""
        match self.name:
            case "discord":
                found = tuple(cdn_attachment(position, name, declared) for position, name in enumerate(names))
                await discord_media.accept_discord_media(self.event, found)
            case "teams":
                items = [
                    {
                        "contentType": teams_media.FILE_DOWNLOAD,
                        "name": name,
                        "content": {
                            "uniqueId": str(position),
                            "downloadUrl": f"https://tenant-my.sharepoint.com/personal/a/{name}?i={position}&auth=canary",
                        },
                    }
                    for position, name in enumerate(names)
                ]
                media = teams_media.parse_teams_media(
                    json_object_from({"serviceUrl": SERVICE_URL, "attachments": items})
                )
                await teams_media.accept_teams_media(self.event, media, self.token)
            case "google_chat":
                resources = [f"spaces/S/messages/M/attachments/A{position}" for position in range(len(names))]
                listed = tuple(
                    google_chat_media.GoogleChatAttachment.model_validate(
                        {"name": resource, "contentName": name, "attachmentDataRef": {"resourceName": resource}}
                    )
                    for resource, name in zip(resources, names, strict=True)
                )
                await google_chat_media.accept_google_chat_media(self.event, self.config, listed)
            case _:
                described = tuple(
                    wecom_media.WeComMedia(
                        "image" if file_limit(name) == IMAGE_UPLOAD_MAX_BYTES else "file", name, media_id=f"m{position}"
                    )
                    for position, name in enumerate(names)
                )
                await wecom_media.accept_wecom_media(self.event, self.config, described)

    def stored(self) -> dict[str, tuple[int, str]]:
        """The size and SHA-256 of each file published to the agent's uploads, by name."""
        uploads = self.root / str(AGENT_ID) / "workspace" / "uploads"
        found: dict[str, tuple[int, str]] = {}
        for path in sorted(uploads.iterdir()) if uploads.is_dir() else ():
            with path.open("rb") as handle:
                found[path.name] = (path.stat().st_size, hashlib.file_digest(handle, "sha256").hexdigest())
        return found

    def accepted(self) -> ChannelEvent:
        assert self.accept.await_args is not None, "no event was accepted"
        event = self.accept.await_args.args[0]
        assert isinstance(event, ChannelEvent)
        return event

    def text(self) -> str:
        """The content the accepted event carries: its caption, a reference or note for each file, the notices."""
        assert self.accept.await_args is not None, "no event was accepted"
        content = self.accept.await_args.kwargs["content"]
        assert isinstance(content, str)
        return content

    def reference(self, name: str) -> str:
        return f"[file:workspace/uploads/{name}]" if self.name == "wecom" else f"[file: workspace/uploads/{name}]"


@pytest.fixture
def make_channel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[str], Channel]:
    return lambda name: Channel(name, monkeypatch, tmp_path)


@pytest.fixture(params=CHANNELS)
def channel(request: pytest.FixtureRequest, make_channel: Callable[[str], Channel]) -> Channel:
    return make_channel(request.param)
