"""Tree deletion and read-through promotion under the managed quota (opt-in ``MARACLAW_TEST_POSTGRES_DSN``)."""

import hashlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import botocore.endpoint
import pytest

from agent_deletion_fixtures import deletion_scenario
from app.db.connection import DbConnection, Row
from app.db.errors import DbError
from app.services import workspace_collaboration
from app.services.storage_runtime import quota_ledger
from app.services.storage_runtime.base import CopyRequest, StorageVersion
from app.services.storage_runtime.quota_errors import (
    ManagedKeyError,
    StorageDeleteIncompleteError,
    StorageFileTooLargeError,
    StorageKeyPendingError,
    StorageQuotaExceededError,
)
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Reservation, reserve_write
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from im_token_cache_fakes import captured_app_log
from managed_storage_fixtures import StorageWorld, quota_world
from personal_tick_fixtures import queries, record_statements
from s3_wire_server import Throttle

__all__ = ["deletion_scenario", "quota_world"]

LIMIT, CEILING = 1000, 400


async def seed_tree(world: StorageWorld, agent: UUID, count: int, size: int = 10, folder: str = "tree") -> None:
    """Objects and their ledger rows as earlier facade writes would have left them."""
    for index in range(count):
        world.s3.state.objects[f"{agent}/{folder}/{index:05d}"] = b"x" * size
    await world.scenario.db.execute(
        "INSERT INTO agent_storage_objects (agent_id, object_key, committed_bytes) "
        "SELECT %(a)s, %(folder)s || '/' || lpad(g::text, 5, '0'), %(size)s FROM generate_series(0, %(last)s) g",
        {"a": agent, "folder": folder, "size": size, "last": count - 1},
    )
    await world.scenario.db.execute(
        "INSERT INTO agent_storage_usage (agent_id, charged_bytes) VALUES (%(a)s, %(total)s) "
        "ON CONFLICT (agent_id) DO UPDATE SET charged_bytes = agent_storage_usage.charged_bytes + %(total)s",
        {"a": agent, "total": count * size},
    )


async def test_deleting_a_tree_larger_than_one_listing_page_removes_and_refunds_every_object(
    quota_world: StorageWorld,
):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 2300)
    await seed_tree(world, agent, 3, folder="tree-sibling")
    world.s3.state.objects[f"{agent}/tree/untracked"] = b"u" * 7
    await world.backend.delete_tree(f"{agent}/tree")
    assert [key for key in world.s3.state.objects if key.startswith(f"{agent}/tree/")] == []
    assert sum(key.startswith(f"{agent}/tree-sibling/") for key in world.s3.state.objects) == 3
    assert await world.usage(agent) == 30
    assert world.s3.state.count("LIST") == 3


async def test_a_throttled_managed_tree_listing_retries_without_repeating_the_delete(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 1)
    prefix = f"{agent}/tree"
    delays: list[float] = []
    monkeypatch.setattr(botocore.endpoint, "time", SimpleNamespace(sleep=delays.append))
    world.s3.state.throttles[("LIST", f"{prefix}/")] = Throttle(remaining=2)

    await world.backend.delete_tree(prefix)

    assert world.s3.state.count("LIST", f"{prefix}/") == 3
    assert world.s3.state.count("MULTIDELETE", f"{prefix}/") == 1
    assert len(delays) == 2
    assert world.s3.state.objects == {}
    assert await world.usage(agent) == 0


async def test_objects_the_provider_refuses_to_delete_stay_charged_and_the_call_reports_them(
    quota_world: StorageWorld,
):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 5)
    refused = {f"{agent}/tree/00001", f"{agent}/tree/00003"}
    world.s3.state.refused_deletes |= refused
    with pytest.raises(StorageDeleteIncompleteError) as raised:
        await world.backend.delete_tree(f"{agent}/tree")
    assert raised.value.limits["remaining_objects"] == 2
    assert set(world.s3.state.objects) == refused
    assert await world.usage(agent) == 20
    rows = await world.scenario.rows("SELECT object_key, operation_id FROM agent_storage_objects ORDER BY object_key")
    assert [(row["object_key"], row["operation_id"]) for row in rows] == [("tree/00001", None), ("tree/00003", None)]


