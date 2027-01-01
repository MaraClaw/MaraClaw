import asyncio
import base64
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import override
from unittest.mock import AsyncMock, Mock

import anyio
import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api import files
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.core.thread_slots import SlotsBusyError
from app.records.agent import AgentRecord
from app.records.user import UserRecord
from app.services.agent_manager import AgentManager
from app.services.document_parser import MAX_INPUT_BYTES, OwnedDocumentInput
from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    MaterializedFile,
    StorageBackend,
    StorageEntry,
    StoragePage,
    StorageVersion,
)
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from materialize_fixtures import GatedObject, Pause, temp_files, temp_root
from s3_wire_server import S3Server, S3State
from upload_body_fixtures import assert_multipart_ceiling_refuses

__all__ = ["temp_root"]


class _FakeDb:
    def close(self):
        return None


class PrefixOnlyStorage(StorageBackend):
    def __init__(self, objects: dict[str, bytes] | None = None):
        self.objects: dict[str, bytes] = dict(objects or {})

    @override
    async def exists(self, key: str) -> bool:
        return key in self.objects

    @override
    async def is_file(self, key: str) -> bool:
        return key in self.objects

    @override
    async def is_dir(self, key: str) -> bool:
        prefix = key.rstrip("/") + "/"
        return any(existing.startswith(prefix) for existing in self.objects)

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        prefix = key.rstrip("/") + "/"
        entries_by_name: dict[str, StorageEntry] = {}
        for existing, data in self.objects.items():
            if not existing.startswith(prefix):
                continue
            rest = existing.removeprefix(prefix)
            name, _, tail = rest.partition("/")
            token = "" if tail else f"v:{len(data)}"
            entries_by_name[name] = StorageEntry(
                name=name,
                key=f"{prefix}{name}",
                is_dir=bool(tail),
                size=0 if tail else len(data),
                version_id=token,
                etag=token,
                content_hash=token,
            )
        return sorted(entries_by_name.values(), key=lambda entry: (not entry.is_dir, entry.name))

    @override
    async def read_bytes(self, key: str) -> bytes:
        return self.objects[key]

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.objects[key] = data

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if key in self.objects:
            return ConditionalWriteResult(ok=False, conflict=True)
        self.objects[key] = data
        return ConditionalWriteResult(ok=True)

    @override
    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    @override
    async def delete_tree(self, key: str) -> None:
        prefix = key.rstrip("/") + "/"
        for existing in list(self.objects):
            if existing.startswith(prefix):
                self.objects.pop(existing, None)

    @override
    async def stat(self, key: str) -> StorageEntry:
        if key not in self.objects:
            raise FileNotFoundError(key)
        return StorageEntry(name=key.rsplit("/", 1)[-1], key=key, is_dir=False, size=len(self.objects[key]))

    @override
    async def get_version(self, key: str) -> StorageVersion:
        if key not in self.objects:
            return StorageVersion(key=key, exists=False, is_dir=False)
        token = f"v:{len(self.objects[key])}"
        return StorageVersion(
            key=key,
            exists=True,
            is_dir=False,
            size=len(self.objects[key]),
            version_id=token,
            etag=token,
            content_hash=token,
        )


@pytest.fixture
async def unused_db_session() -> AsyncIterator[_FakeDb]:
    session = _FakeDb()
    try:
        yield session
    finally:
        session.close()


def make_user() -> UserRecord:
    return UserRecord(
        id=uuid.uuid4(), display_name="Storage User", role=UserRole.MEMBER, tenant_id=None, is_active=True
    )


def make_agent(agent_id: uuid.UUID, creator_id: uuid.UUID) -> AgentRecord:
    return AgentRecord(id=agent_id, name="Storage Agent", creator_id=creator_id)


async def allow_access(user, agent_id: uuid.UUID):
    return make_agent(agent_id, user.id), "manage"


@pytest.mark.parametrize(
    ("path", "first_handler_step"),
    [
        pytest.param(
            "/api/agents/00000000-0000-0000-0000-000000000001/files/upload", "check_agent_access", id="workspace"
        ),
        pytest.param("/api/enterprise/knowledge-base/upload", "_upload_filename", id="enterprise"),
    ],
)
@pytest.mark.parametrize("declared_length", [True, False], ids=["declared", "chunked"])
async def test_workspace_and_enterprise_ceilings_refuse_before_parsing_or_authorizing(
    monkeypatch: pytest.MonkeyPatch, path: str, first_handler_step: str, declared_length: bool
) -> None:
    await assert_multipart_ceiling_refuses(
        monkeypatch, path, MAX_INPUT_BYTES, files, first_handler_step, declared_length
    )


async def test_in_limit_chunked_enterprise_upload_reaches_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    user = UserRecord(id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.ORG_ADMIN)
    storage = PrefixOnlyStorage()
    monkeypatch.setattr(files, "get_storage_backend", lambda: storage)
    app = FastAPI()
    app.include_router(files.enterprise_kb_router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: user

    async def chunks() -> AsyncIterator[bytes]:
        yield b'--kb\r\nContent-Disposition: form-data; name="file"; filename="guide.bin"\r\n\r\n'
        yield b"enterprise guide"
        yield b"\r\n--kb--\r\n"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/enterprise/knowledge-base/upload",
            headers={"Content-Type": "multipart/form-data; boundary=kb"},
            content=chunks(),
        )
    assert response.status_code == 200
    assert response.json()["size"] == len(b"enterprise guide")
    assert response.json()["path"] == "guide.bin"
    assert storage.objects == {f"enterprise_info_{user.tenant_id}/guide.bin": b"enterprise guide"}


@pytest.mark.asyncio
async def test_list_files_hides_focus_file_from_agent_root(monkeypatch, unused_db_session: object):
    agent_id = uuid.uuid4()
    storage = PrefixOnlyStorage({f"{agent_id}/focus.md": b"# Focus\n"})
    monkeypatch.setattr(files, "get_storage_backend", lambda: storage)

    monkeypatch.setattr(files, "check_agent_access", allow_access)
    user = make_user()

    result = await files.list_files(agent_id, path="", current_user=user)

    assert result == []


@pytest.mark.asyncio
async def test_list_files_allows_empty_agent_root(monkeypatch, unused_db_session: object):
    agent_id = uuid.uuid4()
    monkeypatch.setattr(files, "get_storage_backend", lambda: PrefixOnlyStorage())

    monkeypatch.setattr(files, "check_agent_access", allow_access)
    user = make_user()

    assert await files.list_files(agent_id, path="", current_user=user) == []


