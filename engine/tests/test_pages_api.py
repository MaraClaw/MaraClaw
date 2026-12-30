from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from tests.bounded_read_fakes import RecordingStorage, record_existence_questions

from app.api import pages as pages_api
from app.config import get_settings
from app.services.agent_tool_exec.publish import PAGE_TOO_LARGE_PREFIX
from app.services.storage_runtime import (
    FallbackStorageBackend,
    LocalStorageBackend,
    S3StorageBackend,
    StorageBackend,
)
from app.services.storage_runtime.base import StorageReadChangedError
from s3_wire_server import S3Server

PAGE_LIMIT = 4096


def _user(*, role: str = "member") -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role=role, tenant_id=uuid.uuid4())


def _page(*, agent_id: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        short_id="abc12345",
        source_path="workspace/hello.html",
        title="Hello",
        view_count=3,
        created_at=None,
        agent_id=agent_id or uuid.uuid4(),
    )


@pytest.mark.asyncio
async def test_list_pages_returns_public_urls() -> None:
    page = _page()
    with (
        patch.object(pages_api, "check_agent_access", AsyncMock(return_value=(None, "use"))),
        patch.object(pages_api.published_page_dao, "list_for_agent", AsyncMock(return_value=[page])),
    ):
        rows = await pages_api.list_pages(page.agent_id, _user())

    assert rows[0]["url"] == "/p/abc12345"
    assert rows[0]["title"] == "Hello"


@pytest.mark.asyncio
async def test_publish_page_requires_manage() -> None:
    body = pages_api.PagePublish(agent_id=uuid.uuid4(), path="workspace/hello.html")
    with (
        patch.object(pages_api, "check_agent_access", AsyncMock(return_value=(None, "use"))),
        pytest.raises(HTTPException) as error,
    ):
        await pages_api.publish_page(body, _user())
    assert error.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "status"),
    [
        ("Only .html and .htm files can be published", 400),
        (f"{PAGE_TOO_LARGE_PREFIX}: workspace/huge.html (limit {PAGE_LIMIT} bytes)", 413),
    ],
)
async def test_publish_page_rejects_tool_errors(refusal: str, status: int) -> None:
    body = pages_api.PagePublish(agent_id=uuid.uuid4(), path="workspace/notes.txt")
    with (
        patch.object(pages_api, "check_agent_access", AsyncMock(return_value=(None, "manage"))),
        patch("app.services.agent_tool_exec.publish.publish_workspace_page", AsyncMock(return_value=refusal)),
        pytest.raises(HTTPException) as error,
    ):
        await pages_api.publish_page(body, _user())
    assert error.value.status_code == status


@pytest.mark.asyncio
async def test_unpublish_page_deletes_row() -> None:
    page = _page()
    delete = AsyncMock()
    with (
        patch.object(pages_api.published_page_dao, "get", AsyncMock(return_value=page)),
        patch.object(pages_api, "check_agent_access", AsyncMock(return_value=(None, "manage"))),
        patch.object(pages_api.published_page_dao, "delete", delete),
    ):
        result = await pages_api.unpublish_page(page.id, _user())
    assert result == {"deleted": True}
    delete.assert_awaited_once_with(record_id=page.id)


def _request(headers: dict[str, str] | None = None) -> Request:
    return Request({"type": "http", "headers": Headers(headers or {}).raw})


async def _render(
    page: SimpleNamespace, storage: StorageBackend, views: AsyncMock, headers: dict[str, str] | None = None
) -> Any:
    with (
        patch.object(pages_api.published_page_dao, "get_by_short_id", AsyncMock(return_value=page)),
        patch.object(pages_api.published_page_dao, "increment_view_count", views),
        patch.object(pages_api, "get_storage_backend", lambda: storage),
    ):
        return await pages_api.render_page(page.short_id, _request(headers))


@pytest.mark.asyncio
async def test_render_page_serves_the_source_bytes_and_counts_one_view() -> None:
    page = _page()
    key = f"{page.agent_id}/{page.source_path}"
    html = "<title>Caf\u00e9</title><p>\u65e5\u672c</p>".encode()
    storage, views = RecordingStorage({key: html}), AsyncMock()

    response = await _render(page, storage, views)

    assert response.body == html
    assert response.headers["content-security-policy"] == "sandbox allow-scripts allow-forms allow-popups allow-modals"
    assert response.headers["x-content-type-options"] == "nosniff"
    views.assert_awaited_once_with(page.id)
    assert storage.reads == [(key, get_settings().PUBLISHED_PAGE_MAX_BYTES, None)]
    assert storage.whole_reads == []


@pytest.mark.asyncio
async def test_render_page_asks_no_existence_question_for_a_stored_or_a_missing_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, gone = _page(), _page()
    storage = RecordingStorage({f"{page.agent_id}/{page.source_path}": b"<p>x</p>"})
    asked = record_existence_questions(monkeypatch, storage)

    _ = await _render(page, storage, AsyncMock())
    with pytest.raises(HTTPException) as error:
        await _render(gone, storage, AsyncMock())

    assert (error.value.status_code, error.value.detail) == (404, "Source file no longer exists")
    assert asked == []


