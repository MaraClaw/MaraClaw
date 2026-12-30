import os
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import file_previews, files as files_api
from app.services.storage_runtime import local_snapshot
from app.services.storage_runtime.base import StorageReadLimitExceededError
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from file_preview_fixtures import CONTENT_LIMIT, content_context, preview_context, snapshot_reads

__all__ = ["content_context", "preview_context"]


def change_during_read(monkeypatch, change):
    """Run `change` when the bytes of a local snapshot are read, before it checks that the file stayed the same."""
    original = local_snapshot.read_bounded

    def raced_read(stream, maximum):
        data = original(stream, maximum)
        change()
        return data

    monkeypatch.setattr(local_snapshot, "read_bounded", raced_read)


async def test_bytes_conflict_when_requested_version_is_stale(preview_context, monkeypatch):
    # Given
    ctx = preview_context
    limits = snapshot_reads(monkeypatch, ctx.storage)
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-bytes",
        params={"path": "workspace/report.pdf", "version_token": "stale"},
        headers=ctx.headers,
    )
    # Then
    assert response.status_code == 409
    assert response.json() == {"detail": "File version changed"}
    assert limits == [file_previews.MAX_PREVIEW_BYTES]


@pytest.mark.parametrize("mutation", ["replace", "delete", "directory"])
async def test_bytes_conflict_when_file_changes_during_read(preview_context, monkeypatch, mutation):
    # Given
    ctx = preview_context
    key = f"{ctx.agent_id}/workspace/report.pdf"
    path = ctx.root / key
    version = await ctx.storage.get_version(key)

    def change():
        match mutation:
            case "replace":
                path.write_bytes(b"%PDF-mutated and longer")
            case "delete":
                path.unlink()
            case "directory":
                path.unlink()
                path.mkdir()
            case _:
                raise AssertionError(mutation)

    change_during_read(monkeypatch, change)
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-bytes",
        params={"path": "workspace/report.pdf", "version_token": version.token},
        headers=ctx.headers,
    )
    # Then
    assert response.status_code == 409
    assert response.json() == {"detail": "File version changed"}
    assert response.headers["cache-control"] == "no-store"


async def test_content_conflicts_when_file_is_replaced_during_read(content_context, monkeypatch):
    # Given
    ctx = content_context
    key = f"{ctx.agent_id}/workspace/log.txt"
    await ctx.storage.write_bytes(key, b"before")
    change_during_read(monkeypatch, lambda: (ctx.root / key).write_bytes(b"after it"))
    # When
    with pytest.raises(HTTPException) as exc:
        await files_api.read_file(agent_id=ctx.agent_id, path="workspace/log.txt", current_user=ctx.user)
    # Then
    assert (exc.value.status_code, exc.value.detail) == (409, "File changed while it was being read")


async def test_bytes_are_the_requested_version_when_a_write_lands_after_the_read(preview_context, monkeypatch):
    # Given
    ctx = preview_context
    key = f"{ctx.agent_id}/workspace/report.pdf"
    version = await ctx.storage.get_version(key)
    original = ctx.storage.read_snapshot_bounded

    async def read_then_replace(key, maximum):
        snapshot = await original(key, maximum)
        await ctx.storage.write_bytes(key, b"%PDF-mutated")
        return snapshot

    monkeypatch.setattr(ctx.storage, "read_snapshot_bounded", read_then_replace)
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-bytes",
        params={"path": "workspace/report.pdf", "version_token": version.token},
        headers=ctx.headers,
    )
    # Then
    assert (response.status_code, response.content) == (200, b"%PDF-preview")
    assert await ctx.storage.read_bytes(key) == b"%PDF-mutated"


async def test_the_content_token_belongs_to_the_returned_text_when_a_write_lands_right_after(
    content_context, monkeypatch
):
    # Given an agent that replaces the file as soon as storage has named its version
    ctx = content_context
    key = f"{ctx.agent_id}/workspace/log.txt"
    await ctx.storage.write_bytes(key, b"before")
    token = (await ctx.storage.get_version(key)).token

    def replacing_after(read):
        async def read_then_replace(key, maximum):
            answer = await read(key, maximum)
            await ctx.storage.write_bytes(key, b"after")
            return answer

        return read_then_replace

    for name in ("get_version_bounded", "read_snapshot_bounded"):
        monkeypatch.setattr(ctx.storage, name, replacing_after(getattr(ctx.storage, name)))
    # When
    result = await files_api.read_file(agent_id=ctx.agent_id, path="workspace/log.txt", current_user=ctx.user)
    # Then
    assert (result.content, result.version_token) == ("before", token)


