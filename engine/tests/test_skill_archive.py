"""Archive ingress is bounded before ZIP parsing; the package rules still apply to what was downloaded."""

import asyncio
from collections.abc import AsyncIterator
from typing import override

import httpx
import pytest
from fastapi import HTTPException
from tests.skill_http_fakes import skill_pools, zip_bytes

from app.services import skill_archive, skill_provider, skill_transport
from app.services.skill_provider import SkillFilePayload
from app.services.skill_transport import SkillDownloadBudget, SkillDownloadRefused

PRIMARY = "https://provider.test/api"
MIRROR = "https://mirror.test/api"
SKILL = "---\nname: research\ndescription: Research\n---\n# Research\n"


@pytest.fixture(autouse=True)
def _bases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_provider, "CLAWHUB_BASE", PRIMARY)
    monkeypatch.setattr(skill_provider, "CLAWHUB_MIRROR_BASE", MIRROR)


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The size of every archive handed to the ZIP parser."""
    seen: list[int] = []
    extract = skill_archive.extract_clawhub_zip_files

    def spy(data: bytes) -> list[SkillFilePayload]:
        seen.append(len(data))
        return extract(data)

    monkeypatch.setattr(skill_archive, "extract_clawhub_zip_files", spy)
    return seen


class Chunks(httpx.AsyncByteStream):
    """``count`` chunks of ``size`` bytes, then the end of the body or, with ``stall``, no further byte."""

    def __init__(self, count: int, size: int, *, stall: bool = False) -> None:
        self.count = count
        self.size = size
        self.stall = stall
        self.sent = 0

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.count):
            self.sent += 1
            yield b"PK" + b"\0" * (self.size - 2)
        if self.stall:
            await asyncio.Event().wait()


def _zip_response(body: bytes | Chunks) -> httpx.Response:
    headers = {"content-type": "application/zip"}
    if isinstance(body, Chunks):
        return httpx.Response(200, stream=body, headers=headers)
    return httpx.Response(200, content=body, headers=headers)


async def _fetch() -> tuple[list[SkillFilePayload], str]:
    return await skill_archive.fetch_clawhub_skill_archive(
        "research", api_key="key", preferred_base=PRIMARY, budget=SkillDownloadBudget()
    )


@pytest.mark.parametrize(
    ("limit", "value", "body", "reason", "status"),
    [
        ("MAX_DOWNLOAD_BYTES", 64 * 1024, Chunks(64, 16 * 1024), "bytes", 413),
        ("DOWNLOAD_SECONDS", 0.0, Chunks(1, 1024, stall=True), "time", 504),
    ],
    ids=["oversized", "stalled"],
)
async def test_an_oversized_or_stalled_archive_stream_is_refused_before_the_zip_is_parsed(
    monkeypatch: pytest.MonkeyPatch,
    parsed: list[int],
    limit: str,
    value: float,
    body: Chunks,
    reason: str,
    status: int,
) -> None:
    # Given an archive stream that outgrows the operation budget, or stops sending.
    monkeypatch.setattr(skill_transport, limit, value)
    hosts: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return _zip_response(body)

    # When it is downloaded.
    async with skill_pools(httpx.MockTransport(handle)):
        with pytest.raises(SkillDownloadRefused) as raised:
            await _fetch()

    # Then the budget ends the read part way, the ZIP parser never sees it and the mirror is not tried.
    assert (raised.value.reason, raised.value.status_code) == (reason, status)
    assert body.sent < 64 if reason == "bytes" else body.sent == 1
    assert parsed == []
    assert hosts == ["provider.test"]


async def test_the_key_goes_to_the_primary_and_never_to_a_mirror_on_another_host(parsed: list[int]) -> None:
    # Given a primary without the archive and a mirror on an unrelated host that has it.
    archive = zip_bytes({"SKILL.md": SKILL})
    seen: list[tuple[str, str | None]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("authorization")))
        if request.url.host == "provider.test":
            return httpx.Response(404)
        return _zip_response(archive)

    # When it is downloaded with the tenant's key.
    async with skill_pools(httpx.MockTransport(handle)):
        files, origin = await _fetch()

    # Then the mirror serves it without having seen the key, and the primary got it.
    assert (files, origin) == ([{"path": "SKILL.md", "content": SKILL}], "https://mirror.test")
    assert seen == [("provider.test", "Bearer key"), ("mirror.test", None)]
    assert parsed == [len(archive)]


def _redirects(hops: int, archive: bytes, hosts: list[str]) -> httpx.MockTransport:
    """A provider whose archive is ``hops`` redirects away, each to another CDN host; the mirror has nothing."""

    def handle(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "mirror.test":
            return httpx.Response(404)
        hop = int(request.url.params.get("hop", "0"))
        if hop < hops:
            return httpx.Response(302, headers={"location": f"https://cdn{hop + 1}.test/archive?hop={hop + 1}"})
        return _zip_response(archive)

    return httpx.MockTransport(handle)


FOLLOWED = [f"cdn{hop}.test" for hop in range(1, skill_transport.MAX_DOWNLOAD_REDIRECTS + 1)]


async def test_a_redirect_chain_within_the_cap_is_followed_to_the_archive(parsed: list[int]) -> None:
    # Given an archive exactly as many redirects away as the cap allows.
    archive = zip_bytes({"SKILL.md": SKILL})
    hosts: list[str] = []

    # When it is downloaded.
    async with skill_pools(_redirects(skill_transport.MAX_DOWNLOAD_REDIRECTS, archive, hosts)):
        files, origin = await _fetch()

    # Then every hop is followed and provenance is the origin that finally answered.
    assert files == [{"path": "SKILL.md", "content": SKILL}]
    assert origin == f"https://cdn{skill_transport.MAX_DOWNLOAD_REDIRECTS}.test"
    assert hosts == ["provider.test", *FOLLOWED]
    assert parsed == [len(archive)]


async def test_a_redirect_chain_beyond_the_cap_is_dropped_before_any_archive_is_parsed(parsed: list[int]) -> None:
    # Given an archive one redirect further away than the cap allows.
    archive = zip_bytes({"SKILL.md": SKILL})
    hosts: list[str] = []

    # When it is downloaded.
    async with skill_pools(_redirects(skill_transport.MAX_DOWNLOAD_REDIRECTS + 1, archive, hosts)):
        with pytest.raises(HTTPException) as raised:
            await _fetch()

    # Then the chain stops at the cap, the next base is asked, and no archive reaches the ZIP parser.
    assert raised.value.status_code == 502
    assert hosts == ["provider.test", *FOLLOWED, "mirror.test"]
    assert parsed == []


async def test_redirect_bodies_count_against_the_operation_byte_budget(
    monkeypatch: pytest.MonkeyPatch, parsed: list[int]
) -> None:
    # Given redirect hops whose bodies together outgrow a budget the archive alone fits in.
    monkeypatch.setattr(skill_transport, "MAX_DOWNLOAD_BYTES", 64 * 1024)
    archive = zip_bytes({"SKILL.md": SKILL})
    hops = {"provider.test": "https://cdn1.test/archive", "cdn1.test": "https://cdn2.test/archive"}
    hosts: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if (location := hops.get(request.url.host)) is not None:
            return httpx.Response(302, content=b"r" * 40_000, headers={"location": location})
        return _zip_response(archive)

    # When it is downloaded.
    async with skill_pools(httpx.MockTransport(handle)):
        with pytest.raises(SkillDownloadRefused) as raised:
            await _fetch()

    # Then the second redirect body spends the budget before the archive is requested.
    assert raised.value.reason == "bytes"
    assert hosts == ["provider.test", "cdn1.test"]
    assert parsed == []


@pytest.mark.parametrize(
    ("entries", "status"),
    [
        ({"SKILL.md": SKILL, "big.md": "z" * skill_provider.MAX_SKILL_SIZE}, 413),
        ({"README.md": "not a skill"}, 400),
    ],
    ids=["extracted-size", "no-root-skill"],
)
async def test_package_rules_still_refuse_a_downloaded_archive(
    parsed: list[int], entries: dict[str, str], status: int
) -> None:
    # Given an archive within the download budget that breaks a package rule.
    archive = zip_bytes(entries)

    # When it is downloaded.
    async with skill_pools(httpx.MockTransport(lambda _request: _zip_response(archive))):
        with pytest.raises(HTTPException) as raised:
            await _fetch()

    # Then the ZIP rules refuse it after the download.
    assert raised.value.status_code == status
    assert not isinstance(raised.value, SkillDownloadRefused)
    assert parsed == [len(archive)]


async def test_containment_and_the_shared_folder_rule_still_shape_a_downloaded_archive(parsed: list[int]) -> None:
    # Given an archive under one shared folder with an entry that climbs out of it.
    archive = zip_bytes(
        {"research/SKILL.md": SKILL, "research/scripts/run.py": "print()", "research/../escape.md": "unsafe"}
    )

    # When it is downloaded.
    async with skill_pools(httpx.MockTransport(lambda _request: _zip_response(archive))):
        files, origin = await _fetch()

    # Then the folder is stripped, the climbing entry dropped, and provenance is the answering origin.
    assert files == [{"path": "SKILL.md", "content": SKILL}, {"path": "scripts/run.py", "content": "print()"}]
    assert origin == "https://provider.test"
    assert parsed == [len(archive)]