@pytest.mark.asyncio
async def test_read_file_rejects_database_backed_focus_file(monkeypatch, unused_db_session: object):
    agent_id = uuid.uuid4()
    storage = PrefixOnlyStorage({f"{agent_id}/focus.md": b"# Focus\n"})
    monkeypatch.setattr(files, "get_storage_backend", lambda: storage)

    monkeypatch.setattr(files, "check_agent_access", allow_access)
    user = make_user()

    with pytest.raises(HTTPException) as exc:
        await files.read_file(agent_id, path="focus.md", current_user=user)

    assert exc.value.status_code == 410
    assert exc.value.detail == "Focus is stored in the system database. Use the Focus API."


@pytest.mark.asyncio
async def test_agent_manager_fills_missing_files_in_s3_prefix_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unused_db_session: object
) -> None:
    agent_id = uuid.uuid4()
    storage = PrefixOnlyStorage({f"{agent_id}/soul.md": b"existing"})
    template_dir = tmp_path / "template"
    workspace_dir = template_dir / "workspace"
    workspace_dir.mkdir(parents=True)
    (template_dir / "soul.md").write_bytes(b"replacement")
    (workspace_dir / "notes.txt").write_bytes(b"workspace fixture")
    creator = make_user()

    async def get_creator(_creator_id: uuid.UUID) -> UserRecord:
        return creator

    monkeypatch.setattr("app.services.agent_workspace.get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.agent_workspace.user_dao.get", get_creator)
    monkeypatch.setattr("app.services.agent_manager.settings.STORAGE_LOCAL_ROOT", str(tmp_path / "local"))
    monkeypatch.setattr("app.services.agent_manager.settings.AGENT_TEMPLATE_DIR", str(template_dir))

    manager = AgentManager()
    agent = make_agent(agent_id, creator.id)

    await manager.initialize_agent_files(agent=agent)

    assert storage.objects[f"{agent_id}/soul.md"] == b"existing"
    assert storage.objects[f"{agent_id}/workspace/notes.txt"] == b"workspace fixture"


@pytest.mark.asyncio
async def test_agent_manager_materializes_s3_prefix_directory(monkeypatch, tmp_path):
    agent_id = uuid.uuid4()
    storage = PrefixOnlyStorage(
        {
            f"{agent_id}/soul.md": b"# Soul\n",
            f"{agent_id}/memory/memory.md": b"# Memory\n",
        }
    )

    async def materialize(key: str) -> MaterializedFile:
        source = tmp_path / "objects" / key
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(storage.objects[key])
        return MaterializedFile(source, owned=True)

    monkeypatch.setattr(storage, "materialize", materialize)
    monkeypatch.setattr("app.services.agent_manager.get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.agent_manager.settings.STORAGE_LOCAL_ROOT", str(tmp_path))

    manager = AgentManager()

    agent_dir = await manager._materialize_agent_dir(agent_id)

    assert (agent_dir / "soul.md").read_text(encoding="utf-8") == "# Soul\n"
    assert (agent_dir / "memory" / "memory.md").read_text(encoding="utf-8") == "# Memory\n"


TENANT_ID = uuid.uuid4()


def make_tenant_user() -> UserRecord:
    return UserRecord(
        id=uuid.uuid4(), display_name="Tenant User", role=UserRole.MEMBER, tenant_id=TENANT_ID, is_active=True
    )


async def read_pages(agent_id: uuid.UUID, user: UserRecord, *, path: str = "", limit: int) -> list[files.FileInfoPage]:
    pages: list[files.FileInfoPage] = []
    cursor: str | None = None
    while True:
        page = await files.list_files_page(agent_id, path=path, limit=limit, cursor=cursor, current_user=user)
        pages.append(page)
        cursor = page.next_cursor
        if cursor is None:
            return pages


@pytest.fixture
def agent_id(monkeypatch: pytest.MonkeyPatch) -> uuid.UUID:
    monkeypatch.setattr(files, "check_agent_access", allow_access)
    return uuid.uuid4()


def use_storage(monkeypatch: pytest.MonkeyPatch, storage: StorageBackend) -> None:
    monkeypatch.setattr(files, "get_storage_backend", lambda: storage)