async def test_an_ambiguous_batch_delete_keeps_every_charge_and_blocks_reuse(quota_world: StorageWorld):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 4)
    world.s3.state.multi_delete_status = 500
    with pytest.raises(StorageKeyPendingError) as raised:
        await world.backend.delete_tree(f"{agent}/tree")
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "storage_accounting_pending"
    assert (await world.usage(agent), len(world.s3.state.objects)) == (40, 4)
    world.s3.state.multi_delete_status = 200
    with pytest.raises(StorageDeleteIncompleteError):
        await world.backend.delete_tree(f"{agent}/tree")
    assert (await world.usage(agent), len(world.s3.state.objects)) == (40, 4)


async def test_a_tree_delete_leaves_objects_held_by_an_unresolved_write_charged(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 3)
    held = await reserve_write(ManagedKey(agent, "tree/00001"), 300, "0" * 32)
    assert isinstance(held, Reservation)
    with pytest.raises(StorageDeleteIncompleteError):
        await world.backend.delete_tree(f"{agent}/tree")
    assert set(world.s3.state.objects) == {f"{agent}/tree/00001"}
    assert await world.usage(agent) == 300


async def test_tree_deletion_honors_a_configured_bucket_prefix(quota_world: StorageWorld):
    world = quota_world
    prefixed = ManagedS3StorageBackend(
        bucket="bucket",
        prefix="env/prod",
        endpoint_url=world.s3.endpoint,
        access_key_id="key",
        secret_access_key="secret",
    )
    agent = await world.agent()
    for name in ("dir/a", "dir/b", "keep"):
        await prefixed.write_bytes(f"{agent}/{name}", b"x" * 100)
    await prefixed.delete_tree(f"{agent}/dir")
    assert set(world.s3.state.objects) == {f"env/prod/{agent}/keep"}
    assert await world.usage(agent) == 100


async def test_whole_prefix_deletion_cannot_bypass_agent_accounting(quota_world: StorageWorld):
    with pytest.raises(ManagedKeyError):
        await quota_world.backend.delete_tree("")


@pytest.mark.parametrize("snapshot", [False, True])
async def test_promotion_of_a_legacy_file_is_charged_like_any_managed_write(
    quota_world: StorageWorld, tmp_path: Path, snapshot: bool
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    legacy = tmp_path / str(agent) / "workspace" / "uploads"
    legacy.mkdir(parents=True)
    _ = (legacy / "old.txt").write_bytes(b"o" * 300)
    storage = world.fallback(str(tmp_path))
    key = world.key(agent, "workspace/uploads/old.txt")
    data = (await storage.read_snapshot_bounded(key, 400)).data if snapshot else await storage.read_bytes(key)
    assert data == b"o" * 300
    assert (await world.usage(agent), world.stored(world.key(agent, "workspace/uploads/old.txt"))) == (300, b"o" * 300)


@pytest.mark.parametrize(
    ("size", "refusal"), [(CEILING + 1, StorageFileTooLargeError), (CEILING, StorageQuotaExceededError)]
)
@pytest.mark.parametrize("snapshot", [False, True])
async def test_a_promotion_that_does_not_fit_is_refused_without_a_provider_write(
    quota_world: StorageWorld, tmp_path: Path, size: int, refusal: type[Exception], snapshot: bool
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    for name in ("a", "b"):
        await world.backend.write_bytes(world.key(agent, name), b"x" * 400)
    await world.backend.write_bytes(world.key(agent, "c"), b"x" * 150)
    legacy = tmp_path / str(agent) / "workspace"
    legacy.mkdir(parents=True)
    _ = (legacy / "old.bin").write_bytes(b"o" * size)
    key = world.key(agent, "workspace/old.bin")
    storage = world.fallback(str(tmp_path))
    operation = storage.read_snapshot_bounded(key, 1000) if snapshot else storage.read_bytes(key)
    with pytest.raises(refusal):
        await operation
    assert world.s3.state.count("PUT", key) == 0


async def test_a_tree_delete_reports_a_pending_key_not_yet_visible_in_s3(quota_world: StorageWorld):
    world = quota_world
    agent = await world.agent()
    claim = await reserve_write(ManagedKey(agent, "tree/inflight"), 300, "0" * 32)
    assert isinstance(claim, Reservation)
    with pytest.raises(StorageDeleteIncompleteError):
        await world.backend.delete_tree(f"{agent}/tree")
    assert await world.usage(agent) == 300


async def listed(world: StorageWorld, agent: UUID, folder: str = "tree") -> list[StorageVersion]:
    """The versions a flat listing reports, as a folder delete or move takes them: no HEAD per file."""
    return [entry.version() async for entry in world.backend.list_files_flat(f"{agent}/{folder}")]


def count_ledger_transactions(world: StorageWorld) -> list[int]:
    count = [0]
    real = quota_ledger.durable_transaction

    @asynccontextmanager
    async def counted() -> AsyncGenerator[DbConnection]:
        count[0] += 1
        async with real() as db:
            yield db

    world.monkeypatch.setattr(quota_ledger, "durable_transaction", counted)
    return count


async def test_a_batch_delete_uses_two_ledger_transactions_per_thousand_files_and_spares_an_edited_one(
    quota_world: StorageWorld,
):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 2300)
    versions = await listed(world, agent)
    world.s3.state.objects[f"{agent}/tree/00007"] = b"edited after the listing"
    transactions = count_ledger_transactions(world)

    results = await world.backend.delete_batch_if_match(versions)

    assert transactions == [6]
    assert sum(result.ok for result in results.values()) == 2299
    edited = results[f"{agent}/tree/00007"]
    assert (edited.ok, edited.conflict, edited.current_version is not None and edited.current_version.exists) == (
        False,
        True,
        True,
    )
    assert set(world.s3.state.objects) == {f"{agent}/tree/00007"}
    assert world.s3.state.count("HEAD") == 0
    assert await world.usage(agent) == 10
    rows = await world.scenario.rows("SELECT object_key, operation_id FROM agent_storage_objects")
    assert [(row["object_key"], row["operation_id"]) for row in rows] == [("tree/00007", None)]


async def test_a_batch_delete_skips_a_key_held_by_an_unresolved_write(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 3)
    versions = await listed(world, agent)
    held = await reserve_write(ManagedKey(agent, "tree/00001"), 300, "0" * 32)
    assert isinstance(held, Reservation)

    results = await world.backend.delete_batch_if_match(versions)

    assert {key.removeprefix(f"{agent}/tree/"): result.ok for key, result in results.items()} == {
        "00000": True,
        "00001": False,
        "00002": True,
    }
    assert set(world.s3.state.objects) == {f"{agent}/tree/00001"}
    assert await world.usage(agent) == 300


async def test_an_unanswered_batch_delete_keeps_every_charge_and_blocks_the_keys(quota_world: StorageWorld):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 3)
    versions = await listed(world, agent)
    world.s3.state.multi_delete_status = 500

    with pytest.raises(StorageKeyPendingError):
        _ = await world.backend.delete_batch_if_match(versions)

    assert (await world.usage(agent), len(world.s3.state.objects)) == (30, 3)