@pytest.mark.asyncio
async def test_render_page_replaces_bytes_that_are_not_utf8() -> None:
    page = _page()
    key = f"{page.agent_id}/{page.source_path}"

    response = await _render(page, RecordingStorage({key: b"<p>ok\xff</p>"}), AsyncMock())

    assert response.body == "<p>ok\ufffd</p>".encode()


@pytest.mark.asyncio
async def test_render_page_serves_a_source_of_exactly_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "PUBLISHED_PAGE_MAX_BYTES", PAGE_LIMIT)
    page = _page()
    key = f"{page.agent_id}/{page.source_path}"
    html = b"<p>edge</p>".ljust(PAGE_LIMIT, b" ")
    storage, views = RecordingStorage({key: html}), AsyncMock()

    response = await _render(page, storage, views)

    assert response.body == html
    views.assert_awaited_once()
    assert storage.reads == [(key, PAGE_LIMIT, None)]


@pytest.mark.asyncio
async def test_render_page_answers_413_and_counts_no_view_for_a_source_over_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "PUBLISHED_PAGE_MAX_BYTES", PAGE_LIMIT)
    page = _page()
    key = f"{page.agent_id}/{page.source_path}"
    storage, views = RecordingStorage({key: b"x" * (PAGE_LIMIT + 1)}), AsyncMock()

    with pytest.raises(HTTPException) as error:
        await _render(page, storage, views)

    assert error.value.status_code == 413
    views.assert_not_awaited()
    assert storage.reads == [(key, PAGE_LIMIT, None)]
    assert storage.whole_reads == []


def _assert_revalidated(response: Any) -> None:
    """The headers a 200 and a 304 share: a weak tag the browser must ask with each time, and the sandbox."""
    assert response.headers["etag"].startswith('W/"')
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-security-policy"] == "sandbox allow-scripts allow-forms allow-popups allow-modals"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.fixture
def local_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, LocalStorageBackend, Path]:
    """A page of `<p>first</p>` on local storage, where asking for the file or for its hash fails the test."""
    page = _page()
    source = tmp_path / f"{page.agent_id}/{page.source_path}"
    source.parent.mkdir(parents=True)
    _ = source.write_bytes(b"<p>first</p>")
    storage = LocalStorageBackend(str(tmp_path))
    for question in ("exists", "is_file", "get_version", "get_version_bounded", "read_snapshot_bounded"):
        monkeypatch.setattr(storage, question, AsyncMock(side_effect=AssertionError(question)))
    return page, storage, source


@pytest.mark.asyncio
async def test_render_page_answers_304_for_an_unchanged_local_page_and_sends_an_edited_one(
    monkeypatch: pytest.MonkeyPatch, local_page: tuple[SimpleNamespace, LocalStorageBackend, Path]
) -> None:
    page, storage, source = local_page
    views = AsyncMock()

    first = await _render(page, storage, views)
    info = source.stat()
    held = {"If-None-Match": first.headers["etag"]}
    with monkeypatch.context() as unread:
        unread.setattr(pages_api, "read_bounded", Mock(side_effect=AssertionError("an unchanged page was read")))
        unchanged = await _render(page, storage, views, held)
    views_before_the_edit = views.await_count
    _ = source.write_bytes(b"<p>second, longer</p>")
    edited = await _render(page, storage, views, held)

    assert (first.status_code, first.body) == (200, b"<p>first</p>")
    assert first.headers["etag"] == f'W/"{info.st_mtime_ns:x}-{info.st_size:x}"'
    assert (unchanged.status_code, unchanged.body) == (304, b"")
    assert unchanged.headers["etag"] == first.headers["etag"]
    assert views_before_the_edit == 2
    assert (edited.status_code, edited.body) == (200, b"<p>second, longer</p>")
    assert edited.headers["etag"] != first.headers["etag"]
    for response in (first, unchanged, edited):
        _assert_revalidated(response)


@pytest.mark.asyncio
async def test_a_local_page_rewritten_while_it_is_read_is_sent_again_on_the_next_view(
    monkeypatch: pytest.MonkeyPatch, local_page: tuple[SimpleNamespace, LocalStorageBackend, Path]
) -> None:
    page, storage, source = local_page
    read = pages_api.read_bounded

    def rewrite_then_read(stream: BinaryIO, max_bytes: int) -> bytes:
        _ = source.write_bytes(b"<p>second, longer</p>")
        return read(stream, max_bytes)

    with monkeypatch.context() as raced:
        raced.setattr(pages_api, "read_bounded", rewrite_then_read)
        first = await _render(page, storage, AsyncMock())
    second = await _render(page, storage, AsyncMock(), {"If-None-Match": first.headers["etag"]})

    assert (second.status_code, second.body) == (200, b"<p>second, longer</p>")


