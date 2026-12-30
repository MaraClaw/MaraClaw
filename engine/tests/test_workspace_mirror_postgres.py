"""Workspace mirror passes against live PostgreSQL and the loopback S3 provider (``MARACLAW_TEST_POSTGRES_DSN``)."""

import asyncio
import itertools
import os
import shutil
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from uuid import UUID, uuid4

import pytest

from agent_deletion_fixtures import deletion_scenario
from app.api import files
from app.config import get_settings
from app.dao.agent_storage_dao import agent_storage_dao
from app.dao.workspace_mirror_entry_dao import workspace_mirror_entry_dao
from app.db.errors import DbError
from app.db.session import connection_ctx
from app.services import workspace_mirror, workspace_mirror_ops, workspace_mirror_sides
from app.services.storage_runtime import quota_s3
from app.services.storage_runtime.base import MaterializedFile, StorageConditionalRaceError, StorageVersion
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.object_failures import StorageObjectRefusedError
from app.services.storage_runtime.quota_errors import StorageAccountingUnavailableError, StorageKeyPendingError
from app.services.workspace_mirror import (
    MirrorBusyError,
    MirrorConflictError,
    MirrorMode,
    MirrorReconcileError,
    ReconcileReport,
    SyncedFile,
    mirror_agent,
    mirror_lock,
    sync_path,
)
from app.services.workspace_mirror_local import read_or_create_generation
from app.services.workspace_mirror_plan import conflict_path
from app.services.workspace_mirror_sides import RemoteListings
from managed_storage_fixtures import quota_world
from materialize_fixtures import temp_files, temp_root
from personal_tick_fixtures import queries, record_statements
from s3_wire_server import Gate, PutFault, Throttle
from workspace_mirror_fixtures import (
    AGED_NS,
    FULL_LISTING,
    HOUR_NS,
    REUSED,
    SECOND_NS,
    Mirror,
    member_redis,
    member_storage,
    mirror,
    recorded_scope_checks,
    sha256_hex,
)

if TYPE_CHECKING:
    from app.services.storage_runtime.base import DownloadedObject

__all__ = ["deletion_scenario", "member_redis", "member_storage", "mirror", "quota_world", "temp_root"]

MANIFEST_READ = "FROM agent_workspace_mirror_entries"


