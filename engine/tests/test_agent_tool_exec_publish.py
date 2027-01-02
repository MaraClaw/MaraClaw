from __future__ import annotations

import secrets
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
from fastapi import Depends, FastAPI
from pydantic import TypeAdapter
from tests.bounded_read_fakes import RecordingStorage, record_existence_questions

import test_shared_gateway_postgres as shared_fixtures
from app.api import pages as pages_api
from app.config import Settings, get_settings
from app.core.security import get_current_user
from app.dao.published_page_dao import published_page_dao
from app.db.session import bind_crud_connection, transaction
from app.records.published_page import PublishedPageRecord
from app.schemas.content_response_catalog import PublishedPageCursorPage
from app.services import platform_service as platform_module
from app.services.agent_tool_exec import publish
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.storage_runtime import local_contained
from app.services.storage_runtime.base import StorageBackend, StorageVersion
from app.services.storage_runtime.local import LocalStorageBackend
from test_chat_submission_postgres import ReceiptDatabase

receipt_database = shared_fixtures.receipt_database
pooled_database = shared_fixtures.pooled_database

PAGE_LIMIT = 4096


def inserted() -> AsyncMock:
    """A stand-in for ``published_page_dao.create`` that answers with the row its insert would return."""

    async def insert(*, obj_in: Mapping[str, object]) -> PublishedPageRecord:
        return PublishedPageRecord.from_row({"id": uuid.uuid4(), **obj_in})

    return AsyncMock(side_effect=insert)


def patch_publish(
    monkeypatch: pytest.MonkeyPatch,
    storage: StorageBackend,
    *,
    public_base: str = "https://pages.test",
    agent: object | None = None,
    create: AsyncMock | None = None,
    list_pages: AsyncMock | None = None,
) -> AsyncMock:
    monkeypatch.setattr(publish, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(platform_module, "get_settings", lambda: Settings(PUBLIC_BASE_URL=public_base))
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _: "short-id-value")
    get_agent = AsyncMock(return_value=agent)
    create_mock = create or inserted()
    list_mock = list_pages or AsyncMock(return_value=[])
    monkeypatch.setattr(publish.agent_dao, "get", get_agent)
    monkeypatch.setattr(publish.published_page_dao, "create", create_mock)
    monkeypatch.setattr(publish.published_page_dao, "list_for_agent", list_mock)
    return create_mock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "Missing required argument 'path'"),
        ({"path": "workspace/page.txt"}, "Only .html and .htm files can be published"),
    ],
)
async def test_publish_validates_required_html_path(arguments: ToolArguments, expected: str) -> None:
    assert await publish._publish_page(uuid.uuid4(), uuid.uuid4(), Path("unused"), arguments) == expected