@pytest.fixture
def wire() -> Iterator[S3Server]:
    server = S3Server()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_render_page_behind_s3_sends_one_get_or_one_head_per_view_and_no_listing(
    wire: S3Server, tmp_path: Path
) -> None:
    page, views = _page(), AsyncMock()
    key = f"{page.agent_id}/{page.source_path}"
    primary = S3StorageBackend(
        bucket="bucket", endpoint_url=wire.endpoint, access_key_id="key", secret_access_key="secret"
    )
    storage = FallbackStorageBackend(primary, LocalStorageBackend(str(tmp_path)), promote=False)
    wire.state.objects[key] = b"<p>first</p>"

    first = await _render(page, storage, views)
    first_calls = list(wire.state.calls)
    held = {"If-None-Match": first.headers["etag"]}
    wire.state.calls.clear()
    unchanged = await _render(page, storage, views, held)
    unchanged_calls = list(wire.state.calls)
    wire.state.objects[key] = b"<p>second</p>"
    wire.state.calls.clear()
    edited = await _render(page, storage, views, held)

    assert (first.status_code, first.body, first_calls) == (200, b"<p>first</p>", [("GET", key)])
    assert (unchanged.status_code, unchanged.body, unchanged_calls) == (304, b"", [("HEAD", key)])
    assert unchanged.headers["etag"] == first.headers["etag"]
    assert (edited.status_code, edited.body) == (200, b"<p>second</p>")
    assert wire.state.calls == [("HEAD", key), ("GET", key)]
    assert edited.headers["etag"] != first.headers["etag"]
    assert views.await_count == 3
    for response in (first, unchanged, edited):
        _assert_revalidated(response)


@pytest.fixture(params=["object", "local"])
def stored(request: pytest.FixtureRequest, tmp_path: Path) -> Callable[[dict[str, bytes]], StorageBackend]:
    """Storage that holds the given files: as an object store answers, or on the local disk."""

    def build(files: dict[str, bytes]) -> StorageBackend:
        if request.param == "object":
            return RecordingStorage(files)
        for key, data in files.items():
            (tmp_path / key).parent.mkdir(parents=True)
            _ = (tmp_path / key).write_bytes(data)
        return LocalStorageBackend(str(tmp_path))

    return build


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [None, {"If-None-Match": 'W/"held"'}, {"If-None-Match": "*"}])
async def test_render_page_answers_404_and_counts_no_view_for_a_missing_source(
    stored: Callable[[dict[str, bytes]], StorageBackend], headers: dict[str, str] | None
) -> None:
    views = AsyncMock()

    with pytest.raises(HTTPException) as error:
        await _render(_page(), stored({}), views, headers)

    assert (error.value.status_code, error.value.detail) == (404, "Source file no longer exists")
    views.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unpublished_page_is_gone_for_a_browser_that_still_holds_it(
    stored: Callable[[dict[str, bytes]], StorageBackend],
) -> None:
    page, views = _page(), AsyncMock()
    storage = stored({f"{page.agent_id}/{page.source_path}": b"<p>x</p>"})
    held = await _render(page, storage, views)

    with (
        patch.object(pages_api.published_page_dao, "get_by_short_id", AsyncMock(return_value=None)),
        pytest.raises(HTTPException) as error,
    ):
        await pages_api.render_page(page.short_id, _request({"If-None-Match": held.headers["etag"]}))

    assert (error.value.status_code, error.value.detail) == (404, "Page not found")
    views.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [None, {"If-None-Match": "*"}])
async def test_render_page_answers_413_over_the_limit_whatever_the_browser_holds(
    monkeypatch: pytest.MonkeyPatch,
    stored: Callable[[dict[str, bytes]], StorageBackend],
    headers: dict[str, str] | None,
) -> None:
    monkeypatch.setattr(get_settings(), "PUBLISHED_PAGE_MAX_BYTES", PAGE_LIMIT)
    page, views = _page(), AsyncMock()
    storage = stored({f"{page.agent_id}/{page.source_path}": b"x" * (PAGE_LIMIT + 1)})

    with pytest.raises(HTTPException) as error:
        await _render(page, storage, views, headers)

    assert (error.value.status_code, error.value.detail) == (413, "Page is too large to display")
    views.assert_not_awaited()


@pytest.mark.asyncio
async def test_render_page_answers_409_and_counts_no_view_for_a_source_that_changes_while_it_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, views = _page(), AsyncMock()
    key = f"{page.agent_id}/{page.source_path}"
    storage = RecordingStorage({key: b"<p>x</p>"})
    monkeypatch.setattr(storage, "read_snapshot_bounded", AsyncMock(side_effect=StorageReadChangedError(key)))

    with pytest.raises(HTTPException) as error:
        await _render(page, storage, views)

    assert (error.value.status_code, error.value.detail) == (409, "Page changed while it was being read")
    views.assert_not_awaited()