async def test_a_new_guest_file_is_uploaded(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")

    report = await mirror.run()

    entry = (await mirror.entries())["workspace/a.txt"]
    assert (report.pushed, mirror.stored("workspace/a.txt"), entry.content_sha256) == (
        1,
        b"alpha",
        sha256_hex(b"alpha"),
    )


async def test_a_new_stored_object_reaches_the_guest(mirror: Mirror):
    await mirror.put("memory/notes.md", b"beta")

    report = await mirror.run()

    assert (report.pulled, mirror.read("memory/notes.md")) == (1, b"beta")


async def test_a_guest_edit_is_uploaded(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = await mirror.run()
    _ = mirror.write("workspace/a.txt", b"alpha, edited", age_ns=AGED_NS // 2)

    report = await mirror.run()

    assert (report.pushed, mirror.stored("workspace/a.txt")) == (1, b"alpha, edited")


async def test_a_storage_edit_reaches_the_guest(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = await mirror.run()
    await mirror.put("workspace/a.txt", b"stored edit")

    report = await mirror.run()

    assert (report.pulled, mirror.read("workspace/a.txt")) == (1, b"stored edit")


async def test_a_guest_delete_deletes_the_object(mirror: Mirror):
    path = mirror.write("workspace/a.txt", b"alpha")
    _ = await mirror.run()
    path.unlink()

    report = await mirror.run()

    assert (report.deleted_remote, mirror.stored("workspace/a.txt"), await mirror.entries()) == (1, None, {})


async def test_a_storage_delete_deletes_the_guest_file(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = mirror.write("soul.md", b"soul")
    _ = await mirror.run()
    await mirror.world.backend.delete(mirror.key("workspace/a.txt"))

    report = await mirror.run()

    assert (report.deleted_local, mirror.read("workspace/a.txt"), list(await mirror.entries())) == (
        1,
        None,
        ["soul.md"],
    )


async def test_an_empty_storage_listing_holds_the_whole_pass(mirror: Mirror):
    for rel in ("workspace/a.txt", "soul.md"):
        _ = mirror.write(rel, rel.encode())
    _ = await mirror.run()
    for rel in ("workspace/a.txt", "soul.md"):
        await mirror.world.backend.delete(mirror.key(rel))
    _ = mirror.write("workspace/new.txt", b"new")
    writes = mirror.store_writes()

    reports = [await mirror.run(), await mirror.run(MirrorMode.PULL_ONLY)]

    assert [(r.remote_missing_guarded, r.deleted_local, r.pushed) for r in reports] == [(True, 0, 0)] * 2
    assert (mirror.read("workspace/a.txt"), mirror.read("soul.md"), mirror.store_writes() - writes) == (
        b"workspace/a.txt",
        b"soul.md",
        0,
    )


async def test_edits_on_both_sides_keep_storage_in_place_and_the_guest_bytes_as_a_conflict_copy(mirror: Mirror):
    rel = "workspace/plan.md"
    _ = mirror.write(rel, b"v1")
    _ = await mirror.run()
    _ = mirror.write(rel, b"guest v2", age_ns=AGED_NS // 2)
    await mirror.put(rel, b"stored v2")

    report = await mirror.run()

    copy = conflict_path(rel, mirror.now())
    assert (report.conflicts, mirror.read(rel), mirror.stored(rel), mirror.read(copy)) == (
        1,
        b"stored v2",
        b"stored v2",
        b"guest v2",
    )
    assert ((await mirror.run()).pushed, mirror.stored(copy)) == (1, b"guest v2")


async def test_without_a_base_differing_sides_follow_the_conflict_rule(mirror: Mirror):
    rel = "workspace/plan.md"
    _ = mirror.write(rel, b"guest")
    await mirror.put(rel, b"stored")

    report = await mirror.run()

    copy = conflict_path(rel, mirror.now())
    assert (report.conflicts, mirror.read(rel), mirror.read(copy)) == (1, b"stored", b"guest")


async def test_a_wiped_directory_deletes_nothing_from_storage(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = mirror.write("skills/s/SKILL.md", b"skill")
    _ = await mirror.run()
    shutil.rmtree(mirror.agent_dir)
    mirror.agent_dir.mkdir()
    writes = mirror.store_writes()

    report = await mirror.run()

    assert (report.had_base, report.deleted_remote, report.pulled, mirror.store_writes() - writes) == (False, 0, 2, 0)
    assert (mirror.read("workspace/a.txt"), mirror.read("skills/s/SKILL.md")) == (b"alpha", b"skill")


async def test_mass_guest_deletes_are_held_back_and_restored(mirror: Mirror):
    paths = [f"workspace/f{index:02}.txt" for index in range(20)]
    for rel in paths:
        _ = mirror.write(rel, rel.encode())
    _ = await mirror.run()
    for rel in paths:
        (mirror.agent_dir / rel).unlink()

    report = await mirror.run()

    assert (report.had_base, report.mass_delete_guarded, report.deleted_remote, report.pulled) == (True, True, 0, 20)
    assert [mirror.read(rel) for rel in paths] == [rel.encode() for rel in paths]


async def test_mass_storage_deletes_stay_held_while_the_guest_restores_storage_over_several_passes(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    paths = [f"workspace/f{index:02}.txt" for index in range(20)]
    for rel in paths:
        _ = mirror.write(rel, rel.encode())
    _ = await mirror.run()
    for rel in paths:
        await mirror.world.backend.delete(mirror.key(rel))
    await mirror.put("workspace/uploaded.txt", b"uploaded")

    held = await mirror.run(MirrorMode.PULL_ONLY)
    ticks = itertools.count(step=100)
    # Every budget check moves the pass clock 100 seconds, so a 200-second pass uploads a single file.
    monkeypatch.setattr(workspace_mirror, "_monotonic", lambda: float(next(ticks)))
    cut = await mirror.run(budget_seconds=200)
    monkeypatch.setattr(workspace_mirror, "_monotonic", time.monotonic)
    rest = await mirror.run()

    assert [(r.mass_delete_guarded, r.deleted_local, r.pushed) for r in (held, cut, rest)] == [
        (True, 0, 0),
        (False, 0, 1),
        (False, 0, 19),
    ]
    assert [(mirror.read(rel), mirror.stored(rel)) for rel in paths] == [(rel.encode(), rel.encode()) for rel in paths]


async def test_a_restore_cut_short_by_its_budget_fails_until_a_pass_of_it_finishes(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    for rel in ("workspace/a.txt", "workspace/b.txt"):
        await mirror.put(rel, rel.encode())
    ticks = itertools.count(step=100)
    # Every budget check moves the pass clock 100 seconds, so a 200-second pass pulls a single file.
    monkeypatch.setattr(workspace_mirror, "_monotonic", lambda: float(next(ticks)))

    with pytest.raises(MirrorReconcileError) as cut:
        _ = await mirror.run(MirrorMode.PULL_ONLY, budget_seconds=200)
    finished = await mirror.run(MirrorMode.PULL_ONLY, budget_seconds=200)
    after = await mirror.run(MirrorMode.PULL_ONLY, budget_seconds=200)

    assert (cut.value.had_base, finished.had_base, finished.pulled, after.had_base) == (False, False, 1, True)
    assert (mirror.read("workspace/a.txt"), mirror.read("workspace/b.txt")) == (b"workspace/a.txt", b"workspace/b.txt")


async def test_a_guest_path_the_mirror_cannot_write_freezes_alone(mirror: Mirror):
    rel = f"workspace/{'n' * 240}.md"
    _ = mirror.write(rel, b"guest")
    await mirror.put(rel, b"stored")
    _ = mirror.write("workspace/b.txt", b"beta")

    report = await mirror.run()

    # The conflict copy's name runs past the file name limit, so only that path waits.
    assert (report.frozen, report.conflicts, report.pushed, mirror.read(rel), mirror.stored("workspace/b.txt")) == (
        1,
        0,
        1,
        b"guest",
        b"beta",
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
async def test_an_unreadable_guest_directory_freezes_only_the_paths_below_it(mirror: Mirror):
    _ = mirror.write("workspace/locked/a.txt", b"alpha")
    _ = await mirror.run()
    _ = mirror.write("workspace/b.txt", b"beta")
    locked = mirror.agent_dir / "workspace/locked"
    locked.chmod(0)
    try:
        report = await mirror.run()
    finally:
        locked.chmod(0o755)

    assert (report.frozen, report.deleted_remote, report.pushed) == (1, 0, 1)
    assert (mirror.stored("workspace/locked/a.txt"), mirror.stored("workspace/b.txt")) == (b"alpha", b"beta")


async def test_a_settling_guest_file_waits(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"half written", age_ns=SECOND_NS)

    report = await mirror.run()

    assert (report.frozen, report.pushed, mirror.stored("workspace/a.txt"), await mirror.entries()) == (1, 0, None, {})


async def test_symlinks_and_hard_links_are_not_mirrored(mirror: Mirror, tmp_path: Path):
    outside = tmp_path / "outside.txt"
    _ = outside.write_bytes(b"secret")
    (mirror.agent_dir / "workspace").mkdir()
    (mirror.agent_dir / "workspace/link.txt").symlink_to(outside)
    hard = mirror.write("workspace/hard.txt", b"linked")
    (mirror.agent_dir / "workspace/hard-too.txt").hardlink_to(hard)

    report = await mirror.run()

    names = ("workspace/link.txt", "workspace/hard.txt", "workspace/hard-too.txt")
    assert (report.pushed, report.frozen, [mirror.stored(rel) for rel in names]) == (0, 2, [None, None, None])


async def test_a_symlinked_scope_directory_freezes_instead_of_deleting(mirror: Mirror, tmp_path: Path):
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = await mirror.run()
    moved = tmp_path / "moved"
    (mirror.agent_dir / "workspace").rename(moved)
    (mirror.agent_dir / "workspace").symlink_to(moved)

    report = await mirror.run()

    assert (report.deleted_remote, report.frozen, mirror.stored("workspace/a.txt")) == (0, 1, b"alpha")
    assert list(await mirror.entries()) == ["workspace/a.txt"]


async def test_out_of_scope_files_and_objects_are_left_alone(mirror: Mirror):
    local_only = (".env", "openclaw.json", "workspace/.git/config", "workspace/node_modules/x.js", "memory/a.sqlite")
    for rel in local_only:
        _ = mirror.write(rel, b"local only")
    await mirror.put("uploads/report.bin", b"stored only")
    await mirror.put("workspace/.hidden", b"stored only")

    report = await mirror.run()

    assert (report, [mirror.stored(rel) for rel in local_only]) == (ReconcileReport(), [None] * len(local_only))
    assert (mirror.stored("uploads/report.bin"), mirror.read("workspace/.hidden")) == (b"stored only", None)


async def test_a_deleted_root_file_is_restored(mirror: Mirror):
    path = mirror.write("soul.md", b"I am")
    _ = await mirror.run()
    path.unlink()

    report = await mirror.run()

    assert (report.pulled, report.deleted_remote, mirror.read("soul.md"), mirror.stored("soul.md")) == (
        1,
        0,
        b"I am",
        b"I am",
    )


async def test_a_file_over_the_plan_cap_is_skipped_until_it_changes(mirror: Mirror):
    mirror.world.scale(10_000, 8)
    rel = "workspace/big.bin"
    _ = mirror.write(rel, b"x" * 16)

    first = await mirror.run()
    skipped = (await mirror.entries())[rel]
    unchanged = await mirror.run()
    _ = mirror.write(rel, b"small", age_ns=AGED_NS // 2)
    changed = await mirror.run()

    assert (first.too_large, skipped.skip_reason, unchanged.too_large, unchanged.pushed) == (1, "too_large", 0, 0)
    assert (changed.pushed, mirror.stored(rel), (await mirror.entries())[rel].skip_reason) == (1, b"small", None)


async def test_a_file_over_the_plan_cap_is_offered_again_after_an_hour(mirror: Mirror):
    mirror.world.scale(10_000, 8)
    _ = mirror.write("workspace/big.bin", b"x" * 16)
    _ = await mirror.run()
    mirror.clock.now_ns += 2 * HOUR_NS

    report = await mirror.run()

    assert (report.too_large, mirror.stored("workspace/big.bin")) == (1, None)


async def test_the_storage_limit_stops_uploads_but_not_downloads(mirror: Mirror):
    mirror.world.scale(10, 100)
    await mirror.put("workspace/r.txt", b"rr")
    for name, data in (("a", b"aaaaa"), ("b", b"bbbbb"), ("c", b"c")):
        _ = mirror.write(f"workspace/{name}.txt", data)

    report = await mirror.run()

    assert (report.quota_exhausted, report.pushed, report.pulled, mirror.read("workspace/r.txt")) == (
        True,
        1,
        1,
        b"rr",
    )
    assert [mirror.stored(f"workspace/{name}.txt") for name in "abc"] == [b"aaaaa", None, None]


async def test_pull_only_never_writes_to_storage(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")
    gone = mirror.write("workspace/gone.txt", b"gone")
    _ = await mirror.run()
    _ = mirror.write("workspace/a.txt", b"alpha, edited", age_ns=AGED_NS // 2)
    _ = mirror.write("workspace/new.txt", b"new")
    gone.unlink()
    await mirror.put("workspace/r.txt", b"stored")
    writes = mirror.store_writes()

    report = await mirror.run(MirrorMode.PULL_ONLY)

    assert (report.pulled, report.pushed, report.deleted_remote, mirror.store_writes() - writes) == (1, 0, 0, 0)
    assert (mirror.read("workspace/r.txt"), mirror.stored("workspace/a.txt"), mirror.stored("workspace/new.txt")) == (
        b"stored",
        b"alpha",
        None,
    )


async def test_unchanged_bytes_under_a_new_stamp_are_recorded_without_an_upload(mirror: Mirror):
    path = mirror.write("workspace/a.txt", b"alpha")
    _ = await mirror.run()
    before = (await mirror.entries())["workspace/a.txt"]
    os.utime(path, ns=(mirror.clock.now_ns - AGED_NS // 2, mirror.clock.now_ns - AGED_NS // 2))
    puts = mirror.world.s3.state.count("PUT")

    report = await mirror.run()

    after = (await mirror.entries())["workspace/a.txt"]
    assert (report.pushed, mirror.world.s3.state.count("PUT") - puts) == (0, 0)
    assert (after.local_mtime_ns, after.content_sha256) == (mirror.clock.now_ns - AGED_NS // 2, before.content_sha256)


async def test_sync_path_uploads_a_settling_guest_file_at_once(mirror: Mirror):
    rel = "workspace/out/report.txt"
    _ = mirror.write(rel, b"report", age_ns=SECOND_NS)

    synced = await sync_path(await mirror.agent(), rel)

    assert (synced, mirror.stored(rel)) == (SyncedFile(rel, mirror.key(rel), 6), b"report")


async def test_sync_path_brings_a_newer_stored_version_to_the_guest_first(mirror: Mirror):
    rel = "workspace/out/report.txt"
    _ = mirror.write(rel, b"report")
    _ = await mirror.run()
    await mirror.put(rel, b"report, revised")

    synced = await sync_path(await mirror.agent(), rel)

    assert (synced.size_bytes, mirror.read(rel)) == (len(b"report, revised"), b"report, revised")


async def test_sync_path_reports_a_conflict_with_the_saved_copy(mirror: Mirror):
    rel = "workspace/out/report.txt"
    _ = mirror.write(rel, b"v1")
    _ = await mirror.run()
    _ = mirror.write(rel, b"guest v2", age_ns=AGED_NS // 2)
    await mirror.put(rel, b"stored v2")

    with pytest.raises(MirrorConflictError) as caught:
        _ = await sync_path(await mirror.agent(), rel)

    copy = conflict_path(rel, mirror.now())
    assert (caught.value.conflict_path, mirror.read(rel), mirror.read(copy)) == (copy, b"stored v2", b"guest v2")


@pytest.mark.parametrize(("listed", "error"), [((), MirrorBusyError), (("workspace/other.txt",), FileNotFoundError)])
async def test_sync_path_neither_deletes_nor_uploads_a_file_whose_stored_copy_vanished(
    mirror: Mirror, listed: tuple[str, ...], error: type[Exception]
):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"alpha")
    _ = await mirror.run()
    await mirror.world.backend.delete(mirror.key(rel))
    for other in listed:
        await mirror.put(other, b"other")

    with pytest.raises(error):
        _ = await sync_path(await mirror.agent(), rel)

    assert (mirror.read(rel), mirror.stored(rel)) == (b"alpha", None)


async def test_sync_path_of_a_stored_file_reads_only_its_manifest_row(mirror: Mirror, monkeypatch: pytest.MonkeyPatch):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"alpha")
    _ = mirror.write("workspace/b.txt", b"beta")
    _ = await mirror.run()
    agent = await mirror.agent()
    statements = record_statements(monkeypatch)

    synced = await sync_path(agent, rel)

    (read,) = queries(statements, MANIFEST_READ)
    assert "path = %(path)s" in read
    assert "ORDER BY path" not in read
    assert synced == SyncedFile(rel, mirror.key(rel), 5)


async def test_sync_path_of_a_file_storage_lacks_reads_the_manifest_once(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    rel = "workspace/b.txt"
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = await mirror.run()
    _ = mirror.write(rel, b"beta")
    agent = await mirror.agent()
    statements = record_statements(monkeypatch)

    _ = await sync_path(agent, rel)

    (read,) = queries(statements, MANIFEST_READ)
    assert "ORDER BY path" in read
    assert mirror.stored(rel) == b"beta"


async def test_sync_path_never_decides_on_a_row_of_another_generation(mirror: Mirror):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"v1")
    _ = await mirror.run()
    entry = (await mirror.entries())[rel]
    await workspace_mirror_entry_dao.upsert(replace(entry, generation=uuid4()))
    _ = mirror.write(rel, b"guest v2", age_ns=AGED_NS // 2)

    with pytest.raises(MirrorConflictError) as caught:
        _ = await sync_path(await mirror.agent(), rel)

    assert (mirror.stored(rel), mirror.read(caught.value.conflict_path)) == (b"v1", b"guest v2")


async def test_a_row_outside_the_scope_does_not_make_an_empty_bucket_look_wiped(mirror: Mirror):
    old, rel = "workspace/a.txt", "workspace/b.txt"
    _ = mirror.write(old, b"alpha")
    _ = await mirror.run()
    entry = (await mirror.entries())[old]
    await workspace_mirror_entry_dao.upsert(replace(entry, path="workspace/.git/config"))
    _ = await workspace_mirror_entry_dao.delete_paths(mirror.agent_id, [old])
    await mirror.world.backend.delete(mirror.key(old))
    _ = mirror.write(rel, b"beta")

    synced = await sync_path(await mirror.agent(), rel)

    assert (synced.size_bytes, mirror.stored(rel)) == (4, b"beta")


async def test_an_object_storage_refuses_to_serve_is_skipped_while_every_later_path_syncs(mirror: Mirror):
    gone = mirror.write("workspace/d.txt", b"delete me")
    _ = await mirror.run()
    gone.unlink()
    await mirror.put("workspace/a.bin", b"cold")
    mirror.archive("workspace/a.bin")
    _ = mirror.write("workspace/b.txt", b"b")
    await mirror.put("workspace/c.txt", b"c")

    report = await mirror.run()

    assert (report.refused, report.failed, report.pushed, report.pulled, report.deleted_remote) == (1, 0, 1, 1, 1)
    assert (mirror.stored("workspace/b.txt"), mirror.read("workspace/c.txt"), mirror.stored("workspace/d.txt")) == (
        b"b",
        b"c",
        None,
    )
    refused = (await mirror.entries())["workspace/a.bin"]
    assert (refused.skip_reason, refused.remote_etag, refused.remote_token, mirror.stored("workspace/a.bin")) == (
        "refused",
        None,
        None,
        b"cold",
    )


async def test_a_pass_with_a_refused_path_never_finishes_its_generation(mirror: Mirror):
    await mirror.put("workspace/a.bin", b"cold")
    mirror.archive("workspace/a.bin")
    await mirror.put("workspace/b.txt", b"b")

    first = await mirror.run()
    mirror.thaw("workspace/a.bin")
    mirror.clock.now_ns += 2 * HOUR_NS
    second = await mirror.run()
    third = await mirror.run()

    assert [(r.had_base, r.refused, r.pulled, r.finished) for r in (first, second, third)] == [
        (False, 1, 1, False),
        (False, 0, 1, True),
        (True, 0, 0, True),
    ]
    assert (mirror.read("workspace/a.bin"), (await mirror.entries())["workspace/a.bin"].skip_reason) == (b"cold", None)


async def test_a_failed_pull_leaves_no_base_that_could_delete_the_stored_object(mirror: Mirror):
    rel = "workspace/a.bin"
    await mirror.put(rel, b"cold")
    mirror.archive(rel)

    first = await mirror.run()
    writes, downloads = mirror.store_writes(), mirror.downloads(rel)
    waiting = await mirror.run()
    mirror.clock.now_ns += 2 * HOUR_NS
    retried = await mirror.run()

    assert [(r.refused, r.deleted_remote, r.pulled) for r in (first, waiting, retried)] == [(1, 0, 0)] * 3
    assert (mirror.store_writes() - writes, mirror.downloads(rel) - downloads) == (0, 1)
    assert (mirror.stored(rel), mirror.read(rel), (await mirror.entries())[rel].remote_etag) == (b"cold", None, None)


async def test_a_refused_path_with_a_guest_file_keeps_both_sides_and_makes_no_conflict_copy(mirror: Mirror):
    rel = "workspace/a.bin"
    _ = mirror.write(rel, b"guest")
    await mirror.put(rel, b"cold")
    mirror.archive(rel)

    report = await mirror.run()

    assert (report.refused, report.conflicts, mirror.read(rel), mirror.stored(rel)) == (1, 0, b"guest", b"cold")
    assert (mirror.agent_dir / "workspace/conflicts").exists() is False


async def test_a_refused_path_is_forgotten_once_neither_side_holds_it(mirror: Mirror):
    rel = "workspace/a.bin"
    await mirror.put(rel, b"cold")
    mirror.archive(rel)
    _ = await mirror.run()
    await mirror.world.backend.delete(mirror.key(rel))

    report = await mirror.run()

    assert (report.refused, report.deleted_remote, await mirror.entries()) == (0, 0, {})


async def test_a_restore_with_a_refused_path_fails_but_keeps_what_it_pulled(mirror: Mirror):
    await mirror.put("workspace/a.bin", b"cold")
    mirror.archive("workspace/a.bin")
    await mirror.put("workspace/b.txt", b"b")

    with pytest.raises(MirrorReconcileError) as failed:
        _ = await mirror.run(MirrorMode.PULL_ONLY)
    with pytest.raises(MirrorReconcileError):
        _ = await mirror.run(MirrorMode.PULL_ONLY)
    mirror.thaw("workspace/a.bin")
    mirror.clock.now_ns += 2 * HOUR_NS
    finished = await mirror.run(MirrorMode.PULL_ONLY)

    assert (failed.value.had_base, mirror.read("workspace/b.txt"), mirror.read("workspace/a.bin")) == (
        False,
        b"b",
        b"cold",
    )
    assert (finished.finished, finished.pulled) == (True, 1)


async def _assert_the_pass_stops_before(mirror: Mirror, later: str) -> None:
    with pytest.raises(MirrorReconcileError):
        _ = await mirror.run()

    assert mirror.stored(later) is None


async def test_a_provider_that_denies_a_download_still_stops_the_pass(mirror: Mirror):
    await mirror.put("workspace/a.txt", b"stored")
    mirror.world.s3.state.throttles[("GET", mirror.key("workspace/a.txt"))] = Throttle(
        status=403, code="AccessDenied", remaining=100
    )
    _ = mirror.write("workspace/z.txt", b"later")

    await _assert_the_pass_stops_before(mirror, "workspace/z.txt")


async def test_a_provider_that_denies_an_upload_still_stops_the_pass(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"guest")
    fault: PutFault = "reject_403"
    mirror.world.s3.state.put_faults[mirror.key("workspace/a.txt")] = fault
    _ = mirror.write("workspace/z.txt", b"later")

    await _assert_the_pass_stops_before(mirror, "workspace/z.txt")


async def test_a_provider_that_denies_a_delete_still_stops_the_pass(mirror: Mirror):
    gone = mirror.write("workspace/a.txt", b"guest")
    _ = await mirror.run()
    gone.unlink()
    mirror.world.s3.state.refused_deletes.add(mirror.key("workspace/a.txt"))
    _ = mirror.write("workspace/z.txt", b"later")

    await _assert_the_pass_stops_before(mirror, "workspace/z.txt")
    assert mirror.stored("workspace/a.txt") == b"guest"


async def test_a_conditional_race_freezes_the_path_for_the_pass_and_the_next_pass_retries_it(mirror: Mirror):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"alpha")
    _ = mirror.write("workspace/b.txt", b"beta")
    fault: PutFault = "reject_409"
    mirror.world.s3.state.put_faults[mirror.key(rel)] = fault

    raced = await mirror.run()
    del mirror.world.s3.state.put_faults[mirror.key(rel)]
    retried = await mirror.run()

    assert (raced.failed, raced.pushed, raced.finished, mirror.stored("workspace/b.txt")) == (1, 1, False, b"beta")
    assert (retried.failed, retried.pushed, mirror.stored(rel)) == (0, 1, b"alpha")
    await mirror.world.assert_ledger_consistent()


async def test_a_transient_failure_of_an_upload_keeps_its_base_so_the_next_pass_pushes_the_edit(mirror: Mirror):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"v1")
    _ = await mirror.run()
    _ = mirror.write(rel, b"v2 edit", age_ns=AGED_NS // 2)
    fault: PutFault = "reject_409"
    mirror.world.s3.state.put_faults[mirror.key(rel)] = fault

    raced = await mirror.run()
    del mirror.world.s3.state.put_faults[mirror.key(rel)]
    retried = await mirror.run()

    assert (raced.failed, raced.pushed, raced.conflicts) == (1, 0, 0)
    assert (retried.pushed, retried.conflicts, mirror.stored(rel), mirror.read(rel)) == (1, 0, b"v2 edit", b"v2 edit")


def _settling_guest_file(mirror: Mirror, rel: str) -> None:
    _ = mirror.write(rel, b"guest", age_ns=SECOND_NS)


def _hard_linked_guest_file(mirror: Mirror, rel: str) -> None:
    (mirror.agent_dir / "workspace/linked.bin").hardlink_to(mirror.write(rel, b"guest"))


@pytest.mark.parametrize(
    "freeze",
    [
        pytest.param(_settling_guest_file, id="settling"),
        pytest.param(_hard_linked_guest_file, id="hard-link"),
    ],
)
async def test_a_refused_path_that_is_frozen_still_keeps_the_generation_pending(
    mirror: Mirror, freeze: Callable[[Mirror, str], None]
):
    rel = "workspace/a.bin"
    await mirror.put(rel, b"cold")
    mirror.archive(rel)
    await mirror.put("workspace/b.txt", b"b")
    first = await mirror.run()
    freeze(mirror, rel)

    second = await mirror.run()
    third = await mirror.run()

    assert [(r.had_base, r.refused, r.finished) for r in (first, second, third)] == [(False, 1, False)] * 3
    assert (mirror.stored(rel), mirror.read(rel)) == (b"cold", b"guest")


async def _synced_then_edited_in_storage(mirror: Mirror, rel: str, *, guest_edit: bool) -> None:
    """A synced file, then a stored edit, and a guest edit too when asked: the next pass pulls or compares."""
    _ = mirror.write(rel, b"v1")
    _ = await mirror.run()
    await mirror.put(rel, b"v2")
    if guest_edit:
        _ = mirror.write(rel, b"guest edit", age_ns=AGED_NS // 2)


@contextmanager
def _downloads_that_race(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    async def raced(key: str, destination: BinaryIO, *, expected: StorageVersion, max_bytes: int) -> DownloadedObject:
        raise StorageConditionalRaceError(key, 3)

    with monkeypatch.context() as patched:
        patched.setattr(mirror.world.backend, "download_to", raced)
        yield


@pytest.mark.parametrize("guest_edit", [False, True], ids=["pull", "compare"])
async def test_a_download_that_failed_transiently_leaves_no_base_to_delete_the_stored_object_later(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch, guest_edit: bool
):
    rel = "workspace/a.txt"
    await _synced_then_edited_in_storage(mirror, rel, guest_edit=guest_edit)
    with _downloads_that_race(mirror, monkeypatch):
        failed = await mirror.run()
    rows_after_the_failure = await mirror.entries()
    (mirror.agent_dir / rel).unlink()
    await mirror.put(rel, b"v1")

    retried = await mirror.run()

    assert (failed.failed, failed.finished, rows_after_the_failure) == (1, False, {})
    assert (retried.deleted_remote, retried.pulled, mirror.stored(rel), mirror.read(rel)) == (0, 1, b"v1", b"v1")


async def test_a_database_error_while_dropping_a_base_after_a_failed_download_stops_the_pass(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    await _synced_then_edited_in_storage(mirror, "workspace/a.txt", guest_edit=False)
    _ = mirror.write("workspace/z.txt", b"later")

    async def unreachable(agent_id: UUID, paths: Sequence[str]) -> int:
        raise DbError("manifest unreachable")

    monkeypatch.setattr(workspace_mirror.workspace_mirror_entry_dao, "delete_paths", unreachable)
    with _downloads_that_race(mirror, monkeypatch), pytest.raises(MirrorReconcileError) as stopped:
        _ = await mirror.run()

    assert (type(stopped.value.__cause__), mirror.stored("workspace/z.txt")) == (DbError, None)


async def test_sync_path_still_surfaces_a_refused_object_and_records_nothing(mirror: Mirror):
    rel = "workspace/a.bin"
    _ = mirror.write(rel, b"guest")
    await mirror.put(rel, b"cold")
    mirror.archive(rel)

    with pytest.raises(StorageObjectRefusedError):
        _ = await sync_path(await mirror.agent(), rel)

    assert (mirror.read(rel), mirror.stored(rel), await mirror.entries()) == (b"guest", b"cold", {})


async def test_mirror_agent_returns_the_report_of_a_pass_that_skipped_a_refused_path(mirror: Mirror):
    await mirror.put("workspace/a.bin", b"cold")
    mirror.archive("workspace/a.bin")
    _ = mirror.write("workspace/b.txt", b"b")

    report = await mirror_agent(await mirror.agent())

    assert report is not None
    assert (report.refused, report.pushed, mirror.stored("workspace/b.txt")) == (1, 1, b"b")


async def test_mirror_agent_runs_a_full_pass_under_the_agent_locks(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")

    report = await mirror_agent(await mirror.agent())

    assert report is not None
    assert (report.pushed, mirror.stored("workspace/a.txt")) == (1, b"alpha")


async def test_mirror_agent_skips_an_agent_whose_mirror_lock_is_held(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")

    async with mirror_lock(mirror.agent_dir, wait_seconds=0):
        report = await mirror_agent(await mirror.agent())

    assert (report, mirror.stored("workspace/a.txt")) == (None, None)


async def test_a_file_rewritten_during_its_upload_is_pushed_again_by_the_next_pass(mirror: Mirror):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"first version")
    gate = Gate()
    mirror.world.s3.state.gates[mirror.key(rel)] = gate
    task = asyncio.create_task(mirror.run())

    assert await asyncio.to_thread(gate.arrived.wait, 10)
    _ = mirror.write(rel, b"second version, longer", age_ns=AGED_NS // 2)
    gate.release.set()
    first = await asyncio.wait_for(task, 10)

    entry = (await mirror.entries())[rel]
    assert (first.pushed, mirror.stored(rel), entry.content_sha256) == (0, b"first version", None)
    del mirror.world.s3.state.gates[mirror.key(rel)]

    second = await mirror.run()

    entry = (await mirror.entries())[rel]
    assert (second.pushed, second.pulled, second.conflicts) == (1, 0, 0)
    assert (mirror.stored(rel), entry.content_sha256) == (
        b"second version, longer",
        sha256_hex(b"second version, longer"),
    )
    await mirror.world.assert_ledger_consistent()


async def test_an_unreachable_quota_ledger_is_a_retryable_outcome_never_a_quota_refusal(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    _ = mirror.write("workspace/a.txt", b"alpha")
    await mirror.put("workspace/r.txt", b"stored")

    async def unreachable(*args: object) -> object:
        raise StorageAccountingUnavailableError

    with monkeypatch.context() as patch:
        patch.setattr(quota_s3, "reserve_write", unreachable)
        report = await mirror.run()

    assert (report.accounting_unavailable, report.quota_exhausted, report.pushed, report.pulled) == (True, False, 0, 1)
    assert (mirror.stored("workspace/a.txt"), "workspace/a.txt" in await mirror.entries()) == (None, False)

    retried = await mirror.run()

    assert (retried.pushed, mirror.stored("workspace/a.txt")) == (1, b"alpha")


async def listed_pass(
    mirror: Mirror, listings: RemoteListings, *, budget_seconds: float = workspace_mirror.PASS_BUDGET_SECONDS
) -> tuple[ReconcileReport, tuple[int, int]]:
    """One worker pass keeping its listing in `listings`, and the LIST and HEAD requests it made."""
    lists, heads = mirror.listing_requests()
    report = await mirror.run(listings=listings, budget_seconds=budget_seconds)
    after_lists, after_heads = mirror.listing_requests()
    return report, (after_lists - lists, after_heads - heads)


async def test_idle_passes_reuse_the_listing_and_the_pass_own_pushes_cost_one_more_listing(mirror: Mirror):
    _ = mirror.write("workspace/a.txt", b"alpha")
    _ = mirror.write("soul.md", b"soul")
    listings = RemoteListings()

    first = [await listed_pass(mirror, listings) for _ in range(4)]
    _ = mirror.write("workspace/a.txt", b"alpha, edited", age_ns=AGED_NS // 2)
    edited = [await listed_pass(mirror, listings) for _ in range(3)]

    assert [(report.pushed, requests[0]) for report, requests in first + edited] == [
        (2, FULL_LISTING[0]),
        (0, FULL_LISTING[0]),
        (0, 0),
        (0, 0),
        (1, 0),
        (0, FULL_LISTING[0]),
        (0, 0),
    ]
    assert [requests for report, requests in first + edited if not report.changed] == [
        FULL_LISTING,
        REUSED,
        REUSED,
        FULL_LISTING,
        REUSED,
    ]
    assert mirror.stored("workspace/a.txt") == b"alpha, edited"


async def test_an_idle_pass_checks_no_path_that_a_side_holds(mirror: Mirror, monkeypatch: pytest.MonkeyPatch):
    kept = {"workspace/a.txt", "workspace/b.txt"}
    for rel in kept:
        _ = mirror.write(rel, rel.encode())
    listings = RemoteListings()
    for _ in range(2):
        _ = await listed_pass(mirror, listings)
    checked = recorded_scope_checks(monkeypatch)

    _, requests = await listed_pass(mirror, listings)

    assert (requests, checked) == (REUSED, [])

    row = (await mirror.entries())["workspace/a.txt"]
    leftover = ["workspace/.hidden", "workspace/gone.txt"]
    for rel in leftover:
        await workspace_mirror_entry_dao.upsert(replace(row, path=rel))

    _ = await listed_pass(mirror, listings)

    assert (sorted(checked), set(await mirror.entries())) == (leftover, kept)


async def test_a_same_size_files_api_write_between_passes_reaches_the_guest_on_the_next_pass(
    mirror: Mirror, member_storage: FallbackStorageBackend
):
    rel = "workspace/a.txt"
    _ = mirror.write(rel, b"alpha")
    listings = RemoteListings()
    idle = [await listed_pass(mirror, listings) for _ in range(3)]
    assert idle[-1][1] == REUSED
    charged = await mirror.world.usage(mirror.agent_id)

    written = await files._write_workspace_file(
        mirror.world.scenario["owner"], await mirror.agent(), rel, files.FileWrite(content="omega")
    )
    assert written.ok, written.message
    assert (mirror.read(rel), mirror.stored(rel), await mirror.world.usage(mirror.agent_id)) == (
        b"alpha",
        b"omega",
        charged,
    )

    report, requests = await listed_pass(mirror, listings)

    assert (report.pulled, requests[0], mirror.read(rel)) == (1, FULL_LISTING[0], b"omega")
    assert (await listed_pass(mirror, listings))[1] == REUSED


async def test_a_storage_delete_between_passes_reaches_the_guest_on_the_next_pass(mirror: Mirror):
    for rel in ("workspace/a.txt", "workspace/b.txt"):
        _ = mirror.write(rel, rel.encode())
    listings = RemoteListings()
    idle = [await listed_pass(mirror, listings) for _ in range(3)]
    assert idle[-1][1] == REUSED

    await mirror.world.backend.delete(mirror.key("workspace/a.txt"))
    report, requests = await listed_pass(mirror, listings)

    assert (report.deleted_local, requests, mirror.read("workspace/a.txt")) == (1, FULL_LISTING, None)
    assert mirror.read("workspace/b.txt") == b"workspace/b.txt"


async def test_a_pass_its_budget_cut_short_keeps_no_listing(mirror: Mirror, monkeypatch: pytest.MonkeyPatch):
    for rel in ("workspace/a.txt", "workspace/b.txt"):
        await mirror.put(rel, rel.encode())
    ticks = itertools.count(step=100)
    # Every budget check moves the pass clock 100 seconds, so a 200-second pass pulls a single file.
    monkeypatch.setattr(workspace_mirror, "_monotonic", lambda: float(next(ticks)))
    listings = RemoteListings()

    passes = [await listed_pass(mirror, listings, budget_seconds=200) for _ in range(3)]

    assert [(report.budget_exhausted, report.pulled, requests) for report, requests in passes] == [
        (True, 1, FULL_LISTING),
        (False, 1, FULL_LISTING),
        (False, 0, REUSED),
    ]


async def test_a_listing_an_error_interrupts_is_not_kept(mirror: Mirror):
    await mirror.put("memory/notes.md", b"notes")
    mirror.world.s3.state.throttles[("LIST", mirror.key("skills/"))] = Throttle(status=403, code="AccessDenied")
    listings = RemoteListings()

    with pytest.raises(MirrorReconcileError):
        _ = await mirror.run(listings=listings)
    interrupted = mirror.listing_requests()
    passes = [await listed_pass(mirror, listings) for _ in range(2)]

    assert interrupted == (4, 0)
    assert [(report.pulled, requests) for report, requests in passes] == [(1, FULL_LISTING), (0, REUSED)]


async def test_a_restarted_worker_lists_every_agent_in_full_again(mirror: Mirror):
    await mirror.put("memory/notes.md", b"notes")
    before_restart, after_restart = RemoteListings(), RemoteListings()

    passes = [await listed_pass(mirror, listings) for listings in (before_restart, before_restart)]
    passes += [await listed_pass(mirror, listings) for listings in (after_restart, after_restart)]

    assert [requests for _, requests in passes] == [FULL_LISTING, REUSED, FULL_LISTING, REUSED]
    assert mirror.read("memory/notes.md") == b"notes"


async def test_a_write_that_bypasses_the_ledger_reaches_the_guest_only_at_the_backstop(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(get_settings(), "WORKSPACE_MIRROR_LISTING_BACKSTOP_SECONDS", 600.0)
    now = [0.0]
    listings = RemoteListings(clock=lambda: now[0])
    await mirror.put("memory/notes.md", b"notes")
    _ = await listed_pass(mirror, listings)
    state = mirror.world.s3.state
    with state.lock:
        state.objects[mirror.key("memory/restored.md")] = b"restored"

    now[0] = 599.0
    held = await listed_pass(mirror, listings)
    unseen = mirror.read("memory/restored.md")
    now[0] = 600.0
    backstop = await listed_pass(mirror, listings)

    assert [(report.pulled, requests) for report, requests in (held, backstop)] == [(0, REUSED), (1, FULL_LISTING)]
    assert (unseen, mirror.read("memory/restored.md")) == (None, b"restored")


async def test_while_a_managed_write_is_unresolved_every_pass_lists_in_full_and_keeps_nothing(mirror: Mirror):
    mirror.world.s3.state.put_faults[mirror.key("workspace/lost.txt")] = "reject_500"
    with pytest.raises(StorageKeyPendingError):
        await mirror.put("workspace/lost.txt", b"lost")
    listings = RemoteListings()

    passes = [await listed_pass(mirror, listings) for _ in range(2)]

    assert ([requests for _, requests in passes], listings.kept) == ([FULL_LISTING, FULL_LISTING], {})


async def test_mirror_agent_passes_the_worker_listings_to_its_pass(mirror: Mirror):
    await mirror.put("memory/notes.md", b"notes")
    listings = RemoteListings()

    reports = [await mirror_agent(await mirror.agent(), listings) for _ in range(2)]
    before = mirror.listing_requests()
    third = await mirror_agent(await mirror.agent(), listings)

    assert [report.pulled if report else None for report in [*reports, third]] == [1, 0, 0]
    assert (mirror.listing_requests(), set(listings.kept)) == (before, {mirror.agent_id})


def staged(mirror: Mirror) -> list[Path]:
    """The mirror's temporary stage files anywhere below the guest directory."""
    return sorted(mirror.agent_dir.rglob(".mirror-*"))


@pytest.mark.parametrize("guest_edit", [False, True], ids=["pull", "compare"])
async def test_a_changed_object_is_fetched_with_one_get_no_head_and_no_process_temp_file(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch, temp_root: Path, guest_edit: bool
):
    rel = "workspace/a.txt"
    await _synced_then_edited_in_storage(mirror, rel, guest_edit=guest_edit)
    state, key = mirror.world.s3.state, mirror.key(rel)
    gets, heads = state.count("GET", key), state.count("HEAD", key)

    async def forbidden(key: str) -> MaterializedFile:
        raise AssertionError("a pull never copies the object into process scratch")

    monkeypatch.setattr(mirror.world.backend, "materialize", forbidden)
    report = await mirror.run()

    assert (report.pulled, report.conflicts, report.failed) == (int(not guest_edit), int(guest_edit), 0)
    assert (state.count("GET", key) - gets, state.count("HEAD", key) - heads, state.ranges(key)) == (1, 0, [])
    assert (mirror.read(rel), temp_files(temp_root), staged(mirror)) == (b"v2", [], [])


async def test_an_object_replaced_by_same_size_bytes_after_the_listing_is_not_published_and_its_path_freezes(
    mirror: Mirror,
):
    rel = "workspace/a.txt"
    await _synced_then_edited_in_storage(mirror, rel, guest_edit=False)
    rows = await mirror.entries()
    mirror.world.s3.state.replace_next_get[mirror.key(rel)] = b"v3"

    report = await mirror.run()

    assert (report.pulled, report.frozen, report.failed) == (0, 1, 0)
    assert (mirror.read(rel), await mirror.entries(), staged(mirror)) == (b"v1", rows, [])


async def test_a_body_that_ends_short_leaves_the_guest_file_unchanged_and_no_stage_behind(mirror: Mirror):
    rel = "workspace/a.txt"
    await _synced_then_edited_in_storage(mirror, rel, guest_edit=False)
    rows = await mirror.entries()
    mirror.world.s3.state.short_bodies[mirror.key(rel)] = 1

    report = await mirror.run()

    assert (report.pulled, report.frozen, report.failed) == (0, 1, 0)
    assert (mirror.read(rel), await mirror.entries(), staged(mirror)) == (b"v1", rows, [])


async def test_an_object_past_the_mirror_cap_freezes_its_path_without_leaving_a_stage(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    await mirror.put("workspace/big.bin", b"abcdef")
    monkeypatch.setattr(workspace_mirror_ops, "MAX_FILE_BYTES", 5)

    report = await mirror.run()

    assert (report.pulled, report.frozen, report.failed) == (0, 1, 0)
    assert (mirror.read("workspace/big.bin"), staged(mirror), await mirror.entries()) == (None, [], {})


async def test_a_pass_cancelled_during_a_gated_download_leaves_no_stage_and_no_file(mirror: Mirror):
    rel = "workspace/a.txt"
    await mirror.put(rel, b"payload")
    gate = mirror.world.s3.state.read_gates[mirror.key(rel)] = Gate(after_bytes=1)

    running = asyncio.create_task(mirror.run())
    await asyncio.to_thread(gate.arrived.wait, 10)
    assert len(staged(mirror)) == 1
    running.cancel()
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert (staged(mirror), mirror.read(rel), await mirror.entries()) == ([], None, {})
    assert await asyncio.wait_for(mirror.world.backend.lane.run(lambda: 1), 10) == 1


@pytest.fixture
def small_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passes that may examine twelve entries each, so a few dozen files take several of them."""
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 12)


async def _until_finished(mirror: Mirror, listings: RemoteListings) -> list[ReconcileReport]:
    reports: list[ReconcileReport] = []
    for _ in range(30):
        reports.append(await mirror.run(listings=listings))
        if reports[-1].finished:
            return reports
    raise AssertionError(f"no pass finished: {reports[-3:]}")


@pytest.mark.usefixtures("small_passes")
async def test_a_tree_over_the_pass_bound_converges_across_passes_with_changes_on_both_sides(mirror: Mirror):
    names = [f"workspace/big/f{number:02d}.txt" for number in range(30)]
    for rel in names:
        _ = mirror.write(rel, rel.encode())
    listings = RemoteListings()

    first = await mirror.run(listings=listings)

    # The first pass saw part of the guest tree: it compared nothing, wrote nothing and left the generation pending.
    assert (first.scan_cut, first.finished, first.pushed) == (True, False, 0)
    assert (await mirror.entries(), mirror.store_writes(), mirror.listing_requests()) == ({}, 0, (0, 0))
    assert read_or_create_generation(mirror.agent_dir)[1] is False
    # Both sides change while the scan waits.
    await mirror.put("workspace/remote.txt", b"remote")
    _ = mirror.write("workspace/big/late.txt", b"late")

    reports = await _until_finished(mirror, listings)

    assert {rel: mirror.stored(rel) for rel in names} == {rel: rel.encode() for rel in names}
    assert (mirror.read("workspace/remote.txt"), listings.scans) == (b"remote", {})
    # Storage changed while the walk waited, and the walk holds the guest side alone: it went on without starting over.
    assert (reports[-1].scan_restarts, sum(r.deleted_remote + r.deleted_local for r in reports)) == (0, 0)
    assert read_or_create_generation(mirror.agent_dir)[1] is True
    # A directory listing held open while a file is made in it may not return it: the next scan has it.
    _ = await _until_finished(mirror, listings)
    assert mirror.stored("workspace/big/late.txt") == b"late"


@pytest.mark.usefixtures("small_passes")
async def test_a_restart_rebuilds_a_paused_scan_and_promotes_nothing(mirror: Mirror):
    names = [f"workspace/f{number:02d}.txt" for number in range(30)]
    for rel in names:
        _ = mirror.write(rel, rel.encode())
    listings = RemoteListings()
    assert (await mirror.run(listings=listings)).scan_cut
    listings.close()

    assert (listings.scans, await mirror.entries(), mirror.store_writes()) == ({}, {}, 0)
    reports = await _until_finished(mirror, RemoteListings())

    assert reports[0].scan_passes == 1
    assert {rel: mirror.stored(rel) for rel in names} == {rel: rel.encode() for rel in names}


@pytest.mark.usefixtures("small_passes")
async def test_a_paused_scan_never_reads_a_path_it_has_not_seen_as_deleted(mirror: Mirror):
    kept = [f"workspace/keep/k{number}.txt" for number in range(3)]
    for rel in kept:
        _ = mirror.write(rel, rel.encode())
    assert (await mirror.run()).finished
    rows, writes = await mirror.entries(), mirror.store_writes()
    for number in range(20):
        _ = mirror.write(f"workspace/new/n{number:02d}.txt", b"new")
    (mirror.agent_dir / kept[0]).unlink()
    listings = RemoteListings()

    paused = await mirror.run(listings=listings)

    assert (paused.scan_cut, paused.deleted_remote) == (True, 0)
    assert (await mirror.entries(), mirror.store_writes()) == (rows, writes)
    assert all(mirror.stored(rel) == rel.encode() for rel in kept)
    reports = await _until_finished(mirror, listings)
    assert sum(report.deleted_remote for report in reports) == 1
    assert (mirror.stored(kept[0]), mirror.stored(kept[1])) == (None, kept[1].encode())
    assert all(mirror.stored(f"workspace/new/n{number:02d}.txt") == b"new" for number in range(20))


@pytest.mark.usefixtures("small_passes")
async def test_a_stored_change_made_while_the_scan_waits_is_not_hidden_by_it(mirror: Mirror):
    _ = mirror.write("workspace/doc.txt", b"v1")
    listings = RemoteListings()
    assert (await mirror.run(listings=listings)).finished
    assert set(listings.kept) == {mirror.agent_id}
    for number in range(30):
        _ = mirror.write(f"workspace/new/n{number:02d}.txt", b"n")
    assert (await mirror.run(listings=listings)).scan_cut
    await mirror.put("workspace/doc.txt", b"v2 from storage")

    reports = await _until_finished(mirror, listings)

    assert (mirror.read("workspace/doc.txt"), reports[-1].scan_restarts) == (b"v2 from storage", 0)


@pytest.mark.usefixtures("small_passes")
async def test_a_stored_path_that_differs_only_by_case_from_a_walked_one_stays_frozen_across_passes(mirror: Mirror):
    for number in range(30):
        _ = mirror.write(f"workspace/big/f{number:02d}.txt", b"x")
    _ = mirror.write("workspace/Report.md", b"local")
    await mirror.put("workspace/report.md", b"stored")
    listings = RemoteListings()
    assert (await mirror.run(listings=listings)).scan_cut

    reports = await _until_finished(mirror, listings)

    assert (reports[-1].frozen, reports[-1].pushed) == (2, 30)
    assert (mirror.stored("workspace/Report.md"), mirror.stored("workspace/report.md")) == (None, b"stored")
    assert mirror.read("workspace/Report.md") == b"local"


async def test_a_pending_reservation_does_not_starve_the_unrelated_paths_of_a_scan(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(workspace_mirror_sides, "MAX_ENTRIES", 4)
    await mirror.put("workspace/healthy.txt", b"other bytes")
    mirror.world.s3.state.put_faults[mirror.key("workspace/lost.txt")] = "reject_500"
    with pytest.raises(StorageKeyPendingError):
        await mirror.put("workspace/lost.txt", b"lost")
    async with connection_ctx() as db:
        assert await agent_storage_dao.listing_stamp(db, mirror.agent_id) is None
    for number in range(10):
        _ = mirror.write(f"workspace/{number}.tmp", b"skip")
    listings = RemoteListings()

    reports: list[ReconcileReport] = []
    for _ in range(6):
        reports.append(await mirror.run(listings=listings))
        # No listing can stand for an unknown stamp: none is reused or kept, and the walk never starts over for it.
        assert listings.kept == {}
        if not reports[-1].scan_cut:
            break

    assert [report.scan_cut for report in reports] == [True] * (len(reports) - 1) + [False]
    assert [report.scan_restarts for report in reports] == [0] * len(reports)
    assert (reports[-1].pulled, mirror.read("workspace/healthy.txt")) == (1, b"other bytes")


@pytest.mark.usefixtures("small_passes")
async def test_a_directory_replaced_after_the_walk_read_it_is_not_listed_as_it_was(mirror: Mirror):
    for number in range(3):
        for index in range(5):
            _ = mirror.write(f"workspace/d{number}/f{index}.txt", b"old")
    listings = RemoteListings()
    assert (await mirror.run(listings=listings)).scan_cut
    held = {file.rel for file in listings.scans[mirror.agent_id].walk.result()}
    read = next(number for number in range(3) if sum(rel.startswith(f"workspace/d{number}/") for rel in held) == 5)
    (mirror.agent_dir / f"workspace/d{read}").rename(mirror.agent_dir / "away")
    _ = mirror.write(f"workspace/d{read}/NEW.txt", b"new")

    reports = await _until_finished(mirror, listings)

    assert (reports[-1].scan_restarts, reports[-1].frozen) == (1, 0)
    assert mirror.stored(f"workspace/d{read}/NEW.txt") == b"new"
    assert [mirror.stored(f"workspace/d{read}/f{index}.txt") for index in range(5)] == [None] * 5
    kept = [number for number in range(3) if number != read]
    assert all(mirror.stored(f"workspace/d{number}/f{index}.txt") == b"old" for number in kept for index in range(5))