async def test_a_batch_copy_charges_every_destination_in_one_reservation_and_copies_server_side(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 5)
    versions = await listed(world, agent)
    world.s3.state.objects[f"{agent}/tree/00002"] = b"edited after the listing"
    transactions = count_ledger_transactions(world)

    results = await world.backend.copy_batch_if_match(
        [CopyRequest(version, version.key.replace("/tree/", "/moved/")) for version in versions]
    )

    assert transactions == [2]
    assert {key.removeprefix(f"{agent}/tree/"): result.ok for key, result in results.items()} == {
        "00000": True,
        "00001": True,
        "00002": False,
        "00003": True,
        "00004": True,
    }
    assert sorted(key.removeprefix(f"{agent}/moved/") for key in world.s3.state.objects if "/moved/" in key) == [
        "00000",
        "00001",
        "00003",
        "00004",
    ]
    assert (world.s3.state.count("GET"), world.s3.state.count("COPY")) == (0, 5)
    assert await world.usage(agent) == 90
    rows = await world.scenario.rows("SELECT operation_id FROM agent_storage_objects WHERE operation_id IS NOT NULL")
    assert rows == []


async def test_a_batch_copy_that_does_not_fit_is_refused_before_any_provider_call(quota_world: StorageWorld):
    world = quota_world
    world.scale(70, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 5)
    versions = await listed(world, agent)

    with pytest.raises(StorageQuotaExceededError):
        _ = await world.backend.copy_batch_if_match(
            [CopyRequest(version, version.key.replace("/tree/", "/moved/")) for version in versions]
        )

    assert (world.s3.state.count("COPY"), await world.usage(agent)) == (0, 50)