@pytest.mark.parametrize("endpoint", ["preview-metadata", "preview-bytes"])
async def test_preview_rejects_over_20_mib_before_hashing_or_reading(preview_context, monkeypatch, endpoint):
    # Given
    ctx = preview_context
    path = ctx.root / str(ctx.agent_id) / "workspace" / "report.pdf"
    with path.open("wb") as stream:
        stream.truncate(20 * 1024 * 1024 + 1)
    reader = AsyncMock(side_effect=AssertionError("Oversized local files must not be hashed or read"))
    monkeypatch.setattr(ctx.storage, "read_bytes_bounded", reader)
    monkeypatch.setattr(ctx.storage, "read_bytes", reader)
    snapshot_reader = Mock(side_effect=AssertionError("Oversized local files must not be hashed or read"))
    monkeypatch.setattr(local_snapshot, "read_bounded", snapshot_reader)
    # When
    response = await ctx.client.get(
        f"{ctx.url}/{endpoint}", params={"path": "workspace/report.pdf", "version_token": "stale"}, headers=ctx.headers
    )
    # Then
    assert response.status_code == 413
    assert response.json() == {"detail": "Preview exceeds 20 MiB"}
    assert response.headers["cache-control"] == "no-store"
    reader.assert_not_awaited()
    snapshot_reader.assert_not_called()


async def test_bytes_reject_growth_during_read_at_actual_byte_limit(preview_context, monkeypatch):
    # Given
    ctx = preview_context
    key = f"{ctx.agent_id}/workspace/report.pdf"
    path = ctx.root / key
    path.write_bytes(b"12345678")
    version = await ctx.storage.get_version(key)
    monkeypatch.setattr(file_previews, "MAX_PREVIEW_BYTES", 8)
    original = local_snapshot.read_bounded
    observed = []

    def growing_read(stream, maximum):
        with path.open("ab") as writer:
            writer.write(b"overflow")
        observed.append(stream)
        return original(stream, maximum)

    monkeypatch.setattr(local_snapshot, "read_bounded", growing_read)
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-bytes",
        params={"path": "workspace/report.pdf", "version_token": version.token},
        headers=ctx.headers,
    )
    # Then
    assert response.status_code == 413
    assert [stream.closed for stream in observed] == [True]


async def test_bytes_allow_exact_limit_when_file_is_unchanged(preview_context, monkeypatch):
    # Given
    ctx = preview_context
    content = b"%PDF-preview"
    monkeypatch.setattr(file_previews, "MAX_PREVIEW_BYTES", len(content))
    version = await ctx.storage.get_version(f"{ctx.agent_id}/workspace/report.pdf")
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-bytes",
        params={"path": "workspace/report.pdf", "version_token": version.token},
        headers=ctx.headers,
    )
    # Then
    assert response.status_code == 200
    assert response.content == content


async def test_preview_rejects_symlink_swap_when_it_occurs_after_path_validation(preview_context, monkeypatch):
    # Given
    ctx = preview_context
    path = ctx.root / str(ctx.agent_id) / "workspace" / "report.pdf"
    secret = ctx.root / "private.txt"
    secret.write_bytes(b"private")
    original = ctx.storage.get_version_bounded

    async def swapped_read(key, maximum):
        path.unlink()
        path.symlink_to(secret)
        return await original(key, maximum)

    monkeypatch.setattr(ctx.storage, "get_version_bounded", swapped_read)
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-metadata", params={"path": "workspace/report.pdf"}, headers=ctx.headers
    )
    # Then
    assert response.status_code == 403
    assert b"private" not in response.content


async def test_preview_rejects_nonregular_file_without_opening_a_fifo(preview_context):
    # Given
    ctx = preview_context
    os.mkfifo(ctx.root / str(ctx.agent_id) / "workspace" / "pipe")
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-metadata", params={"path": "workspace/pipe"}, headers=ctx.headers
    )
    # Then
    assert response.status_code == 404