@pytest.mark.asyncio
async def test_publish_uses_normalized_agent_key_title_record_commit_and_public_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    tenant_id = uuid.uuid4()
    key = f"{agent_id}/workspace/index.html"
    storage = RecordingStorage({key: b"<TITLE>  Publish me  </TITLE>"})
    create = inserted()
    patch_publish(
        monkeypatch,
        storage,
        agent=SimpleNamespace(tenant_id=tenant_id),
        create=create,
    )

    result = await publish._publish_page(
        agent_id, user_id, Path("compatibility-only"), {"path": "workspace/index.html"}
    )

    assert storage.reads == [(key, publish.TITLE_HEAD_BYTES, 0)]
    assert storage.whole_reads == []
    assert result == (
        "Published successfully!\n\nPublic URL: https://pages.test/p/short-id\n"
        "Title: Publish me\n\nAnyone can access this page without logging in."
    )
    create.assert_awaited_once()
    assert create.await_args is not None
    obj_in = create.await_args.kwargs["obj_in"]
    assert (obj_in["agent_id"], obj_in["user_id"], obj_in["tenant_id"], obj_in["source_path"], obj_in["title"]) == (
        agent_id,
        user_id,
        tenant_id,
        "workspace/index.html",
        "Publish me",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "../victim-agent/page.html",
        "/victim-agent/page.html",
        "workspace//..//victim-agent/page.html",
        "./workspace/page.html",
        r"workspace\..\victim-agent\page.html",
        r"C:\victim-agent\page.html",
    ],
)
async def test_publish_rejects_unsafe_paths_before_storage_access(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    storage = RecordingStorage({})
    backend_calls: list[str] = []

    def get_storage() -> RecordingStorage:
        backend_calls.append("called")
        return storage

    monkeypatch.setattr(publish, "get_storage_backend", get_storage)

    assert (
        await publish._publish_page(uuid.uuid4(), uuid.uuid4(), Path("unused"), {"path": path})
        == f"Invalid path: {path}"
    )
    assert backend_calls == []
    assert storage.reads == []


@pytest.mark.parametrize(
    "path",
    [
        "enterprise_info/index.html",
        "enterprise_info//index.html",
        r"enterprise_info\index.html",
        "Enterprise_Info/index.html",
    ],
)
async def test_publish_refuses_company_information_before_it_reads_it(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    agent_id = uuid.uuid4()
    storage = RecordingStorage({f"{agent_id}/enterprise_info/index.html": b"for the company only"})
    create = AsyncMock()
    monkeypatch.setattr(publish, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(publish, "published_page_dao", SimpleNamespace(create=create))

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": path})

    assert result == f"{path} is shared company information, which cannot be published"
    assert storage.reads == []
    create.assert_not_awaited()


async def test_publish_accepts_a_folder_of_the_workspace_that_only_shares_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = uuid.uuid4()
    storage = RecordingStorage({f"{agent_id}/workspace/enterprise_info/index.html": b"<title>Mine</title>"})
    create = AsyncMock(return_value=SimpleNamespace(short_id="abc", title="Mine"))
    monkeypatch.setattr(publish, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(publish, "agent_dao", SimpleNamespace(get=AsyncMock(return_value=None)))
    monkeypatch.setattr(publish, "published_page_dao", SimpleNamespace(create=create))

    _ = await publish.publish_workspace_page(agent_id, uuid.uuid4(), "workspace/enterprise_info/index.html")

    create.assert_awaited_once()


@pytest.mark.asyncio
async def test_publish_asks_once_whether_the_source_is_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid.uuid4()
    key, gone_key = f"{agent_id}/workspace/index.html", f"{agent_id}/workspace/missing.html"
    storage = RecordingStorage({key: b"<title>T</title>"})
    patch_publish(monkeypatch, storage, agent=SimpleNamespace(tenant_id=uuid.uuid4()))
    asked = record_existence_questions(monkeypatch, storage)

    _ = await publish.publish_workspace_page(agent_id, uuid.uuid4(), "workspace/index.html")
    missing = await publish.publish_workspace_page(agent_id, uuid.uuid4(), "workspace/missing.html")

    assert missing == "File not found: workspace/missing.html"
    assert asked == [("is_file", key), ("is_file", gone_key)]


@pytest.mark.asyncio
async def test_publish_missing_storage_and_tenant_failure_are_nonfatal_with_filename_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = uuid.uuid4()
    create = inserted()
    patch_publish(monkeypatch, RecordingStorage({}), create=create)
    missing = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/missing.html"})
    assert missing == "File not found: workspace/missing.html"

    key = f"{agent_id}/workspace/fallback.html"
    storage = RecordingStorage({key: b"<body>No title</body>"})
    create2 = inserted()
    get_agent = AsyncMock(side_effect=RuntimeError("tenant down"))
    monkeypatch.setattr(publish.agent_dao, "get", get_agent)
    monkeypatch.setattr(publish.published_page_dao, "create", create2)
    monkeypatch.setattr(publish, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(platform_module, "get_settings", lambda: Settings(PUBLIC_BASE_URL=""))
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _: "short-id-value")

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/fallback.html"})

    assert "Public URL: /p/short-id" in result
    assert "PUBLIC_BASE_URL is not configured" in result
    assert create2.await_args is not None
    obj_in = create2.await_args.kwargs["obj_in"]
    assert obj_in["tenant_id"] is None
    assert obj_in["title"] == "fallback"


@pytest.mark.asyncio
async def test_list_published_pages_formats_ordered_pages_and_empty_result(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid.uuid4()
    pages = [
        SimpleNamespace(short_id="new", title="Newest", source_path="workspace/new.html", view_count=2),
        SimpleNamespace(short_id="old", title=None, source_path="workspace/old.html", view_count=1),
    ]
    patch_publish(
        monkeypatch,
        RecordingStorage({}),
        list_pages=AsyncMock(return_value=pages),
    )

    listed = await publish._list_published_pages(agent_id)
    assert listed == (
        "Published pages (2 total):\n\n- Newest\n  URL: https://pages.test/p/new\n"
        "  Source: workspace/new.html\n  Views: 2\n\n- Untitled\n"
        "  URL: https://pages.test/p/old\n  Source: workspace/old.html\n  Views: 1\n"
    )

    patch_publish(monkeypatch, RecordingStorage({}), list_pages=AsyncMock(return_value=[]))
    assert await publish._list_published_pages(agent_id) == "No published pages yet."


@pytest.mark.asyncio
async def test_publish_facade_defers_and_preserves_workspace_and_arguments_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.services import agent_tools

    publish_page = AsyncMock(return_value="published")
    list_pages = AsyncMock(return_value="listed")
    monkeypatch.setattr(publish, "_publish_page", publish_page)
    monkeypatch.setattr(publish, "_list_published_pages", list_pages)

    agent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    arguments: ToolArguments = {"path": "workspace/index.html"}

    assert await agent_tools._publish_page(agent_id, user_id, tmp_path, arguments) == "published"
    assert await agent_tools._list_published_pages(agent_id) == "listed"
    publish_page.assert_awaited_once_with(agent_id, user_id, tmp_path, arguments)
    list_pages.assert_awaited_once_with(agent_id)


@pytest.mark.asyncio
async def test_list_published_pages_uses_relative_links_when_base_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [SimpleNamespace(short_id="page", title="Page", source_path="page.html", view_count=0)]
    patch_publish(monkeypatch, RecordingStorage({}), public_base="", list_pages=AsyncMock(return_value=pages))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://unowned.example")

    listed = await publish._list_published_pages(uuid.uuid4())

    assert "URL: /p/page" in listed
    assert "PUBLIC_BASE_URL" in listed
    assert "https://" not in listed


def published_title(create: AsyncMock) -> str:
    assert create.await_args is not None
    title = create.await_args.kwargs["obj_in"]["title"]
    assert isinstance(title, str)
    return title


@pytest.mark.asyncio
async def test_publish_takes_the_title_from_the_head_of_a_large_file(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid.uuid4()
    key = f"{agent_id}/workspace/big.html"
    page = "<title>Big \u20ac page</title>".encode().ljust(publish.TITLE_HEAD_BYTES * 8, b" ")
    storage = RecordingStorage({key: page})
    create = patch_publish(monkeypatch, storage)

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/big.html"})

    assert result.startswith("Published successfully")
    assert published_title(create) == "Big \u20ac page"
    assert storage.reads == [(key, publish.TITLE_HEAD_BYTES, 0)]
    assert storage.whole_reads == []


@pytest.mark.asyncio
async def test_publish_ignores_a_title_that_ends_after_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_id = uuid.uuid4()
    key = f"{agent_id}/workspace/late.html"
    storage = RecordingStorage({key: b"<title>" + b"t" * publish.TITLE_HEAD_BYTES + b"</title>"})
    create = patch_publish(monkeypatch, storage)

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/late.html"})

    assert result.startswith("Published successfully")
    assert published_title(create) == "late"
    assert storage.reads == [(key, publish.TITLE_HEAD_BYTES, 0)]


@pytest.mark.asyncio
async def test_publish_keeps_the_title_when_a_character_is_cut_at_the_end_of_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = uuid.uuid4()
    key = f"{agent_id}/workspace/cut.html"
    title = "<title>\u00dcn\u00ef</title>".encode()
    page = title.ljust(publish.TITLE_HEAD_BYTES - 1, b" ") + "\u20ac".encode() + b"<p>after</p>"
    create = patch_publish(monkeypatch, RecordingStorage({key: page}))

    await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/cut.html"})

    assert published_title(create) == "\u00dcn\u00ef"


@pytest.mark.asyncio
async def test_publish_refuses_a_file_over_the_limit_before_reading_it_or_creating_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "PUBLISHED_PAGE_MAX_BYTES", PAGE_LIMIT)
    agent_id = uuid.uuid4()
    key = f"{agent_id}/workspace/huge.html"
    storage = RecordingStorage({key: b"x" * (PAGE_LIMIT + 1)})
    create = patch_publish(monkeypatch, storage)

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/huge.html"})

    assert result.startswith(publish.PAGE_TOO_LARGE_PREFIX)
    assert "workspace/huge.html" in result
    assert str(PAGE_LIMIT) in result
    create.assert_not_awaited()
    assert storage.reads == []


@pytest.mark.asyncio
async def test_publish_refuses_an_oversized_local_page_without_reading_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(get_settings(), "PUBLISHED_PAGE_MAX_BYTES", PAGE_LIMIT)
    agent_id = uuid.uuid4()
    source = tmp_path / str(agent_id) / "workspace" / "huge.html"
    source.parent.mkdir(parents=True)
    with source.open("wb") as stream:
        _ = stream.truncate(100_000_000)
    create = patch_publish(monkeypatch, LocalStorageBackend(str(tmp_path)))
    monkeypatch.setattr(local_contained, "FileIO", lambda *_args, **_kwargs: pytest.fail("the page was read"))

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/huge.html"})

    assert result == f"{publish.PAGE_TOO_LARGE_PREFIX}: workspace/huge.html (limit {PAGE_LIMIT} bytes)"
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", [False, True])
async def test_publish_answers_not_found_for_a_page_that_is_gone_or_a_folder_by_the_size_check(
    monkeypatch: pytest.MonkeyPatch, folder: bool
) -> None:
    agent_id = uuid.uuid4()
    key = f"{agent_id}/workspace/index.html"
    storage = RecordingStorage({key: b"<title>T</title>"})
    create = patch_publish(monkeypatch, storage)
    version = StorageVersion(key=key, exists=folder, is_dir=folder)
    monkeypatch.setattr(storage, "get_version_bounded", AsyncMock(return_value=version))

    result = await publish.publish_workspace_page(agent_id, uuid.uuid4(), "workspace/index.html")

    assert result == "File not found: workspace/index.html"
    create.assert_not_awaited()
    assert storage.reads == []


@pytest.mark.asyncio
async def test_publish_accepts_a_file_of_exactly_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "PUBLISHED_PAGE_MAX_BYTES", PAGE_LIMIT)
    agent_id = uuid.uuid4()
    key = f"{agent_id}/workspace/edge.html"
    storage = RecordingStorage({key: b"<title>Edge</title>".ljust(PAGE_LIMIT, b" ")})
    create = patch_publish(monkeypatch, storage)

    result = await publish._publish_page(agent_id, uuid.uuid4(), Path("unused"), {"path": "workspace/edge.html"})

    assert result.startswith("Published successfully")
    assert published_title(create) == "Edge"


# Published shelf on real PostgreSQL: keyset paging through the route, the publish POST's own row, manage-only writes.

OLDEST_TIE = datetime(2020, 1, 6, 9, 30, 0, 123456, tzinfo=UTC)
SHELF_PAGE = TypeAdapter(PublishedPageCursorPage)
SHELF_SIZE = 24
TIE_GROUP = 5


@dataclass(frozen=True, slots=True)
class Shelf:
    db: ReceiptDatabase
    client: httpx.AsyncClient
    storage: LocalStorageBackend
    other_agent_id: uuid.UUID

    @property
    def agent_id(self) -> uuid.UUID:
        return self.db.agent.id


@pytest.fixture
async def shelf(
    pooled_database: ReceiptDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[Shelf]:
    """The pages routers as the app mounts them, on an isolated schema, with local storage and a second owned agent."""
    db = pooled_database
    root = tmp_path / "storage"
    storage = LocalStorageBackend(str(root))
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(root))
    monkeypatch.setattr(publish, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(pages_api, "get_storage_backend", lambda: storage)
    monkeypatch.setattr(platform_module, "get_settings", lambda: Settings(PUBLIC_BASE_URL="https://pages.test"))
    other_agent_id = uuid.uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO agents (id, name, creator_id, role_description, max_triggers, min_poll_interval_min, "
            "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
            "VALUES (%(id)s, 'Other shelf', %(user)s, '', 20, 5, 5, 'private', 'use', 240)",
            {"id": other_agent_id, "user": db.user.id},
        )
    app = FastAPI()
    app.include_router(pages_api.router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
    app.include_router(pages_api.publish_router, prefix="/api")
    app.include_router(pages_api.public_router)
    app.dependency_overrides[get_current_user] = lambda: db.user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield Shelf(db, client, storage, other_agent_id)


async def seed_shelf(db: ReceiptDatabase, agent_id: uuid.UUID, count: int = SHELF_SIZE) -> list[str]:
    """Insert ``count`` rows whose timestamps tie in groups of five, one microsecond apart; ids newest first."""
    rows = [(uuid.uuid4(), OLDEST_TIE + timedelta(microseconds=index // TIE_GROUP)) for index in range(count)]
    async with transaction(db.first):
        for page_id, created_at in rows:
            await db.first.execute(
                "INSERT INTO published_pages (id, short_id, agent_id, user_id, source_path, title, view_count, "
                "created_at) VALUES (%(id)s, %(short_id)s, %(agent_id)s, %(user_id)s, %(path)s, 'Seeded', 0, %(at)s)",
                {
                    "id": page_id,
                    "short_id": page_id.hex[:16],
                    "agent_id": agent_id,
                    "user_id": db.user.id,
                    "path": f"workspace/{page_id.hex}.html",
                    "at": created_at,
                },
            )
    return [str(page_id) for page_id, _ in sorted(rows, key=lambda row: (row[1], row[0]), reverse=True)]


async def read_shelf(
    shelf: Shelf, agent_id: uuid.UUID, *, limit: int, cursor: str | None = None, pages: int | None = None
) -> tuple[list[list[str]], str | None]:
    """Follow ``next_cursor`` for ``pages`` pages (to the end when None); return each page's ids and the last cursor."""
    read: list[list[str]] = []
    while pages is None or len(read) < pages:
        params = {"agent_id": str(agent_id), "limit": str(limit)} | ({} if cursor is None else {"cursor": cursor})
        response = await shelf.client.get("/api/pages/page", params=params)
        assert response.status_code == 200, response.text
        body = SHELF_PAGE.validate_python(response.json())
        assert len(body["items"]) <= limit
        read.append([item["id"] for item in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    return read, cursor


async def publish_path(shelf: Shelf, path: str) -> httpx.Response:
    return await shelf.client.post("/api/pages/", json={"agent_id": str(shelf.agent_id), "path": path})


def flat(pages: list[list[str]]) -> list[str]:
    return [page_id for page in pages for page_id in page]


async def test_the_shelf_pages_tied_timestamps_newest_first_with_each_row_exactly_once(shelf: Shelf) -> None:
    # Given 24 rows of one agent in tied groups of five, and rows of another agent
    expected = await seed_shelf(shelf.db, shelf.agent_id)
    _ = await seed_shelf(shelf.db, shelf.other_agent_id, 3)

    # When the shelf is read four rows at a time
    pages, last_cursor = await read_shelf(shelf, shelf.agent_id, limit=4)

    # Then every page is bounded, the pages cut through tie groups, and each row comes once in (created_at, id) order
    assert [len(page) for page in pages] == [4] * 6
    assert flat(pages) == expected
    assert last_cursor is None


async def test_publishing_and_unpublishing_after_later_pages_neither_duplicates_nor_drops_a_row(shelf: Shelf) -> None:
    # Given three pages of the shelf already read
    expected = await seed_shelf(shelf.db, shelf.agent_id)
    seen, cursor = await read_shelf(shelf, shelf.agent_id, limit=4, pages=3)
    assert flat(seen) == expected[:12]
    assert cursor is not None

    # When three pages are published and two seen rows (the cursor's anchor among them) and one unseen row unpublished
    published: list[str] = []
    for name in ("one", "two", "three"):
        await shelf.storage.write_bytes(f"{shelf.agent_id}/workspace/new/{name}.html", b"<title>New</title>")
        response = await publish_path(shelf, f"workspace/new/{name}.html")
        assert response.status_code == 200, response.text
        published.append(response.json()["id"])
    gone = {expected[5], expected[11], expected[15]}
    for page_id in gone:
        assert (await shelf.client.delete(f"/api/pages/{page_id}")).status_code == 200

    # Then the old cursor continues with exactly the remaining older rows, and a fresh read holds every row once
    rest, _ = await read_shelf(shelf, shelf.agent_id, limit=4, cursor=cursor)
    assert flat(rest) == [page_id for page_id in expected[12:] if page_id not in gone]
    fresh = flat((await read_shelf(shelf, shelf.agent_id, limit=4))[0])
    assert sorted(fresh[:3]) == sorted(published)
    assert fresh[3:] == [page_id for page_id in expected if page_id not in gone]


async def test_a_shelf_cursor_only_continues_the_agent_that_issued_it(shelf: Shelf) -> None:
    # Given a cursor issued for the first agent's shelf
    _ = await seed_shelf(shelf.db, shelf.agent_id, 6)
    _ = await seed_shelf(shelf.db, shelf.other_agent_id, 6)
    _, cursor = await read_shelf(shelf, shelf.agent_id, limit=2, pages=1)
    assert cursor is not None

    # When it is replayed for the other agent, altered, or the limit leaves its bounds
    foreign = await shelf.client.get(
        "/api/pages/page", params={"agent_id": str(shelf.other_agent_id), "limit": "2", "cursor": cursor}
    )
    altered = [
        await shelf.client.get(
            "/api/pages/page", params={"agent_id": str(shelf.agent_id), "limit": "2", "cursor": value}
        )
        for value in ("not a cursor", f"{cursor}=", cursor[:-3])
    ]
    unbounded = [
        await shelf.client.get("/api/pages/page", params={"agent_id": str(shelf.agent_id), "limit": limit})
        for limit in ("0", "101")
    ]

    # Then nothing is read for the wrong agent and every malformed position or limit is refused
    assert foreign.status_code == 400, foreign.text
    assert [response.status_code for response in altered] == [400, 400, 400]
    assert [response.status_code for response in unbounded] == [422, 422]


async def test_two_concurrent_publications_of_one_path_each_answer_with_their_own_row(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two publications of one file whose inserts both commit before either request answers
    await shelf.storage.write_bytes(f"{shelf.agent_id}/workspace/race.html", b"<title>Race</title>")
    created: list[str] = []
    both_inserted = anyio.Event()
    insert = published_page_dao.create

    async def insert_then_wait_for_the_other(*, obj_in: Mapping[str, object]) -> PublishedPageRecord:
        record = await insert(obj_in=obj_in)
        created.append(str(record.id))
        if len(created) == 2:
            both_inserted.set()
        with anyio.fail_after(10):
            await both_inserted.wait()
        return record

    monkeypatch.setattr(published_page_dao, "create", insert_then_wait_for_the_other)
    answers: list[httpx.Response] = []

    async def publish_race() -> None:
        answers.append(await publish_path(shelf, "workspace/race.html"))

    # When both run concurrently
    async with anyio.create_task_group() as group:
        group.start_soon(publish_race)
        group.start_soon(publish_race)

    # Then each answer is the row its own insert created
    assert [answer.status_code for answer in answers] == [200, 200]
    bodies = [answer.json() for answer in answers]
    assert len({body["id"] for body in bodies}) == 2
    assert sorted(body["id"] for body in bodies) == sorted(created)
    listed = (await shelf.client.get("/api/pages/page", params={"agent_id": str(shelf.agent_id)})).json()["items"]
    assert sorted((row["id"], row["short_id"]) for row in listed) == sorted(
        (body["id"], body["short_id"]) for body in bodies
    )


async def test_use_access_reads_the_shelf_but_cannot_publish_or_unpublish(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a shelf and a member whose access to the agent is use only
    expected = await seed_shelf(shelf.db, shelf.agent_id, 3)
    await shelf.storage.write_bytes(f"{shelf.agent_id}/workspace/use.html", b"<p>use</p>")
    monkeypatch.setattr(pages_api, "check_agent_access", AsyncMock(return_value=(shelf.db.agent, "use")))

    # When the member publishes and unpublishes
    published = await publish_path(shelf, "workspace/use.html")
    unpublished = await shelf.client.delete(f"/api/pages/{expected[0]}")

    # Then both writes are refused and the shelf is unchanged
    assert (published.status_code, unpublished.status_code) == (403, 403)
    assert (await read_shelf(shelf, shelf.agent_id, limit=10))[0] == [expected]


async def test_a_folder_page_is_served_publicly_and_a_root_file_is_still_refused(shelf: Shelf) -> None:
    # Given the same HTML at the agent root and inside a workspace folder
    html = "<title>Site</title><p>caf\u00e9</p>".encode()
    await shelf.storage.write_bytes(f"{shelf.agent_id}/index.html", html)
    await shelf.storage.write_bytes(f"{shelf.agent_id}/workspace/site/index.html", html)

    # When both are published and the folder page is opened twice at its public URL
    root = await publish_path(shelf, "index.html")
    contained = await publish_path(shelf, "workspace/site/index.html")
    page = contained.json()
    served = await shelf.client.get(page["url"])
    unchanged = await shelf.client.get(page["url"], headers={"If-None-Match": served.headers["etag"]})

    # Then the root file stays unreachable, the folder page answers with its own row and /p serves it unchanged,
    # without a body to a browser that holds it; both views are counted
    assert root.status_code == 404
    assert contained.status_code == 200, contained.text
    assert (page["source_path"], page["title"], page["view_count"], page["url"]) == (
        "workspace/site/index.html",
        "Site",
        0,
        f"/p/{page['short_id']}",
    )
    assert served.status_code == 200
    assert served.content == html
    assert served.headers["content-security-policy"] == "sandbox allow-scripts allow-forms allow-popups allow-modals"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert (unchanged.status_code, unchanged.content) == (304, b"")
    listed = (await shelf.client.get("/api/pages/page", params={"agent_id": str(shelf.agent_id)})).json()
    assert [(row["id"], row["view_count"]) for row in listed["items"]] == [(page["id"], 2)]
    assert listed["next_cursor"] is None