async def test_page_fills_past_hidden_entries_and_only_the_first_root_page_has_enterprise_info(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given: hidden names fall inside and at the edge of every page
    names = (
        ".gitkeep",
        "AGENTS.md",
        "agenda.md",
        "HEARTBEAT.md",
        "focus.md",
        "soul.md",
        "state.json",
        "Focus.MD",
        "tasks.json",
        ".openclaw/x",
        "agents/a.sqlite",
        "openclaw.json",
    )
    use_storage(monkeypatch, PrefixOnlyStorage({f"{agent_id}/{name}": b"x" for name in names}))
    # When
    pages = await read_pages(agent_id, make_tenant_user(), limit=2)
    # Then
    assert [[item.name for item in page.items] for page in pages] == [
        ["enterprise_info", "AGENTS.md", "HEARTBEAT.md"],
        ["soul.md", "state.json"],
        ["tasks.json"],
    ]
    assert [page.next_cursor is None for page in pages] == [False, False, True]


async def test_page_crosses_folder_boundaries_in_key_order_without_repeating_a_folder(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    use_storage(
        monkeypatch,
        PrefixOnlyStorage(
            {f"{agent_id}/workspace/{name}": b"x" for name in ("a.txt", "a/x", "a/y", "a0", "b/y/z", "c.txt")}
        ),
    )
    # When
    pages = await read_pages(agent_id, make_user(), path="workspace", limit=2)
    # Then
    rows = [[(item.name, item.is_dir, item.path) for item in page.items] for page in pages]
    assert rows == [
        [("a.txt", False, "workspace/a.txt"), ("a", True, "workspace/a")],
        [("a0", False, "workspace/a0"), ("b", True, "workspace/b")],
        [("c.txt", False, "workspace/c.txt")],
    ]
    assert pages[0].items[0].url == f"/api/agents/{agent_id}/files/download?path=workspace/a.txt"
    assert pages[0].items[1].url is None


async def test_page_lists_a_subfolder_with_paths_relative_to_the_agent(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    use_storage(
        monkeypatch, PrefixOnlyStorage({f"{agent_id}/memory/{name}": b"x" for name in ("a.md", "b.md", "c.md")})
    )
    # When
    pages = await read_pages(agent_id, make_tenant_user(), path="memory", limit=2)
    # Then
    assert [[item.path for item in page.items] for page in pages] == [["memory/a.md", "memory/b.md"], ["memory/c.md"]]


@pytest.mark.parametrize("path", ["", "/", "./", "docs/..", "//"])
async def test_page_treats_every_spelling_of_the_root_as_the_root(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, path: str
):
    # Given
    names = (".gitkeep", "agenda.md", "focus.md", "enterprise_info", "soul.md", "openclaw.json")
    use_storage(monkeypatch, PrefixOnlyStorage({f"{agent_id}/{name}": b"x" for name in names}))
    # When
    page = await files.list_files_page(agent_id, path=path, limit=10, cursor=None, current_user=make_tenant_user())
    # Then
    assert [item.name for item in page.items] == ["enterprise_info", "soul.md"]
    assert page.items[0].path == "enterprise_info"
    assert page.next_cursor is None


async def test_page_lists_enterprise_info_without_the_synthetic_row_or_root_filters(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    root = f"enterprise_info_{TENANT_ID}"
    use_storage(monkeypatch, PrefixOnlyStorage({f"{root}/{name}": b"x" for name in ("focus.md", "kb/a.md", "z.md")}))
    # When
    pages = await read_pages(agent_id, make_tenant_user(), path="enterprise_info", limit=2)
    # Then
    assert [[(item.name, item.path) for item in page.items] for page in pages] == [
        [("focus.md", "enterprise_info/focus.md"), ("kb", "enterprise_info/kb")],
        [("z.md", "enterprise_info/z.md")],
    ]


async def test_page_allows_an_empty_agent_root_and_a_user_without_a_tenant(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    use_storage(monkeypatch, PrefixOnlyStorage())

    page = await files.list_files_page(agent_id, path="", limit=5, cursor=None, current_user=make_user())

    assert (page.items, page.next_cursor) == ([], None)


@pytest.mark.parametrize(("path", "status_code"), [("workspace/missing", 404), ("workspace/notes.md", 400)])
async def test_page_rejects_a_missing_path_and_a_file_path(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, path: str, status_code: int
):
    use_storage(monkeypatch, PrefixOnlyStorage({f"{agent_id}/workspace/notes.md": b"x"}))

    with pytest.raises(HTTPException) as raised:
        _ = await files.list_files_page(agent_id, path=path, limit=5, cursor=None, current_user=make_user())

    assert raised.value.status_code == status_code


async def test_page_cursor_is_refused_for_another_agent_another_path_or_tampering(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    other_agent = uuid.uuid4()
    objects = {f"{agent_id}/{name}": b"x" for name in ("AGENTS.md", "HEARTBEAT.md", "soul.md", "memory/x")} | {
        f"{other_agent}/AGENTS.md": b"x"
    }
    use_storage(monkeypatch, PrefixOnlyStorage(objects))
    user = make_user()
    first = await files.list_files_page(agent_id, path="", limit=1, cursor=None, current_user=user)
    assert first.next_cursor is not None
    attempts = [
        (agent_id, "memory", first.next_cursor),
        (other_agent, "", first.next_cursor),
        (agent_id, "", first.next_cursor[:-2] + "AA"),
        (agent_id, "", "not-a-cursor"),
        (agent_id, "", ""),
    ]
    # When / Then
    for target, path, cursor in attempts:
        with pytest.raises(HTTPException) as raised:
            _ = await files.list_files_page(target, path=path, limit=1, cursor=cursor, current_user=user)
        assert (raised.value.status_code, raised.value.detail) == (400, "Invalid cursor")
    resumed = await files.list_files_page(agent_id, path="/", limit=5, cursor=first.next_cursor, current_user=user)
    assert [item.name for item in resumed.items] == ["HEARTBEAT.md", "memory", "soul.md"]


async def test_page_resumes_through_the_fallback_merge_across_primary_and_legacy(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    primary = PrefixOnlyStorage(
        {f"{agent_id}/{name}": b"new" for name in ("AGENTS.md", "memory/x", "state.json", "focus.md")}
    )
    legacy = PrefixOnlyStorage(
        {
            f"{agent_id}/{name}": b"old!"
            for name in ("AGENTS.md", "memory/y", "soul.md", ".gitkeep", "openclaw.json", ".openclaw/x")
        }
    )
    use_storage(monkeypatch, FallbackStorageBackend(primary, legacy))
    # When
    pages = await read_pages(agent_id, make_user(), limit=2)
    # Then
    assert [[(item.name, item.is_dir) for item in page.items] for page in pages] == [
        [("AGENTS.md", False), ("memory", True)],
        [("soul.md", False), ("state.json", False)],
    ]
    assert pages[0].items[0].size == len(b"new")


async def test_unpaged_listing_still_returns_the_whole_folders_first_listing(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    use_storage(
        monkeypatch,
        PrefixOnlyStorage(
            {
                f"{agent_id}/{name}": b"x"
                for name in ("AGENTS.md", "workspace/x", ".gitkeep", "focus.md", "HEARTBEAT.md", "openclaw.json")
            }
        ),
    )
    # When
    listing = await files.list_files(agent_id, path="", current_user=make_tenant_user())
    # Then
    assert [item.name for item in listing] == ["enterprise_info", "workspace", "AGENTS.md", "HEARTBEAT.md"]


def preview_over_s3(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, name: str, data: bytes, *, pause: Pause = ""
) -> GatedObject:
    source = GatedObject(f"{agent_id}/workspace/{name}", data, pause=pause)
    storage = source.backend(monkeypatch)
    use_storage(monkeypatch, storage)
    monkeypatch.setattr("app.services.storage_runtime.facade.get_storage_backend", lambda: storage)
    return source


async def preview(agent_id: uuid.UUID, name: str) -> dict[str, object]:
    return dict(await files.preview_file(agent_id=agent_id, path=f"workspace/{name}", current_user=make_user()))


async def test_s3_office_preview_parses_a_copy_that_is_gone_once_it_returns(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID
):
    # Given
    source = preview_over_s3(monkeypatch, agent_id, "report.docx", b"docx-bytes")
    inputs_while_parsing: list[bytes] = []

    async def parse(owned: OwnedDocumentInput, filename: str, **_options: object) -> str:
        inputs_while_parsing.append(owned.path.read_bytes())
        return "extracted"

    monkeypatch.setattr(files, "convert_document_input_async", parse)
    # When
    result = await preview(agent_id, "report.docx")
    # Then
    assert result["text"] == "extracted"
    assert inputs_while_parsing == [b"docx-bytes"]
    assert source.get_calls == 1
    assert temp_files(temp_root) == []


async def test_s3_office_preview_releases_its_copy_when_the_parser_raises(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID
):
    # Given
    _ = preview_over_s3(monkeypatch, agent_id, "report.docx", b"docx-bytes")

    async def parse(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("parser crashed")

    monkeypatch.setattr(files, "convert_document_input_async", parse)
    # When / Then
    with pytest.raises(RuntimeError, match="parser crashed"):
        _ = await preview(agent_id, "report.docx")
    assert temp_files(temp_root) == []


async def test_s3_spreadsheet_preview_releases_its_copy_when_extraction_raises(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID
):
    # Given
    _ = preview_over_s3(monkeypatch, agent_id, "report.xlsx", b"xlsx-bytes")

    async def extract(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        raise RuntimeError("extractor crashed")

    monkeypatch.setattr(files, "extract_xlsx_sheets_input_async", extract)
    # When
    result = await preview(agent_id, "report.xlsx")
    # Then
    assert result["text"] == "Preview extraction failed: extractor crashed"
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("name", ["report.docx", "report.xlsx"])
async def test_a_busy_storage_lane_is_not_returned_as_preview_content(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID, name: str
) -> None:
    source = preview_over_s3(monkeypatch, agent_id, name, b"office-bytes")
    storage = files.get_storage_backend()
    is_file = storage.is_file
    checks: list[str] = []

    async def check_sidecar(key: str) -> bool:
        checks.append(key)
        if key.endswith(".md"):
            raise SlotsBusyError
        return await is_file(key)

    async def materialize(_key: str) -> MaterializedFile:
        raise SlotsBusyError

    monkeypatch.setattr(storage, "is_file", check_sidecar)
    if name.endswith(".xlsx"):
        monkeypatch.setattr(storage, "materialize", materialize)

    with pytest.raises(SlotsBusyError):
        _ = await preview(agent_id, name)

    assert len(checks) == (1 if name.endswith(".xlsx") else 2)
    assert source.get_calls == 0
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("name", ["report.docx", "report.xlsx"])
async def test_s3_preview_cancelled_while_parsing_releases_its_copy(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID, name: str
):
    # Given
    _ = preview_over_s3(monkeypatch, agent_id, name, b"office-bytes")
    parsing = asyncio.Event()

    async def parse(*_args: object, **_kwargs: object) -> str:
        parsing.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(files, "convert_document_input_async", parse)
    monkeypatch.setattr(files, "extract_xlsx_sheets_input_async", parse)
    task = asyncio.create_task(preview(agent_id, name))
    await asyncio.wait_for(parsing.wait(), 5)
    assert temp_files(temp_root)
    # When
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Then
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("pause", ["get", "read"])
async def test_s3_preview_cancelled_during_the_copy_leaves_no_file_behind(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID, pause: Pause
):
    # Given
    source = preview_over_s3(monkeypatch, agent_id, "report.docx", b"x" * 200_000, pause=pause)
    task = asyncio.create_task(preview(agent_id, "report.docx"))
    try:
        assert await anyio.to_thread.run_sync(source.blocked.wait, 10)
        # When
        _ = task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        source.release.set()
    # Then: the blocked worker finishes its read, closes the body and removes its own copy
    assert await anyio.to_thread.run_sync(source.closed.wait, 10)
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("name", ["report.docx", "report.pptx", "report.xlsx"])
async def test_s3_office_preview_checks_the_size_before_downloading(
    monkeypatch: pytest.MonkeyPatch, temp_root: Path, agent_id: uuid.UUID, name: str
):
    # Given
    source = preview_over_s3(monkeypatch, agent_id, name, b"small")
    source.reported_size = files.MAX_INPUT_BYTES + 1
    # When
    result = await preview(agent_id, name)
    # Then
    assert str(result["text"]).startswith("Preview extraction failed")
    assert source.get_calls == 0
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("size", [3, 3 * 1024 * 1024])
async def test_s3_binary_preview_reports_the_metadata_size_without_a_full_read(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, size: int
):
    # Given
    source = preview_over_s3(monkeypatch, agent_id, "blob.bin", b"x" * 3)
    source.reported_size = size
    # When
    result = await preview(agent_id, "blob.bin")
    # Then: a sample is read only when the whole object fits in one
    assert result["size"] == size
    assert result["base64_sample"] == (base64.b64encode(b"xxx").decode() if size == 3 else "")
    assert source.get_calls == (1 if size == 3 else 0)


async def test_a_folder_delete_names_the_file_edited_after_the_listing_and_deletes_the_rest(monkeypatch):
    user = make_user()
    agent = make_agent(uuid.uuid4(), user.id)
    folder = f"{agent.id}/workspace/dir"

    class EditsBeforeDelete(PrefixOnlyStorage):
        @override
        async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
            self.objects[f"{folder}/b.txt"] = b"edited after the listing"
            return await super().delete_batch_if_match(versions)

    storage = EditsBeforeDelete({f"{folder}/a.txt": b"a", f"{folder}/b.txt": b"b", f"{folder}/sub/c.txt": b"c"})

    @asynccontextmanager
    async def no_locks(*_args: object, **_kwargs: object) -> AsyncGenerator[None]:
        yield

    async def no_revision(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("app.services.workspace_collaboration.get_storage_backend", lambda: storage)
    monkeypatch.setattr("app.services.workspace_collaboration.workspace_locks", no_locks)
    monkeypatch.setattr(files, "_persist_workspace_revision", no_revision)

    result = await files._delete_workspace_file(user, agent, "workspace/dir", None)

    assert (result.ok, result.rejected_paths) == (False, ["workspace/dir/b.txt"])
    assert set(storage.objects) == {f"{folder}/b.txt"}


CONTENT_LIMIT = 16


@pytest.mark.parametrize("reported", [None, 1])
@pytest.mark.parametrize(
    ("size", "too_large"), [(CONTENT_LIMIT - 1, False), (CONTENT_LIMIT, False), (CONTENT_LIMIT + 1, True)]
)
async def test_s3_content_read_never_pulls_more_than_one_byte_past_the_limit(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, size: int, too_large: bool, reported: int | None
):
    # Given an object whose stated size is the truth or a stale small number
    monkeypatch.setattr(files.settings, "WORKSPACE_FILE_CONTENT_MAX_BYTES", CONTENT_LIMIT)
    source = preview_over_s3(monkeypatch, agent_id, "log.txt", b"x" * size)
    source.reported_size = reported
    # When
    request = files.read_file(agent_id, path="workspace/log.txt", current_user=make_user())
    # Then
    if too_large:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 413
        assert exc.value.detail == {
            "code": "file_too_large",
            "message": f"File is larger than the {CONTENT_LIMIT}-byte limit. Download it instead.",
            "max_bytes": CONTENT_LIMIT,
        }
    else:
        assert (await request).content == "x" * size
    assert all(read is not None and read <= CONTENT_LIMIT + 1 for read in source.read_sizes)


@pytest.mark.parametrize(
    ("data", "binary"),
    [
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", True),
        (b"\xff", True),
        ("café".encode()[:-1], True),
        (b"\xff" * CONTENT_LIMIT, True),
        ("日本 🎉 ï".encode(), False),
    ],
)
async def test_s3_content_read_marks_bytes_that_are_not_utf8_as_binary_with_their_real_size(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, data: bytes, binary: bool
):
    # Given an S3 object holding binary bytes (one exactly at the limit) or multibyte UTF-8 text
    monkeypatch.setattr(files.settings, "WORKSPACE_FILE_CONTENT_MAX_BYTES", CONTENT_LIMIT)
    source = preview_over_s3(monkeypatch, agent_id, "blob.dat", data)
    # When
    result = await files.read_file(agent_id, path="workspace/blob.dat", current_user=make_user())
    # Then
    assert result.binary is binary
    assert result.size == len(data)
    assert result.content == (f"[Binary file: blob.dat, {len(data)} bytes]" if binary else data.decode("utf-8"))
    assert result.version_token == (await files.get_storage_backend().get_version(source.key)).token
    assert result.version_token is not None


async def test_s3_content_read_is_one_get_without_a_head_or_a_listing(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    source = preview_over_s3(monkeypatch, agent_id, "notes.md", b"# notes\n")
    token = (await files.get_storage_backend().get_version(source.key)).token
    refused = Mock(side_effect=AssertionError("The GET states the version of its own bytes"))
    monkeypatch.setattr(source, "head_object", refused)
    monkeypatch.setattr(source, "list_objects_v2", refused)
    # When
    result = await files.read_file(agent_id, path="workspace/notes.md", current_user=make_user())
    # Then
    assert (result.content, result.size, result.version_token) == ("# notes\n", len(source.data), token)
    assert (source.get_calls, source.closed.is_set()) == (1, True)


async def test_s3_content_read_conflicts_when_the_body_ends_before_its_stated_length(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given
    source = preview_over_s3(monkeypatch, agent_id, "notes.md", b"# not")
    source.reported_size = 8
    # When
    with pytest.raises(HTTPException) as exc:
        await files.read_file(agent_id, path="workspace/notes.md", current_user=make_user())
    # Then
    assert (exc.value.status_code, exc.value.detail) == (409, "File changed while it was being read")
    assert source.closed.is_set()


@pytest.mark.parametrize("name", ["log.txt", "rows.csv", "notes.md"])
async def test_s3_text_preview_refuses_an_object_over_the_limit_instead_of_truncating_it(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, name: str
):
    # Given
    monkeypatch.setattr(files.settings, "WORKSPACE_FILE_CONTENT_MAX_BYTES", CONTENT_LIMIT)
    source = preview_over_s3(monkeypatch, agent_id, name, b"x" * (CONTENT_LIMIT + 1))
    # When
    with pytest.raises(HTTPException) as exc:
        await preview(agent_id, name)
    # Then
    assert exc.value.status_code == 413
    assert exc.value.detail == {
        "code": "file_too_large",
        "message": f"File is larger than the {CONTENT_LIMIT}-byte limit. Download it instead.",
        "max_bytes": CONTENT_LIMIT,
    }
    assert all(read is not None and read <= CONTENT_LIMIT + 1 for read in source.read_sizes)


@pytest.mark.parametrize("reported", [None, 1])
@pytest.mark.parametrize(
    ("size", "too_large"), [(CONTENT_LIMIT - 1, False), (CONTENT_LIMIT, False), (CONTENT_LIMIT + 1, True)]
)
async def test_s3_enterprise_content_read_never_pulls_more_than_one_byte_past_the_limit(
    monkeypatch: pytest.MonkeyPatch, size: int, too_large: bool, reported: int | None
):
    # Given a knowledge base object whose HEAD size is the truth or a stale small number
    monkeypatch.setattr(files.settings, "WORKSPACE_FILE_CONTENT_MAX_BYTES", CONTENT_LIMIT)
    user = make_tenant_user()
    source = GatedObject(f"enterprise_info_{user.tenant_id}/handbook.txt", b"x" * size)
    source.reported_size = reported
    use_storage(monkeypatch, source.backend(monkeypatch))
    # When
    request = files.read_enterprise_file(path="handbook.txt", current_user=user)
    # Then
    if too_large:
        with pytest.raises(HTTPException) as exc:
            await request
        assert exc.value.status_code == 413
        assert exc.value.detail == {
            "code": "file_too_large",
            "message": f"File is larger than the {CONTENT_LIMIT}-byte limit. Download it instead.",
            "max_bytes": CONTENT_LIMIT,
        }
    else:
        assert await request == {"path": "handbook.txt", "content": "x" * size}
    assert all(read is not None and read <= CONTENT_LIMIT + 1 for read in source.read_sizes)


class StorageCalls(StorageBackend):
    """The read side of ``inner`` with every facade call recorded; any other call is refused by the base."""

    def __init__(self, inner: StorageBackend) -> None:
        self.inner: StorageBackend = inner
        self.calls: list[tuple[str, str]] = []

    @override
    async def exists(self, key: str) -> bool:
        self.calls.append(("exists", key))
        return await self.inner.exists(key)

    @override
    async def is_file(self, key: str) -> bool:
        self.calls.append(("is_file", key))
        return await self.inner.is_file(key)

    @override
    async def is_dir(self, key: str) -> bool:
        self.calls.append(("is_dir", key))
        return await self.inner.is_dir(key)

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        self.calls.append(("list_dir", key))
        return await self.inner.list_dir(key)

    @override
    async def list_dir_page(self, key: str, *, limit: int, after: str = "") -> StoragePage:
        self.calls.append(("list_dir_page", key))
        return await self.inner.list_dir_page(key, limit=limit, after=after)

    @override
    def walk(self, key: str) -> AsyncGenerator[StorageEntry]:
        self.calls.append(("walk", key))
        return self.inner.walk(key)

    @override
    def list_files_flat(self, prefix: str) -> AsyncGenerator[StorageEntry]:
        self.calls.append(("list_files_flat", prefix))
        return self.inner.list_files_flat(prefix)


@dataclass(frozen=True, slots=True)
class SkillsBackend:
    storage: StorageBackend
    wire: S3State | None  # the S3 fake's request log; None on the local backend


@pytest.fixture(params=["local", "s3"])
def skills_backend(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SkillsBackend]:
    if request.param == "local":
        yield SkillsBackend(LocalStorageBackend(str(tmp_path)), None)
        return
    server = S3Server()
    server.start()
    try:
        backend = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        yield SkillsBackend(backend, server.state)
    finally:
        server.stop()


# A case-insensitive filesystem keeps one spelling per folder, so the folder holding both spellings is seeded on S3 only.
SKILL_TREE = (
    "audit-review/SKILL.md",
    "audit-review.md",  # a folder with an entry point wins over the flat file of its name
    "no-entry/README.md",
    "no-entry.md",  # a folder without one leaves the flat file in place
    "nested/deeper/SKILL.md",  # the entry point is looked for in the folder itself only
    "entry-dir/SKILL.md/notes.md",  # a folder called SKILL.md is not a skill file
    ".private/SKILL.md",
    ".secret.md",
    ".md",
    "report.md",
    "README.txt",
)
BOTH_TREE = ("both/SKILL.md", "both/skill.md")  # the uppercase entry point wins
CASE_TREE = ("lowercase/skill.md", "mixed/Skill.md")  # skill.md is found as written, Skill.md is not an entry point
TREE_SKILLS = [
    {"name": "audit-review", "path": "skills/audit-review/SKILL.md"},
    {"name": "no-entry", "path": "skills/no-entry.md"},
    {"name": "report", "path": "skills/report.md"},
]
BOTH_SKILLS = [{"name": "both", "path": "skills/both/SKILL.md"}]
CASE_SKILLS = [{"name": "lowercase", "path": "skills/lowercase/skill.md"}]


async def seed_skills(storage: StorageBackend, agent_id: uuid.UUID, names: Iterable[str]) -> None:
    for name in names:
        await storage.write_bytes(f"{agent_id}/skills/{name}", b"# skill\n")


async def get_installed_skills(agent_id: uuid.UUID) -> httpx.Response:
    app = FastAPI()
    app.include_router(files.router, prefix="/api")
    app.dependency_overrides[get_current_user] = make_user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"/api/agents/{agent_id}/files/installed-skills")


async def test_installed_skills_list_the_folder_once_and_check_one_entry_point_per_folder(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend
):
    # Given: forty installed skill folders beside every rule case
    on_s3 = skills_backend.wire is not None
    team = [f"team-{index:02}" for index in range(40)]
    tree = [*SKILL_TREE, *(f"{name}/SKILL.md" for name in team), *CASE_TREE, *(BOTH_TREE if on_s3 else ())]
    await seed_skills(skills_backend.storage, agent_id, tree)
    storage = StorageCalls(skills_backend.storage)
    use_storage(monkeypatch, storage)
    if skills_backend.wire is not None:
        skills_backend.wire.calls.clear()
    # When
    response = await get_installed_skills(agent_id)
    # Then
    assert response.status_code == 200, response.text
    team_skills = [{"name": name, "path": f"skills/{name}/SKILL.md"} for name in team]
    both_skills: list[dict[str, str]] = BOTH_SKILLS if on_s3 else []
    expected = sorted([*TREE_SKILLS, *team_skills, *CASE_SKILLS, *both_skills], key=lambda skill: skill["name"])
    assert response.json() == {"items": expected}
    root = f"{agent_id}/skills"
    found = ["audit-review", *team, *(["both"] if on_s3 else [])]
    missing = ["entry-dir", "nested", "no-entry", "lowercase", "mixed"]
    checks = [f"{root}/{name}/SKILL.md" for name in [*found, *missing]]
    checks += [f"{root}/{name}/skill.md" for name in missing]
    assert storage.calls[0] == ("list_dir", root)
    assert sorted(storage.calls[1:]) == sorted(("is_file", key) for key in checks)
    if skills_backend.wire is not None:
        # One delimiter listing plus one exact-key HEAD per check reach the provider, and no object is read.
        assert Counter(verb for verb, _key in skills_backend.wire.calls) == {"LIST": 1, "HEAD": len(checks)}


@pytest.mark.parametrize(
    "tree", [(), (".gitkeep",), (".private/SKILL.md", ".notes.md")], ids=["missing", "gitkeep", "hidden-only"]
)
async def test_installed_skills_without_a_visible_skill_are_an_empty_inventory(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend, tree: tuple[str, ...]
):
    await seed_skills(skills_backend.storage, agent_id, tree)
    use_storage(monkeypatch, skills_backend.storage)

    response = await get_installed_skills(agent_id)

    assert (response.status_code, response.json()) == (200, {"items": []})


async def test_a_skills_file_is_refused_as_the_listing_refuses_it(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend
):
    # Given
    await skills_backend.storage.write_bytes(f"{agent_id}/skills", b"not a folder")
    use_storage(monkeypatch, skills_backend.storage)
    with pytest.raises(HTTPException) as listing:
        _ = await files.list_files(agent_id, path="skills", current_user=make_user())
    # When
    response = await get_installed_skills(agent_id)
    # Then
    assert (response.status_code, response.json()) == (listing.value.status_code, {"detail": listing.value.detail})
    assert response.status_code == 400


async def test_read_file_through_the_fallback_sends_one_get_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, tmp_path: Path
):
    # Given: the primary, on S3, holds one of two files and the legacy side neither
    key, missing = f"{agent_id}/workspace/notes.md", f"{agent_id}/workspace/gone.md"
    server = S3Server()
    server.start()
    try:
        server.state.objects[key] = b"# notes\n"
        primary = S3StorageBackend(
            bucket="bucket", endpoint_url=server.endpoint, access_key_id="key", secret_access_key="secret"
        )
        use_storage(monkeypatch, FallbackStorageBackend(primary, LocalStorageBackend(str(tmp_path)), promote=False))
        # When
        answer = await files.read_file(agent_id, "workspace/notes.md", current_user=make_user())
        with pytest.raises(HTTPException) as exc:
            _ = await files.read_file(agent_id, "workspace/gone.md", current_user=make_user())
        # Then: the GET itself tells whether the file is there and which version it holds
        assert answer.content == "# notes\n"
        assert (exc.value.status_code, exc.value.detail) == (404, "File not found")
        assert server.state.calls == [("GET", key), ("GET", missing)]
    finally:
        server.stop()


async def test_the_knowledge_base_lists_a_stored_folder(monkeypatch: pytest.MonkeyPatch, skills_backend: SkillsBackend):
    # Given: on object storage, nothing is stored at the folder's own key
    await skills_backend.storage.write_bytes(f"enterprise_info_{TENANT_ID}/docs/handbook.md", b"# Handbook\n")
    use_storage(monkeypatch, skills_backend.storage)
    # When
    listing = await files.list_enterprise_kb_files(path="docs", current_user=make_tenant_user())
    # Then
    assert [(item["name"], item["path"], item["is_dir"]) for item in listing] == [
        ("handbook.md", "docs/handbook.md", False)
    ]


COMPANY_FILE = "enterprise_info/handbook/hours.md"
COMPANY_KEY = f"enterprise_info_{TENANT_ID}/handbook/hours.md"


def make_company_admin(tenant_id: uuid.UUID | None = TENANT_ID) -> UserRecord:
    return UserRecord(
        id=uuid.uuid4(), display_name="Admin", role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=True
    )


@pytest.fixture
def engine_disk(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The folder the engine keeps agent files in, which is not where the storage backend of the test is."""
    disk = tmp_path_factory.mktemp("engine")
    monkeypatch.setattr(files.settings, "AGENT_DATA_DIR", str(disk))
    monkeypatch.setattr(files.settings, "STORAGE_LOCAL_ROOT", "")
    return disk


def saved_on(disk: Path) -> list[str]:
    return sorted(str(path.relative_to(disk)) for path in disk.rglob("*"))


async def test_a_company_file_saved_through_an_agent_reads_back_from_storage(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend, engine_disk: Path
):
    use_storage(monkeypatch, skills_backend.storage)
    admin = make_company_admin()
    # When
    saved = await files.write_file(agent_id, COMPANY_FILE, files.FileWrite(content="# Giờ làm việc\n"), admin)
    answer = await files.read_file(agent_id, COMPANY_FILE, current_user=admin)
    # Then
    assert saved == {"status": "ok", "path": COMPANY_FILE, "revision_id": None}
    assert answer.content == "# Giờ làm việc\n"
    assert await skills_backend.storage.read_bytes(COMPANY_KEY) == "# Giờ làm việc\n".encode()
    if skills_backend.wire is not None:
        assert skills_backend.wire.content_types == {COMPANY_KEY: "text/plain; charset=utf-8"}
    assert saved_on(engine_disk) == []


async def test_an_admin_without_a_company_saves_a_company_file_nowhere(
    monkeypatch: pytest.MonkeyPatch,
    agent_id: uuid.UUID,
    skills_backend: SkillsBackend,
    engine_disk: Path,
    tmp_path: Path,
):
    use_storage(monkeypatch, skills_backend.storage)

    with pytest.raises(HTTPException) as refused:
        _ = await files.write_file(agent_id, COMPANY_FILE, files.FileWrite(content="x"), make_company_admin(None))

    assert (refused.value.status_code, refused.value.detail) == (400, "No tenant associated")
    assert saved_on(engine_disk) + saved_on(tmp_path) == []
    assert skills_backend.wire is None or skills_backend.wire.objects == {}


async def test_a_company_file_is_saved_only_over_the_version_the_admin_opened(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend, engine_disk: Path
):
    # Given: a file another admin saved after this one opened it
    storage, admin = skills_backend.storage, make_company_admin()
    use_storage(monkeypatch, storage)
    await storage.write_bytes(COMPANY_KEY, b"opened")
    opened = (await files.read_file(agent_id, COMPANY_FILE, current_user=admin)).version_token
    await storage.write_bytes(COMPANY_KEY, b"saved meanwhile")
    # When
    with pytest.raises(HTTPException) as refused:
        _ = await files.write_file(
            agent_id, COMPANY_FILE, files.FileWrite(content="mine", expected_version_token=opened), admin
        )
    kept = await storage.read_bytes(COMPANY_KEY)
    current = (await files.read_file(agent_id, COMPANY_FILE, current_user=admin)).version_token
    _ = await files.write_file(
        agent_id, COMPANY_FILE, files.FileWrite(content="mine", expected_version_token=current), admin
    )
    # Then
    assert (refused.value.status_code, refused.value.detail) == (409, f"Conflict detected while writing {COMPANY_FILE}")
    assert (kept, await storage.read_bytes(COMPANY_KEY)) == (b"saved meanwhile", b"mine")
    assert saved_on(engine_disk) == []


async def test_a_company_file_is_not_saved_by_an_admin_who_lost_the_role_meanwhile(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend, engine_disk: Path
):
    use_storage(monkeypatch, skills_backend.storage)
    await skills_backend.storage.write_bytes(COMPANY_KEY, b"as it was")
    denials: list[str] = []

    async def lost_the_role(_user: UserRecord, denied: str) -> None:
        denials.append(denied)
        raise HTTPException(status_code=403, detail=denied)

    monkeypatch.setattr(files, "_recheck_enterprise_admin", lost_the_role)

    with pytest.raises(HTTPException) as refused:
        _ = await files.write_file(agent_id, COMPANY_FILE, files.FileWrite(content="x"), make_company_admin())

    assert (refused.value.status_code, denials) == (403, ["Only admins can edit enterprise knowledge base"])
    assert await skills_backend.storage.read_bytes(COMPANY_KEY) == b"as it was"
    assert saved_on(engine_disk) == []


@pytest.mark.parametrize("path", [COMPANY_FILE, "enterprise_info/handbook"], ids=["file", "folder"])
async def test_a_company_path_deleted_through_an_agent_leaves_the_folder_of_the_company(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend, path: str
):
    # Given: the company's file, another one beside its folder, and a file of the agent at the same path
    storage, own = skills_backend.storage, f"{agent_id}/{COMPANY_FILE}"
    beside = f"enterprise_info_{TENANT_ID}/policy.md"
    use_storage(monkeypatch, storage)
    for key in (COMPANY_KEY, beside, own):
        await storage.write_bytes(key, b"text")
    # When
    deleted = await files.delete_file(agent_id, path, current_user=make_company_admin())
    # Then
    assert deleted == {"status": "ok", "path": path}
    assert [await storage.exists(key) for key in (COMPANY_KEY, beside, own)] == [False, True, True]
    with pytest.raises(HTTPException) as missing:
        _ = await files.delete_file(agent_id, path, current_user=make_company_admin())
    assert (missing.value.status_code, missing.value.detail) == (404, "File not found")


async def test_a_company_file_is_deleted_only_in_the_version_the_admin_opened(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID, skills_backend: SkillsBackend
):
    # Given: a file another admin saved after this one opened it
    storage, admin = skills_backend.storage, make_company_admin()
    use_storage(monkeypatch, storage)
    await storage.write_bytes(COMPANY_KEY, b"opened")
    opened = (await files.read_file(agent_id, COMPANY_FILE, current_user=admin)).version_token
    await storage.write_bytes(COMPANY_KEY, b"saved meanwhile")
    # When
    with pytest.raises(HTTPException) as refused:
        _ = await files.delete_file(agent_id, COMPANY_FILE, expected_version_token=opened, current_user=admin)
    # Then
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        f"Conflict detected while deleting {COMPANY_FILE}",
    )
    assert await storage.read_bytes(COMPANY_KEY) == b"saved meanwhile"


@pytest.mark.parametrize(
    ("lost", "tenant_id", "status"), [(True, TENANT_ID, 403), (False, None, 400)], ids=["lost-role", "no-company"]
)
async def test_an_admin_who_may_not_delete_a_company_file_deletes_none(
    monkeypatch: pytest.MonkeyPatch,
    agent_id: uuid.UUID,
    skills_backend: SkillsBackend,
    lost: bool,
    tenant_id: uuid.UUID | None,
    status: int,
):
    storage, own = skills_backend.storage, f"{agent_id}/{COMPANY_FILE}"
    use_storage(monkeypatch, storage)
    for key in (COMPANY_KEY, own):
        await storage.write_bytes(key, b"text")
    if lost:
        monkeypatch.setattr(files, "_recheck_enterprise_admin", AsyncMock(side_effect=HTTPException(403, "lost")))

    with pytest.raises(HTTPException) as refused:
        _ = await files.delete_file(agent_id, COMPANY_FILE, current_user=make_company_admin(tenant_id))

    assert refused.value.status_code == status
    assert [await storage.exists(key) for key in (COMPANY_KEY, own)] == [True, True]


async def test_the_knowledge_base_saves_a_file_only_over_the_version_its_editor_names(
    monkeypatch: pytest.MonkeyPatch, skills_backend: SkillsBackend
):
    storage, admin = skills_backend.storage, make_company_admin()
    use_storage(monkeypatch, storage)
    await storage.write_bytes(COMPANY_KEY, b"opened")
    opened = (await storage.get_version(COMPANY_KEY)).token
    await storage.write_bytes(COMPANY_KEY, b"saved meanwhile")

    with pytest.raises(HTTPException) as refused:
        _ = await files.write_enterprise_file(
            "handbook/hours.md", files.FileWrite(content="mine", expected_version_token=opened), admin
        )

    assert refused.value.status_code == 409
    assert await storage.read_bytes(COMPANY_KEY) == b"saved meanwhile"


@pytest.mark.parametrize("path", ["", "/", "handbook/.."])
async def test_the_knowledge_base_neither_deletes_nor_overwrites_the_whole_folder_of_the_company(
    monkeypatch: pytest.MonkeyPatch, skills_backend: SkillsBackend, path: str
):
    storage, admin = skills_backend.storage, make_company_admin()
    use_storage(monkeypatch, storage)
    await storage.write_bytes(COMPANY_KEY, b"text")

    with pytest.raises(HTTPException) as deleted:
        _ = await files.delete_enterprise_file(path, admin)
    with pytest.raises(HTTPException) as saved:
        _ = await files.write_enterprise_file(path, files.FileWrite(content="mine"), admin)

    assert (deleted.value.status_code, saved.value.status_code) == (400, 400)
    assert await storage.read_bytes(COMPANY_KEY) == b"text"
    assert not await storage.is_file(f"enterprise_info_{TENANT_ID}")


class FailingCheck(PrefixOnlyStorage):
    def __init__(self, objects: dict[str, bytes], failing: str) -> None:
        super().__init__(objects)
        self.failing: str = failing

    @override
    async def is_file(self, key: str) -> bool:
        if key == self.failing:
            raise SlotsBusyError
        return await super().is_file(key)


async def test_one_failed_entry_point_check_fails_the_whole_inventory(
    monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID
):
    # Given: the provider refuses the check of one folder among several installed skills
    objects = {f"{agent_id}/skills/{name}/SKILL.md": b"x" for name in ("alpha", "beta", "gamma")}
    use_storage(monkeypatch, FailingCheck(objects, failing=f"{agent_id}/skills/beta/SKILL.md"))
    # When / Then: that error itself ends the request (main.py answers it 503), never a subset or a group
    with pytest.raises(SlotsBusyError):
        _ = await get_installed_skills(agent_id)


class HeldChecks(PrefixOnlyStorage):
    def __init__(self, objects: dict[str, bytes], *, signal_at: int) -> None:
        super().__init__(objects)
        self.started: list[str] = []
        self.release: asyncio.Event = asyncio.Event()
        self.reached: asyncio.Event = asyncio.Event()
        self.signal_at: int = signal_at

    @override
    async def is_file(self, key: str) -> bool:
        self.started.append(key)
        if len(self.started) == self.signal_at:
            self.reached.set()
        await self.release.wait()
        return await super().is_file(key)


async def test_entry_point_checks_run_at_most_four_at_a_time(monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID):
    # Given
    names = [f"folder-{index:02}" for index in range(10)]
    storage = HeldChecks({f"{agent_id}/skills/{name}/SKILL.md": b"x" for name in names}, signal_at=4)
    use_storage(monkeypatch, storage)
    request = asyncio.create_task(get_installed_skills(agent_id))
    # When: four checks hold their slots and the loop has nothing else to run
    async with asyncio.timeout(5):
        _ = await storage.reached.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    # Then
    assert len(storage.started) == 4
    storage.release.set()
    response = await request
    assert [item["name"] for item in response.json()["items"]] == names