async def test_fallback_metadata_uses_primary_identity_after_bounded_promotion(preview_context, monkeypatch):
    # Given
    ctx = preview_context
    primary = LocalStorageBackend(str(ctx.root / "primary"))
    fallback = FallbackStorageBackend(primary, ctx.storage)
    monkeypatch.setattr(file_previews, "get_storage_backend", lambda: fallback)
    monkeypatch.setattr(ctx.storage, "read_bytes", AsyncMock(side_effect=AssertionError("Unbounded legacy read")))
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-metadata", params={"path": "workspace/report.pdf"}, headers=ctx.headers
    )
    # Then
    expected = await primary.get_version(f"{ctx.agent_id}/workspace/report.pdf")
    assert response.status_code == 200
    assert response.json()["version_token"] == expected.token
    assert response.json()["size"] == len(b"%PDF-preview")


async def test_preview_validation_errors_are_uncacheable(preview_context):
    # Given
    ctx = preview_context
    # When
    response = await ctx.client.get(
        f"{ctx.url}/preview-bytes", params={"path": "workspace/report.pdf"}, headers=ctx.headers
    )
    # Then
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_fallback_version_rejects_oversize_legacy_before_promotion(tmp_path, monkeypatch):
    # Given
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.pdf", b"too large")
    storage = FallbackStorageBackend(primary, legacy)
    promoter = AsyncMock(side_effect=AssertionError("Oversized legacy file must not be promoted"))
    monkeypatch.setattr(primary, "create_bytes_if_absent", promoter)
    # When / Then
    with pytest.raises(StorageReadLimitExceededError):
        await storage.get_version_bounded("report.pdf", 8)
    promoter.assert_not_awaited()


async def test_fallback_version_uses_primary_winner_when_upload_races_promotion(tmp_path, monkeypatch):
    # Given
    primary = LocalStorageBackend(str(tmp_path / "primary"))
    legacy = LocalStorageBackend(str(tmp_path / "legacy"))
    await legacy.write_bytes("report.pdf", b"old")
    storage = FallbackStorageBackend(primary, legacy)
    original = legacy.read_bytes_bounded

    async def raced_read(key, maximum):
        data = await original(key, maximum)
        await primary.write_bytes(key, b"winning upload")
        return data

    monkeypatch.setattr(legacy, "read_bytes_bounded", raced_read)
    # When
    version = await storage.get_version_bounded("report.pdf", 20)
    # Then
    expected = await primary.get_version("report.pdf")
    assert version.token == expected.token
    assert version.size == len(b"winning upload")


@pytest.mark.parametrize("route", ["content", "text-preview", "csv-preview"])
async def test_a_file_one_byte_over_the_content_limit_answers_413_after_a_read_bounded_by_the_limit(
    content_context, monkeypatch, route
):
    # Given a file one byte over the limit and a spy on both bounded reads
    ctx = content_context
    name = "rows.csv" if route == "csv-preview" else "log.txt"
    await ctx.storage.write_bytes(f"{ctx.agent_id}/workspace/{name}", b"x" * (CONTENT_LIMIT + 1))
    original = ctx.storage.read_bytes_bounded
    limits: list[int] = []

    async def spy(key, maximum, **kwargs):
        limits.append(maximum)
        return await original(key, maximum, **kwargs)

    monkeypatch.setattr(ctx.storage, "read_bytes_bounded", spy)
    read_snapshot = ctx.storage.read_snapshot_bounded
    snapshot_limits: list[int] = []

    async def snapshot_spy(key, max_bytes):
        snapshot_limits.append(max_bytes)
        return await read_snapshot(key, max_bytes)

    monkeypatch.setattr(ctx.storage, "read_snapshot_bounded", snapshot_spy)
    # When
    path = f"workspace/{name}"
    request = (
        files_api.read_file(agent_id=ctx.agent_id, path=path, current_user=ctx.user)
        if route == "content"
        else files_api.preview_file(agent_id=ctx.agent_id, path=path, current_user=ctx.user)
    )
    with pytest.raises(HTTPException) as exc:
        await request
    # Then the limit is named, nothing beyond it was requested, and no body came back
    assert exc.value.status_code == 413
    assert exc.value.detail == {
        "code": "file_too_large",
        "message": f"File is larger than the {CONTENT_LIMIT}-byte limit. Download it instead.",
        "max_bytes": CONTENT_LIMIT,
    }
    assert set(limits) <= {CONTENT_LIMIT}
    assert snapshot_limits == ([CONTENT_LIMIT] if route == "content" else [])