async def test_a_batch_copy_with_destination_versions_refuses_only_the_files_whose_destination_changed(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 4)
    for index in (2, 3):
        await world.backend.write_bytes(f"{agent}/moved/{index:05d}", b"old")
    requests = [
        CopyRequest(version, destination, await world.backend.get_version(destination))
        for version in await listed(world, agent)
        for destination in [version.key.replace("/tree/", "/moved/")]
    ]
    await world.backend.write_bytes(f"{agent}/moved/00001", b"theirs")
    await world.backend.write_bytes(f"{agent}/moved/00003", b"edited")
    transactions = count_ledger_transactions(world)

    results = await world.backend.copy_batch_if_match(requests)

    assert transactions == [2]
    assert {
        key.removeprefix(f"{agent}/tree/"): (result.ok, result.destination_conflict) for key, result in results.items()
    } == {
        "00000": (True, False),
        "00001": (False, True),
        "00002": (True, False),
        "00003": (False, True),
    }
    moved = {
        key.removeprefix(f"{agent}/moved/"): data for key, data in world.s3.state.objects.items() if "/moved/" in key
    }
    assert moved == {"00000": b"x" * 10, "00001": b"theirs", "00002": b"x" * 10, "00003": b"edited"}
    assert world.s3.state.count("COPY") == 4
    assert await world.usage(agent) == 40 + 10 + 6 + 10 + 6


async def test_a_folder_move_still_copies_server_side_and_leaves_a_revision_per_file(quota_world: StorageWorld):
    world = quota_world
    world.scale(LIMIT, CEILING)
    agent = await world.agent()
    await seed_tree(world, agent, 3, folder="workspace/tree")

    result = await world.move(agent, "workspace/tree", "workspace/moved")

    assert (result.ok, result.path) == (True, "workspace/moved")
    assert sorted(key.removeprefix(f"{agent}/") for key in world.s3.state.objects) == [
        f"workspace/moved/{index:05d}" for index in range(3)
    ]
    assert (world.s3.state.count("COPY"), await world.usage(agent)) == (3, 30)
    assert await world.revisions(agent) == sorted(
        [(f"workspace/tree/{index:05d}", "move_source") for index in range(3)]
        + [(f"workspace/moved/{index:05d}", "move_destination") for index in range(3)]
    )
    assert world.invalidated == [("workspace/tree", "workspace/moved")]


REVISION_INSERT = "INSERT INTO workspace_file_revisions"
# In workspace/tree this name makes a path of 500 characters (one more in bytes), and one of 501 in workspace/moved.
LONG_NAME = "é" + "n" * 484


async def history(world: StorageWorld, agent: UUID) -> dict[str, Row]:
    """The agent's stored revisions by id."""
    rows = await world.scenario.rows("SELECT * FROM workspace_file_revisions WHERE agent_id = %(a)s", {"a": agent})
    return {str(row["id"]): row for row in rows}


async def test_a_folder_move_and_a_folder_delete_each_write_their_history_in_one_insert(quota_world: StorageWorld):
    world = quota_world
    agent, member = await world.agent(), world.scenario["owner"].id
    await seed_tree(world, agent, 3, folder="workspace/tree")
    await seed_tree(world, agent, 3, folder="workspace/old")
    statements = record_statements(world.monkeypatch)

    moved = await workspace_collaboration.move_workspace_path(
        agent_id=agent,
        source_path="workspace/tree",
        destination_path="workspace/moved",
        actor_type="user",
        actor_id=member,
        session_id="session-move",
        enforce_human_lock=False,
    )
    inserts = [len(queries(statements, REVISION_INSERT))]
    deleted = await workspace_collaboration.delete_workspace_file(
        agent_id=agent,
        path="workspace/old",
        actor_type="agent",
        actor_id=agent,
        session_id="session-delete",
        enforce_human_lock=False,
    )
    inserts.append(len(queries(statements, REVISION_INSERT)))

    assert (moved.ok, deleted.ok, inserts) == (True, True, [1, 2])
    rows = await history(world, agent)
    by_move = {"actor_type": "user", "actor_id": member, "session_id": "session-move"}
    by_delete = {"actor_type": "agent", "actor_id": agent, "session_id": "session-delete"}
    written = [
        (f"workspace/{folder}/{index:05d}", operation, by)
        for folder, operation, by in (
            ("moved", "move_destination", by_move),
            ("old", "delete", by_delete),
            ("tree", "move_source", by_move),
        )
        for index in range(3)
    ]
    stored = [
        {column: value for column, value in row.items() if column not in {"id", "created_at", "updated_at"}}
        for row in sorted(rows.values(), key=lambda row: str(row["path"]))
    ]
    assert stored == [
        {
            "agent_id": agent,
            "path": path,
            "operation": operation,
            **by,
            "before_content": None,
            "after_content": None,
            "content_hash": hashlib.sha256(b"").hexdigest(),
            "group_key": None,
            "content_omitted": True,
        }
        for path, operation, by in written
    ]
    assert [
        (rows[str(result.revision_id)]["path"], rows[str(result.revision_id)]["operation"])
        for result in (moved, deleted)
    ] == [
        ("workspace/moved/00002", "move_destination"),
        ("workspace/old/00002", "delete"),
    ]


