"""HTTP regression probe shared by the multipart upload families."""

from collections.abc import AsyncIterator
from tempfile import SpooledTemporaryFile
from types import ModuleType
from unittest.mock import Mock

import httpx
import pytest
from starlette import formparsers
from starlette.datastructures import FormData

from app.core.security import get_current_user
from app.main import app
from app.services.openclaw_update_exclusion import guest_write_exclusion


async def assert_multipart_ceiling_refuses(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    file_limit: int,
    owner: ModuleType,
    first_handler_step: str,
    declared_length: bool,
    method: str = "POST",
) -> None:
    handler = Mock(side_effect=AssertionError("oversized request reached the handler"))
    monkeypatch.setattr(owner, first_handler_step, handler)
    authorization: list[str] = []

    async def unauthorized() -> None:
        authorization.append("user")
        raise AssertionError("oversized request reached authentication")

    async def guest_gate() -> None:
        authorization.append("guest")
        raise AssertionError("oversized request reached guest exclusion")

    monkeypatch.setitem(app.dependency_overrides, get_current_user, unauthorized)
    monkeypatch.setitem(app.dependency_overrides, guest_write_exclusion, guest_gate)
    parsed: list[formparsers.MultiPartParser] = []
    parse = formparsers.MultiPartParser.parse

    async def track_parse(parser: formparsers.MultiPartParser) -> FormData:
        parsed.append(parser)
        return await parse(parser)

    monkeypatch.setattr(formparsers.MultiPartParser, "parse", track_parse)
    spool = Mock(wraps=SpooledTemporaryFile)
    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", spool)
    preamble = (
        b'--proof\r\nContent-Disposition: form-data; name="quote_token"\r\n\r\nignored\r\n'
        b'--proof\r\nContent-Disposition: form-data; name="file"; filename="proof.png"\r\n'
        b"Content-Type: image/png\r\n\r\n"
    )
    tail = b"\r\n--proof--\r\n"
    body_size = file_limit + 64 * 1024 + 1
    read_started = False

    async def chunks() -> AsyncIterator[bytes]:
        nonlocal read_started
        read_started = True
        yield preamble
        remaining = body_size - len(preamble) - len(tail)
        piece = b"x" * (1024 * 1024)
        while remaining:
            chunk = piece[:remaining]
            yield chunk
            remaining -= len(chunk)
        yield tail

    headers = {"Content-Type": "multipart/form-data; boundary=proof"}
    if declared_length:
        headers["Content-Length"] = str(body_size)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, content=chunks(), headers=headers)
    assert response.status_code == 413
    assert read_started is not declared_length
    assert not parsed
    assert not authorization
    spool.assert_not_called()
    handler.assert_not_called()
