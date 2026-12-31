import io
import os
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from tempfile import mkstemp
from typing import override

import pytest

from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    CopyRequest,
    MaterializedFile,
    StoppedDelete,
    StorageBackend,
    StorageConditionalRaceError,
    StorageEntry,
    StorageReadLimitExceededError,
    StorageReadStream,
    StorageVersion,
    WriteCondition,
    walk_order,
)
from app.services.storage_runtime.bounded import BoundedReader
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from materialize_fixtures import temp_files, temp_root
from s3_wire_server import S3Server
from storage_walk_fixtures import (
    FILE_SIZE,
    ListOnlyBackend,
    PagedS3Client,
    build_tree_on_disk,
    s3_backend,
    shape,
)

__all__ = ["temp_root"]


class MemoryStorageBackend(StorageBackend):
    def __init__(self, files: dict[str, bytes] | None = None):
        self.files: dict[str, bytes] = dict(files or {})

    @override
    async def exists(self, key: str) -> bool:
        return key in self.files

    @override
    async def is_file(self, key: str) -> bool:
        return key in self.files

    @override
    async def is_dir(self, key: str) -> bool:
        prefix = key.rstrip("/") + "/"
        return any(existing.startswith(prefix) for existing in self.files)

    @override
    async def list_dir(self, key: str) -> list[StorageEntry]:
        prefix = key.rstrip("/") + "/"
        entries = []
        for existing, data in self.files.items():
            if existing.startswith(prefix):
                name = existing.removeprefix(prefix).split("/", 1)[0]
                entries.append(StorageEntry(name=name, key=f"{prefix}{name}", is_dir=False, size=len(data)))
        return entries

    @override
    async def read_bytes(self, key: str) -> bytes:
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    @override
    async def read_bytes_bounded(self, key: str, max_bytes: int, *, offset: int | None = None) -> bytes:
        if key not in self.files:
            raise FileNotFoundError(key)
        if offset is not None:
            return self.files[key][offset : offset + max_bytes]
        data = self.files[key][: max_bytes + 1]
        if len(data) > max_bytes:
            raise StorageReadLimitExceededError(max_bytes, len(data))
        return data

    @override
    async def write_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.files[key] = data

    @override
    async def create_bytes_if_absent(
        self, key: str, data: bytes, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if key in self.files:
            return ConditionalWriteResult(ok=False, conflict=True)
        self.files[key] = data
        return ConditionalWriteResult(ok=True)

    @override
    async def delete(self, key: str) -> None:
        self.files.pop(key, None)

    @override
    async def delete_tree(self, key: str) -> None:
        prefix = key.rstrip("/") + "/"
        for existing in list(self.files):
            if existing.startswith(prefix):
                self.files.pop(existing, None)

    @override
    async def stat(self, key: str) -> StorageEntry:
        if key not in self.files:
            raise FileNotFoundError(key)
        return StorageEntry(name=key.rsplit("/", 1)[-1], key=key, is_dir=False, size=len(self.files[key]))


async def test_fallback_storage_backfills_primary_on_read(tmp_path: Path):
    primary = MemoryStorageBackend()
    fallback = LocalStorageBackend(str(tmp_path))
    await fallback.write_bytes("agent-id/focus.md", b"# Focus\n\n- [ ] migrate me\n")
    storage = FallbackStorageBackend(primary=primary, fallback=fallback)

    content = await storage.read_text("agent-id/focus.md")

    assert "migrate me" in content
    assert primary.files["agent-id/focus.md"] == await fallback.read_bytes("agent-id/focus.md")


async def test_fallback_storage_writes_only_to_primary():
    primary = MemoryStorageBackend()
    fallback = MemoryStorageBackend()
    storage = FallbackStorageBackend(primary=primary, fallback=fallback)

    await storage.write_text("agent-id/focus.md", "# Focus\n")

    assert "agent-id/focus.md" in primary.files
    assert "agent-id/focus.md" not in fallback.files


def write_temp_copy(data: bytes) -> Path:
    descriptor, name = mkstemp()
    os.close(descriptor)
    copy = Path(name)
    _ = copy.write_bytes(data)
    return copy


class CopyingBackend(MemoryStorageBackend):
    """Materializes an owned temp copy, the way S3 does."""

    @override
    async def materialize(self, key: str) -> MaterializedFile | None:
        return MaterializedFile(write_temp_copy(self.files[key]), owned=True)


@pytest.mark.parametrize("unpromoted_legacy", [False, True])
async def test_fallback_materialize_never_removes_real_local_files(tmp_path: Path, temp_root: Path, unpromoted_legacy):
    # Given
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await (legacy if unpromoted_legacy else primary).write_bytes("report.txt", b"real")
    storage = FallbackStorageBackend(primary, legacy)
    # When
    handle = await storage.materialize("report.txt")
    assert handle is not None
    copied = handle.path.read_bytes()
    handle.close()
    # Then: the caller gets an owned copy, and closing it removes only the copy
    assert handle.owned
    assert copied == b"real"
    assert (tmp_path / "primary" / "report.txt").read_bytes() == b"real"
    assert (tmp_path / "legacy" / "report.txt").exists() == unpromoted_legacy
    assert temp_files(temp_root) == []


async def test_fallback_materialize_passes_on_the_ownership_of_the_primary_winner(
    tmp_path: Path, temp_root: Path, monkeypatch: pytest.MonkeyPatch
):
    # Given: an upload wins the primary key while the legacy file is being promoted
    primary = CopyingBackend()
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.txt", b"old")
    original_read = legacy.read_bytes

    original_create = primary.create_file_if_absent

    async def raced_create(key: str, path: Path, content_type: str | None = None) -> ConditionalWriteResult:
        await primary.write_bytes(key, b"winning upload")
        return await original_create(key, path, content_type)

    monkeypatch.setattr(primary, "create_file_if_absent", raced_create)
    storage = FallbackStorageBackend(primary, legacy)
    # When
    handle = await storage.materialize("report.txt")
    # Then: the winner's copy is owned and removed, the legacy file is untouched
    assert handle is not None
    assert handle.owned
    assert handle.path.read_bytes() == b"winning upload"
    handle.close()
    assert temp_files(temp_root) == []
    assert await original_read("report.txt") == b"old"


@pytest.mark.parametrize("surface", ["read_bytes", "stat", "get_version", "open_local_file", "presign_download_url"])
async def test_fallback_promotion_returns_primary_when_upload_wins(
    surface: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    key = "report.txt"
    await legacy.write_bytes(key, b"old")
    original_read = legacy.read_bytes

    original_create = primary.create_file_if_absent

    async def raced_create(key: str, path: Path, content_type: str | None = None) -> ConditionalWriteResult:
        await primary.write_bytes(key, b"winning upload")
        return await original_create(key, path, content_type)

    async def presign(
        key: str, filename: str | None = None, inline: bool = False, expires_in_seconds: int | None = None
    ) -> str:
        return (await primary.read_bytes(key)).decode()

    monkeypatch.setattr(primary, "create_file_if_absent", raced_create)
    monkeypatch.setattr(primary, "presign_download_url", presign)
    storage = FallbackStorageBackend(primary, legacy)

    result = await getattr(storage, surface)(key)

    assert await primary.read_bytes(key) == b"winning upload"
    if surface == "read_bytes":
        assert result == b"winning upload"
    elif surface in {"stat", "get_version"}:
        assert result.size == len(b"winning upload")
    elif surface == "open_local_file":
        assert result is not None
        stream, info = result
        with stream:
            assert (stream.read(), info.st_size) == (b"winning upload", len(b"winning upload"))
    else:
        assert result == "winning upload"
    assert await original_read(key) == b"old"


@pytest.mark.parametrize("via_condition", [False, True])
async def test_fallback_create_treats_legacy_only_object_as_occupied(via_condition: bool):
    primary = MemoryStorageBackend()
    legacy = MemoryStorageBackend({"report.txt": b"old"})
    storage = FallbackStorageBackend(primary, legacy)

    if via_condition:
        result = await storage.write_bytes_if_match("report.txt", b"new", condition=WriteCondition(require_absent=True))
    else:
        result = await storage.create_bytes_if_absent("report.txt", b"new")

    assert result.conflict
    assert not result.ok
    assert primary.files == {}
    assert legacy.files == {"report.txt": b"old"}


async def test_fallback_create_only_creates_new_key_in_primary():
    primary = MemoryStorageBackend()
    legacy = MemoryStorageBackend()
    storage = FallbackStorageBackend(primary, legacy)

    result = await storage.create_bytes_if_absent("report.txt", b"new")

    assert result.ok
    assert primary.files == {"report.txt": b"new"}
    assert legacy.files == {}


@pytest.mark.parametrize("bounded", [False, True])
async def test_fallback_promotion_bounds_retries_when_primary_keeps_disappearing(bounded, tmp_path: Path):
    class DisappearingPrimary(MemoryStorageBackend):
        attempts = 0

        @override
        async def create_bytes_if_absent(
            self, key: str, data: bytes, content_type: str | None = None
        ) -> ConditionalWriteResult:
            self.attempts += 1
            return ConditionalWriteResult(ok=False, conflict=True)

    primary = DisappearingPrimary()
    legacy = LocalStorageBackend(str(tmp_path))
    await legacy.write_bytes("report.txt", b"old")
    storage = FallbackStorageBackend(primary, legacy)

    operation = storage.read_bytes_bounded("report.txt", 8) if bounded else storage.read_bytes("report.txt")
    with pytest.raises(StorageConditionalRaceError):
        await operation

    assert primary.attempts == 3


@pytest.mark.parametrize("winner_size", [3, 200_000])
@pytest.mark.parametrize("winner_timing", ["present", "during_promotion"])
async def test_bounded_fallback_applies_limit_to_primary_winner_without_hidden_reads(
    tmp_path, monkeypatch, winner_size, winner_timing
):
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.bin", b"old")
    original_read = legacy.read_bytes_bounded
    reads: list[str] = []

    async def raced_read(key: str, max_bytes: int) -> bytes:
        reads.append(key)
        data = await original_read(key, max_bytes)
        await primary.write_bytes(key, b"w" * winner_size)
        return data

    async def forbidden(*_args):
        pytest.fail("bounded promotion must not use ordinary reads, stat or version lookup")

    if winner_timing == "present":
        await primary.write_bytes("report.bin", b"w" * winner_size)
    monkeypatch.setattr(legacy, "read_bytes_bounded", raced_read)
    for backend in (primary, legacy):
        for operation in ("read_bytes", "get_version", "stat"):
            monkeypatch.setattr(backend, operation, forbidden)
    storage = FallbackStorageBackend(primary, legacy)

    if winner_size > 8:
        with pytest.raises(StorageReadLimitExceededError) as raised:
            await storage.read_bytes_bounded("report.bin", 8)
        assert raised.value.size_bytes == 9
    else:
        assert await storage.read_bytes_bounded("report.bin", 8) == b"w" * winner_size

    assert reads == ([] if winner_timing == "present" else ["report.bin"])
    assert (tmp_path / "primary/report.bin").stat().st_size == winner_size
    assert (tmp_path / "legacy/report.bin").read_bytes() == b"old"


async def test_bounded_fallback_promotes_real_file_without_metadata_reread(tmp_path, monkeypatch):
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.bin", b"document")

    async def forbidden(*_args):
        pytest.fail("bounded promotion must not trigger a full read/hash")

    for backend in (primary, legacy):
        for operation in ("read_bytes", "get_version", "stat"):
            monkeypatch.setattr(backend, operation, forbidden)

    assert await FallbackStorageBackend(primary, legacy).read_bytes_bounded("report.bin", 8) == b"document"

    assert (tmp_path / "primary/report.bin").read_bytes() == b"document"
    assert (tmp_path / "legacy/report.bin").read_bytes() == b"document"


async def test_bounded_fallback_never_promotes_oversized_legacy(tmp_path, monkeypatch):
    from app.services.storage_runtime import local

    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.bin", b"x" * 200_000)
    original = local.read_bounded
    consumed = 0

    class Reader:
        def __init__(self, stream: BoundedReader):
            self.stream = stream

        def read(self, size: int) -> bytes:
            nonlocal consumed
            chunk = self.stream.read(size)
            consumed += len(chunk)
            return chunk

    def observe(stream, max_bytes):
        return original(Reader(stream), max_bytes)

    monkeypatch.setattr(local, "read_bounded", observe)

    with pytest.raises(StorageReadLimitExceededError):
        await FallbackStorageBackend(primary, legacy).read_bytes_bounded("report.bin", 8)

    assert consumed == 9
    assert not (tmp_path / "primary").exists()
    assert (tmp_path / "legacy/report.bin").stat().st_size == 200_000


async def test_bounded_fallback_primary_wins_when_legacy_overflows_during_upload(tmp_path, monkeypatch):
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.bin", b"x" * 200_000)
    original = legacy.read_bytes_bounded

    async def raced_read(key: str, max_bytes: int) -> bytes:
        try:
            return await original(key, max_bytes)
        finally:
            await primary.write_bytes(key, b"winner")

    monkeypatch.setattr(legacy, "read_bytes_bounded", raced_read)

    assert await FallbackStorageBackend(primary, legacy).read_bytes_bounded("report.bin", 8) == b"winner"

    assert (tmp_path / "primary/report.bin").read_bytes() == b"winner"
    assert (tmp_path / "legacy/report.bin").stat().st_size == 200_000


@pytest.mark.parametrize("winner_size", [3, 200_000])
async def test_bounded_fallback_primary_wins_when_legacy_is_missing_during_upload(tmp_path, monkeypatch, winner_size):
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    original = legacy.read_bytes_bounded

    async def raced_read(key: str, max_bytes: int) -> bytes:
        try:
            return await original(key, max_bytes)
        finally:
            await primary.write_bytes(key, b"w" * winner_size)

    monkeypatch.setattr(legacy, "read_bytes_bounded", raced_read)
    storage = FallbackStorageBackend(primary, legacy)

    if winner_size > 8:
        with pytest.raises(StorageReadLimitExceededError) as raised:
            await storage.read_bytes_bounded("report.bin", 8)
        assert raised.value.size_bytes == 9
    else:
        assert await storage.read_bytes_bounded("report.bin", 8) == b"w" * winner_size

    assert not (tmp_path / "legacy").exists()
    assert (tmp_path / "primary/report.bin").stat().st_size == winner_size


async def test_default_walk_over_a_list_only_backend_lists_one_directory_at_a_time(tmp_path):
    # Given
    build_tree_on_disk(tmp_path)
    backend = ListOnlyBackend(LocalStorageBackend(str(tmp_path)))
    # When
    walk = backend.walk("w")
    names = [(await anext(walk)).name for _ in range(4)]
    await walk.aclose()
    early_listings = list(backend.listed)
    backend.listed.clear()
    _ = [entry async for entry in backend.walk("w")]
    # Then
    assert names == ["B.txt", "a-b.txt", "a.txt", "a"]
    assert early_listings == ["w"]
    assert backend.listed == ["w", "w/a", "w/b", "w/b/deep", "w/empty"]


async def test_fallback_walk_merges_primary_and_legacy_in_one_deterministic_order(tmp_path, monkeypatch):
    # Given
    legacy_root = tmp_path / "legacy"
    for relative in ("w/a.txt", "w/b/old.txt", "w/.hidden/x"):
        (legacy_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (legacy_root / relative).write_bytes(b"x" * FILE_SIZE)
    primary = s3_backend(PagedS3Client({"w/b/new.txt": FILE_SIZE, "w/c.txt": FILE_SIZE}), monkeypatch)
    backend = FallbackStorageBackend(primary, LocalStorageBackend(str(legacy_root)))
    # When
    entries = [entry async for entry in backend.walk("w")]
    # Then
    assert shape(entries) == [
        ("a.txt", "w/a.txt", False),
        ("b", "w/b", True),
        ("new.txt", "w/b/new.txt", False),
        ("old.txt", "w/b/old.txt", False),
        ("c.txt", "w/c.txt", False),
    ]


def merged_page_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FallbackStorageBackend, PagedS3Client]:
    """Primary and legacy overlap on a.txt and b.txt; legacy has a file "a" where the primary has a folder "a/"."""
    legacy_root = tmp_path / "legacy"
    for relative in ("w/a", "w/a.txt", "w/b.txt", "w/c.txt"):
        (legacy_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (legacy_root / relative).write_bytes(b"x" * 3)
    client = PagedS3Client({"w/a.txt": 5, "w/a/new.txt": 5, "w/b.txt": 7, "w/d.txt": 5})
    backend = FallbackStorageBackend(s3_backend(client, monkeypatch), LocalStorageBackend(str(legacy_root)))
    return backend, client


@pytest.mark.parametrize("limit", [2, 3, 4, 20])
async def test_fallback_pages_merge_both_sides_without_duplicates_and_with_primary_winning(
    tmp_path, monkeypatch, limit
):
    # Given
    backend, _client = merged_page_fixture(tmp_path, monkeypatch)

    async def forbidden(key: str) -> list[StorageEntry]:
        raise AssertionError(f"full listing of {key}")

    monkeypatch.setattr(backend.primary, "list_dir", forbidden)
    monkeypatch.setattr(backend.fallback, "list_dir", forbidden)
    # When
    pages = []
    after = ""
    while True:
        page = await backend.list_dir_page("w", limit=limit, after=after)
        pages.append(page)
        if not page.has_more:
            break
        after = walk_order(page.entries[-1])
    # Then
    entries = [entry for page in pages for entry in page.entries]
    assert [(entry.name, entry.is_dir) for entry in entries] == [
        ("a", False),
        ("a.txt", False),
        ("a", True),
        ("b.txt", False),
        ("c.txt", False),
        ("d.txt", False),
    ]
    assert {entry.name: entry.size for entry in entries if not entry.is_dir and entry.name != "a"} == {
        "a.txt": 5,
        "b.txt": 7,
        "c.txt": 3,
        "d.txt": 5,
    }
    assert all(len(page.entries) <= limit for page in pages)
    assert all(page.has_more for page in pages[:-1])
    assert not pages[-1].has_more


async def test_fallback_page_resumes_both_sides_after_the_cursor(tmp_path, monkeypatch):
    # Given
    backend, client = merged_page_fixture(tmp_path, monkeypatch)
    scanned: list[tuple[str, int, str]] = []
    legacy = backend.fallback
    assert isinstance(legacy, LocalStorageBackend)
    scan = legacy._scan_page

    def spy(key: str, limit: int, after: str):
        scanned.append((key, limit, after))
        return scan(key, limit, after)

    monkeypatch.setattr(legacy, "_scan_page", spy)
    # When
    page = await backend.list_dir_page("w", limit=2, after="a/")
    # Then
    assert [walk_order(entry) for entry in page.entries] == ["b.txt", "c.txt"]
    assert page.has_more
    assert scanned == [("w", 2, "a/")]
    assert "w/a/" in str(client.list_calls[-1]["StartAfter"])


async def test_fallback_page_reports_more_when_only_one_side_continues(tmp_path, monkeypatch):
    # Given
    backend, _client = merged_page_fixture(tmp_path, monkeypatch)
    # When
    page = await backend.list_dir_page("w", limit=3, after="a.txt")
    # Then
    assert [walk_order(entry) for entry in page.entries] == ["a/", "b.txt", "c.txt"]
    assert page.has_more


async def test_fallback_listing_keeps_a_file_and_a_folder_of_one_name_whichever_side_holds_them(tmp_path, monkeypatch):
    # Given: "a" is a folder in the primary and a file in the legacy store, "b" the other way round
    legacy_root = tmp_path / "legacy"
    for relative in ("w/a", "w/b/old.txt", "w/c.txt"):
        (legacy_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (legacy_root / relative).write_bytes(b"x" * 3)
    primary = s3_backend(PagedS3Client({"w/a/new.txt": 5, "w/b": 5, "w/c.txt": 5}), monkeypatch)
    backend = FallbackStorageBackend(primary, LocalStorageBackend(str(legacy_root)))
    # When
    entries = await backend.list_dir("w")
    walked = [entry.key async for entry in backend.walk("w")]
    # Then: folders first, each group by name, and the primary wins only where both sides hold the same kind
    assert [(entry.name, entry.is_dir, entry.legacy_only) for entry in entries] == [
        ("a", True, False),
        ("b", True, True),
        ("a", False, True),
        ("b", False, False),
        ("c.txt", False, False),
    ]
    assert [entry.size for entry in entries if not entry.is_dir] == [3, 5, 5]
    assert walked == ["w/a", "w/a", "w/a/new.txt", "w/b", "w/b", "w/b/old.txt", "w/c.txt"]


def test_managed_s3_backend_inherits_the_native_page_without_an_override():
    assert "list_dir_page" not in vars(ManagedS3StorageBackend)
    assert ManagedS3StorageBackend.list_dir_page is S3StorageBackend.list_dir_page


KEY = "report.txt"
SURFACES = [
    "read_bytes",
    "read_bytes_bounded",
    "ranged_read",
    "read_snapshot_bounded",
    "stat",
    "get_version",
    "get_version_bounded",
    "get_move_source",
    "open_local_file",
    "materialize",
    "presign_download_url",
]


class SigningLocalBackend(LocalStorageBackend):
    """A primary that presigns every key, the way S3 does, so a skipped presign shows."""

    @override
    async def presign_download_url(
        self, key: str, filename: str | None = None, inline: bool = False, expires_in_seconds: int | None = None
    ) -> str | None:
        return f"https://signed.test/{key}?expires={expires_in_seconds}"


async def legacy_only_storage(tmp_path: Path, promote: bool) -> FallbackStorageBackend:
    primary = SigningLocalBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes(KEY, b"legacy")
    return FallbackStorageBackend(primary, legacy, promote=promote)


async def observe(storage: StorageBackend, surface: str, key: str = KEY) -> object:
    match surface:
        case "read_bytes":
            return await storage.read_bytes(key)
        case "read_bytes_bounded":
            return await storage.read_bytes_bounded(key, 100)
        case "ranged_read":
            return await storage.read_bytes_bounded(key, 3, offset=1)
        case "read_snapshot_bounded":
            return (await storage.read_snapshot_bounded(key, 100)).data
        case "stat":
            return (await storage.stat(key)).size
        case "get_version":
            version = await storage.get_version(key)
            return (version.exists, version.size)
        case "get_version_bounded":
            version = await storage.get_version_bounded(key, 100)
            return (version.exists, version.size)
        case "get_move_source":
            source = await storage.get_move_source(key)
            # A move also removes the legacy copy, so its version travels with a key the primary holds.
            return (source.size, source.legacy_version.size if source.legacy_version else None)
        case "open_local_file":
            opened = await storage.open_local_file(key)
            assert opened is not None
            stream, info = opened
            with stream:
                return stream.read(), info.st_size
        case "materialize":
            handle = await storage.materialize(key)
            assert handle is not None
            try:
                return (handle.path.read_bytes(), handle.owned)
            finally:
                handle.close()
        case "presign_download_url":
            return await storage.presign_download_url(key)
        case _:
            raise AssertionError(surface)


async def test_fallback_presign_forwards_the_requested_lifetime_to_the_primary(tmp_path: Path):
    primary = SigningLocalBackend(str(tmp_path / "primary"))
    await primary.write_bytes(KEY, b"x")
    storage = FallbackStorageBackend(primary, LocalStorageBackend(str(tmp_path / "legacy")))

    forwarded = await storage.presign_download_url(KEY, filename="r.txt", expires_in_seconds=60)
    default = await storage.presign_download_url(KEY)

    assert (forwarded, default) == (
        "https://signed.test/report.txt?expires=60",
        "https://signed.test/report.txt?expires=None",
    )


@pytest.mark.parametrize("surface", SURFACES)
async def test_unpromoted_fallback_serves_a_local_only_key_read_only(surface: str, tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=False)
    legacy_path = tmp_path / "legacy" / KEY
    expected: dict[str, object] = {
        "read_bytes": b"legacy",
        "read_bytes_bounded": b"legacy",
        "ranged_read": b"ega",
        "read_snapshot_bounded": b"legacy",
        "stat": 6,
        "get_version": (True, 6),
        "get_version_bounded": (True, 6),
        "get_move_source": (6, None),
        "open_local_file": (b"legacy", 6),
        "materialize": (b"legacy", True),
        "presign_download_url": None,
    }

    assert await observe(storage, surface) == expected[surface]

    assert not (tmp_path / "primary" / KEY).exists()
    assert legacy_path.read_bytes() == b"legacy"


@pytest.mark.parametrize("surface", SURFACES)
async def test_unpromoted_fallback_still_serves_a_primary_key_from_the_primary(surface: str, tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=False)
    await storage.primary.write_bytes(KEY, b"primary!")
    expected: dict[str, object] = {
        "read_bytes": b"primary!",
        "read_bytes_bounded": b"primary!",
        "ranged_read": b"rim",
        "read_snapshot_bounded": b"primary!",
        "stat": 8,
        "get_version": (True, 8),
        "get_version_bounded": (True, 8),
        "get_move_source": (8, 6),
        "open_local_file": (b"primary!", 8),
        "materialize": (b"primary!", True),
        "presign_download_url": "https://signed.test/report.txt?expires=None",
    }

    assert await observe(storage, surface) == expected[surface]


@pytest.mark.parametrize("surface", [surface for surface in SURFACES if surface != "ranged_read"])
async def test_promoting_fallback_still_copies_a_local_only_key_into_the_primary(surface: str, tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=True)

    _ = await observe(storage, surface)

    assert (tmp_path / "primary" / KEY).read_bytes() == b"legacy"


@pytest.mark.parametrize("surface", ["read_bytes", "read_bytes_bounded", "read_snapshot_bounded", "stat"])
async def test_unpromoted_fallback_reports_a_key_missing_everywhere_as_not_found(surface: str, tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=False)

    with pytest.raises(FileNotFoundError):
        _ = await observe(storage, surface, "missing.txt")


@pytest.fixture
def wire() -> Iterator[S3Server]:
    server = S3Server()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.mark.parametrize(
    ("surface", "from_primary", "from_legacy"),
    [("get_version", (True, 8), (True, 6)), ("stat", 8, 6), ("get_move_source", (8, 6), (6, None))],
)
@pytest.mark.parametrize("held_by", ["primary", "legacy"])
async def test_unpromoted_fallback_asks_an_s3_primary_once(
    surface: str, from_primary: object, from_legacy: object, held_by: str, tmp_path: Path, wire: S3Server
):
    legacy = LocalStorageBackend(str(tmp_path))
    await legacy.write_bytes(KEY, b"legacy")
    if held_by == "primary":
        wire.state.objects[KEY] = b"primary!"
    primary = S3StorageBackend(
        bucket="bucket", endpoint_url=wire.endpoint, access_key_id="key", secret_access_key="secret"
    )

    answer = await observe(FallbackStorageBackend(primary, legacy, promote=False), surface)

    assert answer == (from_primary if held_by == "primary" else from_legacy)
    assert wire.state.calls == [("HEAD", KEY)]


async def test_unpromoted_conditional_write_creates_the_primary_object_when_the_legacy_token_matches(tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=False)
    seen = await storage.get_version(KEY)

    result = await storage.write_bytes_if_match(KEY, b"edited", condition=WriteCondition(version_token=seen.token))

    assert (result.ok, result.conflict) == (True, False)
    assert (tmp_path / "primary" / KEY).read_bytes() == b"edited"
    assert (tmp_path / "legacy" / KEY).read_bytes() == b"legacy"
    assert await storage.read_bytes(KEY) == b"edited"


async def test_unpromoted_conditional_write_conflicts_on_a_stale_legacy_token(tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=False)

    result = await storage.write_bytes_if_match(KEY, b"edited", condition=WriteCondition(version_token="stale"))

    assert (result.ok, result.conflict) == (False, True)
    assert result.current_version == await storage.get_version(KEY)
    assert not (tmp_path / "primary" / KEY).exists()


async def test_unpromoted_conditional_write_conflicts_when_the_primary_object_appears_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage = await legacy_only_storage(tmp_path, promote=False)
    seen = await storage.get_version(KEY)
    primary = storage.primary
    original = primary.create_bytes_if_absent

    async def raced(key: str, data: bytes, content_type: str | None = None) -> ConditionalWriteResult:
        await primary.write_bytes(key, b"winner")
        return await original(key, data, content_type)

    monkeypatch.setattr(primary, "create_bytes_if_absent", raced)

    result = await storage.write_bytes_if_match(KEY, b"edited", condition=WriteCondition(version_token=seen.token))

    assert (result.ok, result.conflict) == (False, True)
    assert (tmp_path / "primary" / KEY).read_bytes() == b"winner"


async def test_unpromoted_conditional_delete_of_a_local_only_key_compares_the_legacy_version(tmp_path: Path):
    storage = await legacy_only_storage(tmp_path, promote=False)
    seen = await storage.get_version(KEY)

    stale = await storage.delete_if_match(KEY, condition=WriteCondition(version_token="stale"))
    assert (stale.ok, stale.conflict, (tmp_path / "legacy" / KEY).exists()) == (False, True, True)

    deleted = await storage.delete_if_match(KEY, condition=WriteCondition(version_token=seen.token))

    assert deleted.ok
    assert deleted.current_version is not None
    assert not deleted.current_version.exists
    assert not (tmp_path / "legacy" / KEY).exists()
    assert not (tmp_path / "primary" / KEY).exists()


@pytest.mark.parametrize("batched", [False, True])
async def test_a_link_the_guest_swaps_in_during_a_delete_stays_and_the_delete_still_answers(
    tmp_path: Path, batched: bool
):
    beside = f"{KEY}.bak"

    class SwappedDuringDelete(MemoryStorageBackend):
        @override
        async def delete(self, key: str) -> None:
            await super().delete(key)
            if key == KEY:
                (tmp_path / KEY).unlink()
                (tmp_path / KEY).symlink_to(tmp_path / "elsewhere")

    primary = SwappedDuringDelete({KEY: b"stored", beside: b"stored"})
    legacy = LocalStorageBackend(str(tmp_path))
    for key in (KEY, beside):
        await legacy.write_bytes(key, b"legacy")
    storage = FallbackStorageBackend(primary, legacy, promote=False)

    if batched:
        versions = [await storage.get_version(key) for key in (KEY, beside)]
        results = await storage.delete_batch_if_match(versions)
        assert results[beside].ok
        assert not (tmp_path / beside).exists()
    else:
        results = {KEY: await storage.delete_if_match(KEY)}

    assert (results[KEY].ok, results[KEY].conflict) == (False, True)
    assert KEY not in primary.files
    assert (tmp_path / KEY).is_symlink()


async def test_a_local_only_file_removed_before_a_link_ends_its_batch_is_reported_as_deleted(tmp_path: Path):
    first, second = f"{KEY}.1", f"{KEY}.2"

    class SwappedDuringDelete(MemoryStorageBackend):
        @override
        async def delete_batch_if_match(self, versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
            answer = await super().delete_batch_if_match(versions)
            (tmp_path / second).unlink()
            (tmp_path / second).symlink_to(tmp_path / "elsewhere")
            return answer

    legacy = LocalStorageBackend(str(tmp_path))
    for key in (first, second):
        await legacy.write_bytes(key, b"legacy")
    storage = FallbackStorageBackend(SwappedDuringDelete(), legacy, promote=False)

    results = await storage.delete_batch_if_match([await storage.get_version(key) for key in (first, second)])

    assert (results[first].ok, results[second].ok) == (True, False)
    assert not (tmp_path / first).exists()
    assert (tmp_path / second).is_symlink()


async def test_promoting_fallback_conditional_write_with_a_legacy_token_still_conflicts_without_copying(
    tmp_path: Path,
):
    storage = await legacy_only_storage(tmp_path, promote=True)
    seen = await storage.fallback.get_version(KEY)

    result = await storage.write_bytes_if_match(KEY, b"edited", condition=WriteCondition(version_token=seen.token))

    assert (result.ok, result.conflict) == (False, True)
    assert not (tmp_path / "primary" / KEY).exists()


async def test_fallback_flat_listing_is_the_primary_listing_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    legacy_root = tmp_path / "legacy"
    (legacy_root / "w").mkdir(parents=True)
    (legacy_root / "w" / "legacy.txt").write_bytes(b"x")
    primary = s3_backend(PagedS3Client({"w/.env": 1, "w/a/b.txt": 2}), monkeypatch)
    storage = FallbackStorageBackend(primary, LocalStorageBackend(str(legacy_root)))

    assert [entry.key async for entry in storage.list_files_flat("w")] == ["w/.env", "w/a/b.txt"]


def test_a_backend_without_a_flat_listing_fails_closed():
    with pytest.raises(NotImplementedError):
        _ = StorageBackend().list_files_flat("w")


async def test_fallback_removes_empty_directories_only_from_the_primary(tmp_path: Path):
    # Given
    for side in ("primary", "legacy"):
        (tmp_path / side / "A" / "skills" / "demo").mkdir(parents=True)
    storage = FallbackStorageBackend(
        LocalStorageBackend(str(tmp_path / "primary")), LocalStorageBackend(str(tmp_path / "legacy")), promote=False
    )
    # When
    await storage.remove_empty_directory("A/skills/demo")
    # Then
    assert not (tmp_path / "primary" / "A" / "skills" / "demo").exists()
    assert (tmp_path / "legacy" / "A" / "skills" / "demo").is_dir()


async def test_fallback_batch_delete_clears_both_sides_and_checks_legacy_only_files(tmp_path: Path):
    primary, legacy = LocalStorageBackend(str(tmp_path / "p")), LocalStorageBackend(str(tmp_path / "l"))
    storage = FallbackStorageBackend(primary, legacy)
    await primary.write_bytes("d/both", b"new")
    await legacy.write_bytes("d/both", b"old")
    await legacy.write_bytes("d/legacy", b"old")
    await legacy.write_bytes("d/edited", b"old")
    versions = [entry.version() for entry in await storage.list_dir("d")]
    await legacy.write_bytes("d/edited", b"changed after the listing")

    results = await storage.delete_batch_if_match(versions)

    assert {key: result.ok for key, result in results.items()} == {"d/both": True, "d/edited": False, "d/legacy": True}
    assert [entry.name for entry in await storage.list_dir("d")] == ["edited"]


async def test_fallback_batch_copy_takes_legacy_only_sources_without_promoting_them(tmp_path: Path):
    primary, legacy = LocalStorageBackend(str(tmp_path / "p")), LocalStorageBackend(str(tmp_path / "l"))
    storage = FallbackStorageBackend(primary, legacy)
    await primary.write_bytes("s/new", b"in primary")
    await legacy.write_bytes("s/old", b"in legacy")
    versions = {entry.name: entry.version() for entry in await storage.list_dir("s")}

    results = await storage.copy_batch_if_match(
        [CopyRequest(versions["new"], "t/new"), CopyRequest(versions["old"], "t/old")]
    )

    assert (results["s/new"].ok, results["s/old"].ok) == (True, True)
    assert (await primary.read_bytes("t/new"), await primary.read_bytes("t/old")) == (b"in primary", b"in legacy")
    assert not await primary.exists("s/old")


async def copy_world(tmp_path: Path) -> tuple[FallbackStorageBackend, LocalStorageBackend, LocalStorageBackend]:
    """A fallback that never promotes, over a primary and a legacy side that are both plain folders."""
    primary, legacy = LocalStorageBackend(str(tmp_path / "p")), LocalStorageBackend(str(tmp_path / "l"))
    return FallbackStorageBackend(primary, legacy, promote=False), primary, legacy


async def copy_request(storage: StorageBackend, destination: str = "t/report") -> CopyRequest:
    """The draft and the destination exactly as the caller read them, before anybody else touched anything."""
    return CopyRequest(await storage.get_version("s/draft"), destination, await storage.get_version(destination))


@pytest.mark.parametrize("race", ["edited", "disappeared", "primary_winner", "destination_created"])
async def test_legacy_copy_checks_the_source_and_destination_after_materializing(
    tmp_path: Path, temp_root: Path, monkeypatch: pytest.MonkeyPatch, race: str
):
    storage, primary, legacy = await copy_world(tmp_path)
    await legacy.write_bytes("s/draft", b"legacy draft")
    if race != "destination_created":
        await primary.write_bytes("t/report", b"their report")
    request = await copy_request(storage)
    materialize = legacy.materialize

    async def changed(key: str) -> MaterializedFile:
        file = await materialize(key)
        if race == "edited":
            await legacy.write_bytes(key, b"updated")
        elif race == "disappeared":
            await legacy.delete(key)
        elif race == "primary_winner":
            await primary.write_bytes(key, b"winner")
        else:
            await legacy.write_bytes("t/report", b"their report")
        return file

    monkeypatch.setattr(legacy, "materialize", changed)
    result = (await storage.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, race == "destination_created")
    assert await storage.read_bytes("t/report") == b"their report"
    assert temp_files(temp_root) == []


async def test_fallback_batch_copy_replaces_a_primary_destination_with_a_legacy_only_source(
    tmp_path: Path, temp_root: Path
):
    storage, primary, legacy = await copy_world(tmp_path)
    await legacy.write_bytes("s/draft", b"legacy draft")
    await primary.write_bytes("t/report", b"yesterday's report")

    result = (await storage.copy_batch_if_match([await copy_request(storage)]))["s/draft"]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert await primary.read_bytes("t/report") == b"legacy draft"
    assert not await primary.exists("s/draft")
    assert await legacy.read_bytes("s/draft") == b"legacy draft"
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("replaces", [False, True])
@pytest.mark.parametrize("sent", [False, True])
async def test_fallback_batch_copy_tells_a_destination_another_change_holds_from_a_lost_answer(
    tmp_path: Path, temp_root: Path, monkeypatch: pytest.MonkeyPatch, replaces: bool, sent: bool
):
    storage, primary, legacy = await copy_world(tmp_path)
    await legacy.write_bytes("s/draft", b"legacy draft")
    if replaces:
        await primary.write_bytes("t/report", b"yesterday's report")
    request = await copy_request(storage)

    async def held(*_: object, **__: object) -> ConditionalWriteResult:
        raise StorageKeyPendingError(sent=sent)

    monkeypatch.setattr(primary, "write_source_if_match" if replaces else "create_file_if_absent", held)

    if sent:
        with pytest.raises(StorageKeyPendingError):
            _ = await storage.copy_batch_if_match([request])
    else:
        # As a copy inside the primary answers, so the other files of the batch still get their turn.
        result = (await storage.copy_batch_if_match([request]))["s/draft"]
        assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert temp_files(temp_root) == []


@pytest.mark.parametrize("winner", ["primary", "legacy"])
async def test_fallback_batch_copy_leaves_a_destination_created_after_it_was_read_as_absent(
    tmp_path: Path, temp_root: Path, winner: str
):
    storage, primary, legacy = await copy_world(tmp_path)
    await legacy.write_bytes("s/draft", b"legacy draft")
    request = await copy_request(storage)
    await (primary if winner == "primary" else legacy).write_bytes("t/report", b"their report")

    result = (await storage.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert await (primary if winner == "primary" else legacy).read_bytes("t/report") == b"their report"
    assert await primary.exists("t/report") == (winner == "primary")
    assert await legacy.read_bytes("s/draft") == b"legacy draft"
    assert temp_files(temp_root) == []


async def test_fallback_batch_copy_respects_a_legacy_file_that_occupies_the_destination(tmp_path: Path):
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    request = await copy_request(storage)
    await legacy.write_bytes("t/report", b"their legacy report")

    result = (await storage.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert not await primary.exists("t/report")
    assert await legacy.read_bytes("t/report") == b"their legacy report"


@pytest.mark.parametrize("edited", [False, True])
async def test_fallback_batch_copy_replaces_a_legacy_only_destination_only_while_it_is_unchanged(
    tmp_path: Path, edited: bool
):
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    await legacy.write_bytes("t/report", b"legacy report")
    request = await copy_request(storage)
    if edited:
        await legacy.write_bytes("t/report", b"legacy report, edited meanwhile")

    result = (await storage.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.destination_conflict) == (not edited, edited)
    assert await storage.read_bytes("t/report") == (b"legacy report, edited meanwhile" if edited else b"the draft")
    assert await legacy.read_bytes("t/report") == (b"legacy report, edited meanwhile" if edited else b"legacy report")


async def test_fallback_batch_copy_does_not_read_a_destination_conflict_as_a_missing_source(tmp_path: Path):
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    await legacy.write_bytes("s/draft", b"a stale legacy draft")
    await primary.write_bytes("t/report", b"yesterday's report")
    request = await copy_request(storage)
    await primary.delete("t/report")

    result = (await storage.copy_batch_if_match([request]))["s/draft"]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert not await primary.exists("t/report")
    assert await legacy.read_bytes("s/draft") == b"a stale legacy draft"


async def delete_while_the_guest_acts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guest: Callable[[Path], object], *, shadow: bool
) -> tuple[ConditionalWriteResult, Path]:
    """Batch-delete the primary's draft while the guest changes the legacy file beside it, under the primary's delete."""
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    if shadow:
        await legacy.write_bytes("s/draft", b"the draft, as the guest has it")
    version = await storage.get_version("s/draft")
    delete_in_primary = primary.delete_batch_if_match

    async def guest_acts_during_the_delete(versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        _ = guest(tmp_path / "l" / "s" / "draft")
        return await delete_in_primary(versions)

    monkeypatch.setattr(primary, "delete_batch_if_match", guest_acts_during_the_delete)

    result = (await storage.delete_batch_if_match([version]))["s/draft"]

    assert not await primary.exists("s/draft")
    return result, tmp_path / "l" / "s" / "draft"


def replace_with_a_folder(path: Path) -> None:
    path.unlink()
    path.mkdir()
    _ = (path / "keep.md").write_bytes(b"keep")


def create_beside_nothing(path: Path) -> None:
    path.parent.mkdir(parents=True)
    _ = path.write_bytes(b"created by the guest")


async def test_fallback_batch_delete_keeps_a_legacy_copy_the_guest_edited_while_the_primary_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    result, copy = await delete_while_the_guest_acts(
        tmp_path, monkeypatch, lambda path: path.write_bytes(b"edited by the guest"), shadow=True
    )

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert result.current_version is not None
    assert result.current_version.exists
    assert copy.read_bytes() == b"edited by the guest"


async def test_fallback_batch_delete_keeps_a_legacy_folder_that_replaced_the_copy_while_the_primary_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    result, copy = await delete_while_the_guest_acts(tmp_path, monkeypatch, replace_with_a_folder, shadow=True)

    assert (result.ok, result.conflict) == (False, True)
    assert (copy / "keep.md").read_bytes() == b"keep"


async def test_fallback_batch_delete_keeps_a_legacy_file_created_while_the_primary_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    result, copy = await delete_while_the_guest_acts(tmp_path, monkeypatch, create_beside_nothing, shadow=False)

    assert result.ok
    assert copy.read_bytes() == b"created by the guest"


async def test_fallback_batch_delete_never_removes_a_legacy_folder_that_sits_at_the_key(tmp_path: Path):
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    await legacy.write_bytes("s/draft/keep.md", b"keep")

    result = (await storage.delete_batch_if_match([await primary.get_version("s/draft")]))["s/draft"]

    assert result.ok
    assert not await primary.exists("s/draft")
    assert await legacy.read_bytes("s/draft/keep.md") == b"keep"


@pytest.mark.parametrize("edited", [False, True])
async def test_fallback_conditional_delete_removes_the_legacy_copy_only_while_it_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
):
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    await legacy.write_bytes("s/draft", b"the draft, as the guest has it")
    version = await storage.get_version("s/draft")
    delete_in_primary = primary.delete_if_match

    async def guest_acts_during_the_delete(
        key: str, *, condition: WriteCondition | None = None
    ) -> ConditionalWriteResult:
        if edited:
            _ = (tmp_path / "l" / "s" / "draft").write_bytes(b"edited by the guest")
        return await delete_in_primary(key, condition=condition)

    monkeypatch.setattr(primary, "delete_if_match", guest_acts_during_the_delete)

    result = await storage.delete_if_match("s/draft", condition=WriteCondition(version_token=version.token))

    assert (result.ok, result.conflict) == (not edited, edited)
    assert not await primary.exists("s/draft")
    assert await legacy.exists("s/draft") == edited


@pytest.mark.parametrize("beside", ["file", "nothing", "folder", "link", "pipe"])
async def test_fallback_deletes_one_file_without_listing_the_folder_it_is_in_on_either_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, beside: str
):
    storage, primary, legacy = await copy_world(tmp_path)
    await primary.write_bytes("s/draft", b"the draft")
    copy = tmp_path / "l/s/draft"
    copy.parent.mkdir(parents=True)
    match beside:
        case "file":
            _ = copy.write_bytes(b"the draft, as the guest has it")
        case "folder":
            copy.mkdir()
        case "link":
            copy.symlink_to(tmp_path / "elsewhere")
        case "pipe":
            os.mkfifo(copy)
        case _:
            pass

    async def forbidden(_key: str) -> list[StorageEntry]:
        raise AssertionError("one file is asked for by its own key")

    monkeypatch.setattr(primary, "list_dir", forbidden)
    monkeypatch.setattr(legacy, "list_dir", forbidden)

    result = await storage.delete_if_match("s/draft")

    # What is no file was never the guest's copy. A pipe is listed as a file, but nothing of it can be compared.
    assert (result.ok, result.copy_stayed) == (beside != "pipe", beside == "pipe")
    assert not await primary.exists("s/draft")
    assert (copy.exists() or copy.is_symlink()) == (beside not in {"file", "nothing"})


@pytest.mark.parametrize("promote", [False, True])
@pytest.mark.parametrize("held_by", ["primary", "legacy"])
async def test_a_stopped_delete_is_asked_about_on_the_side_that_held_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, promote: bool, held_by: str
):
    primary, legacy = LocalStorageBackend(str(tmp_path / "p")), LocalStorageBackend(str(tmp_path / "l"))
    storage = FallbackStorageBackend(primary, legacy, promote=promote)
    await legacy.write_bytes("s/draft", b"the guest's")
    if held_by == "primary":
        await primary.write_bytes("s/draft", b"stored")
    failure = OSError("the answer was lost")

    async def lose_the_answer(key: str) -> None:
        (tmp_path / "p" / key).unlink(missing_ok=True)
        raise failure

    monkeypatch.setattr(primary, "delete", lose_the_answer)

    stopped = await storage.try_delete("s/draft")

    assert isinstance(stopped, StoppedDelete)
    assert stopped.error is failure
    # A promoted file is the primary's own by the time it is deleted.
    stored = held_by == "primary" or promote
    assert await storage.gone_among([stopped.version]) == ({"s/draft"} if stored else frozenset())
    assert await legacy.exists("s/draft")


async def test_a_delete_that_cannot_ask_who_holds_the_file_was_never_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage, primary, legacy = await copy_world(tmp_path)
    await legacy.write_bytes("s/draft", b"the guest's")

    async def fail(_key: str) -> bool:
        raise OSError("storage does not answer")

    monkeypatch.setattr(primary, "exists", fail)

    with pytest.raises(OSError, match="does not answer"):
        _ = await storage.try_delete("s/draft")


class StreamingBackend(MemoryStorageBackend):
    """A memory backend that reports versions and notes which keys it was asked to open a read stream for."""

    def __init__(self, files: dict[str, bytes]):
        super().__init__(files)
        self.opened: list[str] = []

    @override
    async def get_version(self, key: str) -> StorageVersion:
        size = len(self.files.get(key, b""))
        return StorageVersion(key=key, exists=key in self.files, is_dir=False, size=size, etag=f"e{size}")

    @override
    async def open_read_stream(self, key: str, version: StorageVersion) -> StorageReadStream:
        self.opened.append(key)
        return await super().open_read_stream(key, version)


async def test_fallback_opens_the_read_stream_on_the_side_that_holds_the_key():
    primary = StreamingBackend({"agent/held.bin": b"primary"})
    fallback = StreamingBackend({"agent/held.bin": b"legacy!", "agent/legacy.bin": b"legacy"})
    storage = FallbackStorageBackend(primary=primary, fallback=fallback, promote=False)

    held = await storage.open_read_stream("agent/held.bin", await storage.get_version("agent/held.bin"))
    legacy = await storage.open_read_stream("agent/legacy.bin", await storage.get_version("agent/legacy.bin"))

    assert (await held.read(100), await legacy.read(100)) == (b"primary", b"legacy")
    assert (primary.opened, fallback.opened) == (["agent/held.bin"], ["agent/legacy.bin"])
    await held.aclose()
    await legacy.aclose()


async def test_fallback_downloads_from_the_side_that_holds_the_key():
    primary = StreamingBackend({"agent/held.bin": b"primary"})
    fallback = StreamingBackend({"agent/held.bin": b"legacy!", "agent/legacy.bin": b"legacy"})
    storage = FallbackStorageBackend(primary=primary, fallback=fallback, promote=False)
    held, legacy = io.BytesIO(), io.BytesIO()

    _ = await storage.download_to(
        "agent/held.bin", held, expected=await storage.get_version("agent/held.bin"), max_bytes=100
    )
    _ = await storage.download_to(
        "agent/legacy.bin", legacy, expected=await storage.get_version("agent/legacy.bin"), max_bytes=100
    )

    assert (held.getvalue(), legacy.getvalue()) == (b"primary", b"legacy")
    assert (primary.opened, fallback.opened) == (["agent/held.bin"], ["agent/legacy.bin"])