async def test_a_file_moved_over_a_replaced_one_is_the_newest_entry_of_its_path(quota_world: StorageWorld):
    # The rows of one insert share their time, so the replaced files have theirs in an insert before it.
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 2, folder="workspace/tree")
    await seed_tree(world, agent, 2, folder="workspace/moved/tree")
    statements = record_statements(world.monkeypatch)

    result = await world.move(agent, "workspace/tree", "workspace/moved", overwrite=True)

    assert (result.ok, len(queries(statements, REVISION_INSERT))) == (True, 2)
    for index in range(2):
        entries = await workspace_collaboration.list_revisions(agent_id=agent, path=f"workspace/moved/tree/{index:05d}")
        assert [entry.operation for entry in entries] == ["move_destination", "delete"]


async def test_a_path_too_long_for_the_history_leaves_out_its_own_row_only(quota_world: StorageWorld):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 2, folder="workspace/tree")
    await world.backend.write_bytes(world.key(agent, f"workspace/tree/{LONG_NAME}"), b"x")

    with captured_app_log() as lines:
        result = await world.move(agent, "workspace/tree", "workspace/moved")

    assert (result.ok, world.stored(world.key(agent, f"workspace/moved/{LONG_NAME}"))) == (True, b"x")
    last = (f"workspace/tree/{LONG_NAME}", "move_source")
    assert await world.revisions(agent) == sorted(
        [
            *((f"workspace/tree/{index:05d}", "move_source") for index in range(2)),
            *((f"workspace/moved/{index:05d}", "move_destination") for index in range(2)),
            last,
        ]
    )
    named = (await history(world, agent))[str(result.revision_id)]
    assert (named["path"], named["operation"]) == last
    [warning] = [line for line in lines if "WARNING" in line]
    assert f"1 revision(s) of agent {agent} were left out" in warning
    assert LONG_NAME not in warning


async def test_a_path_that_is_no_text_leaves_out_its_own_row_only(quota_world: StorageWorld):
    # A guest can give a file any bytes as its name. Local storage lists such a file, and its history cannot be stored.
    world = quota_world
    agent = await world.agent()
    paths = ["workspace/tree/a", "workspace/tree/\udcff", "workspace/tree/é"]

    with captured_app_log() as lines:
        last = await workspace_collaboration._record_each_file(
            agent, [(path, "delete") for path in paths], actor_type="user", actor_id=agent, session_id=None
        )

    assert await world.revisions(agent) == [("workspace/tree/a", "delete"), ("workspace/tree/é", "delete")]
    assert last is not None
    assert last.path == "workspace/tree/é"
    [warning] = [line for line in lines if "WARNING" in line]
    assert f"1 revision(s) of agent {agent} were left out" in warning
    assert "workspace/tree" not in warning


async def test_a_folder_delete_without_a_path_that_fits_sends_no_insert(quota_world: StorageWorld):
    world = quota_world
    agent = await world.agent()
    await world.backend.write_bytes(world.key(agent, f"workspace/moved/{LONG_NAME}"), b"x")
    statements = record_statements(world.monkeypatch)

    result = await workspace_collaboration.delete_workspace_file(
        agent_id=agent, path="workspace/moved", actor_type="user", actor_id=agent, enforce_human_lock=False
    )

    assert (result.ok, result.revision_id, world.s3.state.objects) == (True, None, {})
    assert queries(statements, REVISION_INSERT) == []


async def test_a_refused_history_insert_reaches_the_caller_and_leaves_no_row_and_the_files_moved(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
):
    world = quota_world
    agent = await world.agent()
    await seed_tree(world, agent, 2, folder="workspace/tree")
    await world.backend.write_bytes(world.key(agent, f"workspace/tree/{LONG_NAME}"), b"x")
    monkeypatch.setattr(workspace_collaboration, "MAX_REVISION_PATH_CHARS", 1000)

    with pytest.raises(DbError):
        _ = await world.move(agent, "workspace/tree", "workspace/moved")

    assert await world.revisions(agent) == []
    assert sorted(world.s3.state.objects) == [
        world.key(agent, f"workspace/moved/{name}") for name in ("00000", "00001", LONG_NAME)
    ]
