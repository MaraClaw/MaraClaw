"""The history frozen in the deletion transaction: exact text, order, bounds, ownership and atomicity."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from psycopg import errors

from app.api import agents as agents_api
from app.core.domain.users import UserRole
from app.dao.agent_deletion_cleanup_dao import PIECE_BYTES, agent_deletion_cleanup_dao as cleanup_dao
from app.db.session import connection_ctx
from deletion_content_pg import seed_deletion_content
from deletion_history_pg import add_agent, frozen_bytes, reference_export, seed_history

if TYPE_CHECKING:
    from uuid import UUID

    from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord
    from tenant_deletion_pg_fixtures import DeletionPostgres

pytest_plugins = ("tenant_deletion_pg_fixtures",)


async def freeze(fixture: DeletionPostgres, agent_id: UUID | None = None) -> AgentDeletionCleanupRecord:
    owner = agent_id or fixture.agent_id
    async with connection_ctx():
        return await cleanup_dao.enqueue(
            owner, fixture.runtime_root / str(owner), fixture.runtime_root / "archive" / str(owner)
        )


async def piece_sizes(fixture: DeletionPostgres) -> list[int]:
    rows = await fixture.rows("SELECT octet_length(body) AS size FROM agent_deletion_history ORDER BY seq")
    sizes: list[int] = []
    for row in rows:
        size = row["size"]
        assert isinstance(size, int)
        sizes.append(size)
    return sizes


async def can_share_lock(fixture: DeletionPostgres, task_id: UUID) -> bool:
    """Whether another session gets, without waiting, the share lock a new log row takes on its task."""
    try:
        async with fixture.pool.connection() as other:
            _ = await other.execute("SELECT id FROM tasks WHERE id = %(id)s FOR KEY SHARE NOWAIT", {"id": task_id})
    except errors.LockNotAvailable:
        return False
    return True


@pytest.mark.parametrize(
    ("tasks", "logs", "tied"),
    [
        pytest.param(3, 4, True, id="tied timestamps"),
        pytest.param(3, 4, False, id="distinct task timestamps"),
        pytest.param(0, 0, True, id="empty history"),
        pytest.param(2, 0, True, id="tasks without logs"),
        pytest.param(1, 40, True, id="one task with many logs"),
    ],
)
async def test_the_frozen_history_is_the_former_exporters_text_byte_for_byte(
    deletion_pg: DeletionPostgres, tasks: int, logs: int, tied: bool
) -> None:
    # Given an agent's tasks and logs whose timestamps tie, or whose tasks are apart, with awkward text in every field.
    ids = await seed_history(deletion_pg, tasks=tasks, logs=logs, tied=tied)
    # When the deletion transaction freezes them.
    job = await freeze(deletion_pg)
    # Then the pieces join to the text the former single-aggregate exporter wrote, ties broken by id.
    frozen = await frozen_bytes(deletion_pg)
    assert frozen == await reference_export(deletion_pg, frozen)
    document = json.loads(frozen)
    expected = sorted(str(task_id) for task_id in ids) if tied else [str(task_id) for task_id in ids]
    assert [task["id"] for task in document["tasks"]] == expected
    for task in document["tasks"]:
        log_ids = [log["id"] for log in task["logs"]]
        assert log_ids == sorted(log_ids)
        assert len(log_ids) == logs
    # And the job describes it in two numbers, each piece within its bound.
    sizes = await piece_sizes(deletion_pg)
    assert (job.history_pieces, job.history_bytes) == (len(sizes), len(frozen))
    assert max(sizes) <= PIECE_BYTES


async def test_an_oversized_log_is_cut_into_bounded_pieces_that_still_join_exactly(
    deletion_pg: DeletionPostgres,
) -> None:
    # Given one log far larger than a piece, in a letter that three bytes long, so a cut can land inside one.
    _ = await seed_history(deletion_pg, tasks=1, logs=1, content="日" * 100_000)
    # When it is frozen.
    _ = await freeze(deletion_pg)
    # Then no piece exceeds the bound and the whole is the exporter's text, valid UTF-8 even though a piece may not be.
    sizes = await piece_sizes(deletion_pg)
    assert max(sizes) <= PIECE_BYTES
    assert len(sizes) >= 8
    frozen = await frozen_bytes(deletion_pg)
    assert frozen == await reference_export(deletion_pg, frozen)
    assert "日" * 100_000 in frozen.decode()


async def test_the_history_is_read_in_bounded_keyset_pages(deletion_pg: DeletionPostgres) -> None:
    # Given one task with many logs, frozen.
    _ = await seed_history(deletion_pg, tasks=1, logs=300)
    _ = await freeze(deletion_pg)
    whole = await frozen_bytes(deletion_pg)
    # When it is read 25 pieces at a time, each page after the last seq of the one before.
    after, sizes, joined = 0, [], b""
    while page := await cleanup_dao.history_page(deletion_pg.agent_id, after, 25):
        assert [piece.seq for piece in page] == list(range(after + 1, after + 1 + len(page)))
        after = page[-1].seq
        sizes.append(len(page))
        joined += b"".join(piece.body for piece in page)
    # Then no page exceeds its limit, only the last is short, and the pages join to the whole.
    assert all(size == 25 for size in sizes[:-1])
    assert 0 < sizes[-1] <= 25
    assert len(sizes) >= 12
    assert joined == whole


async def test_a_second_freeze_of_the_agent_adds_nothing_and_keeps_the_first_text(
    deletion_pg: DeletionPostgres,
) -> None:
    # Given a history frozen, then changed, in one transaction that freezes the agent again.
    _ = await seed_history(deletion_pg, tasks=2, logs=2)
    workspace, archive = deletion_pg.runtime_root / "w", deletion_pg.runtime_root / "a"
    async with connection_ctx() as db:
        first = await cleanup_dao.enqueue(deletion_pg.agent_id, workspace, archive)
        await db.execute("UPDATE task_logs SET content = 'later'")
        second = await cleanup_dao.enqueue(deletion_pg.agent_id, workspace, archive)
    # Then the second freeze is the first job, with no piece added and nothing of the change.
    assert second == first
    assert await piece_sizes(deletion_pg) != []
    assert len(await piece_sizes(deletion_pg)) == first.history_pieces
    assert b"later" not in await frozen_bytes(deletion_pg)


async def test_an_aborted_deletion_leaves_neither_a_job_nor_orphan_history(
    deletion_pg: DeletionPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a deletion whose cascade fails after the history was frozen.
    _ = await seed_deletion_content(deletion_pg)
    cascade = AsyncMock(side_effect=RuntimeError("cascade aborted"))
    monkeypatch.setattr(agents_api.agent_dao, "delete_with_related", cascade)
    # When the deletion transaction rolls back.
    with pytest.raises(RuntimeError, match="cascade aborted"):
        await agents_api.delete_agent(deletion_pg.agent_id, replace(deletion_pg.actor, role=UserRole.PLATFORM_ADMIN))
    # Then no job or piece remains, and the agent keeps its tasks.
    cascade.assert_awaited_once()
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_cleanup") == []
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_history") == []
    assert (
        len(await deletion_pg.rows("SELECT id FROM tasks WHERE agent_id = %(id)s", {"id": deletion_pg.agent_id})) == 1
    )


async def test_each_job_reads_only_its_own_agents_history(deletion_pg: DeletionPostgres) -> None:
    # Given two agents of one company, each with its own tasks, frozen together as a company deletion does.
    other_id = await add_agent(deletion_pg)
    mine = await seed_history(deletion_pg, tasks=2, logs=1)
    theirs = await seed_history(deletion_pg, tasks=3, logs=1, agent_id=other_id)
    _ = await freeze(deletion_pg)
    _ = await freeze(deletion_pg, other_id)
    # Then each job's pages hold exactly that agent's tasks and no other's.
    for agent_id, ids in ((deletion_pg.agent_id, mine), (other_id, theirs)):
        document = json.loads(await frozen_bytes(deletion_pg, agent_id))
        assert document["agent_id"] == str(agent_id)
        assert sorted(task["id"] for task in document["tasks"]) == sorted(str(task_id) for task_id in ids)


async def test_the_freeze_locks_the_agent_row_so_no_task_can_slip_in(deletion_pg: DeletionPostgres) -> None:
    # Given a freeze inside a still open deletion transaction.
    _ = await seed_history(deletion_pg, tasks=1)
    async with connection_ctx():
        _ = await cleanup_dao.enqueue(
            deletion_pg.agent_id, deletion_pg.runtime_root / "w", deletion_pg.runtime_root / "a"
        )
        # When another session tries to take the share lock a new task row needs on its agent.
        # Then it is refused at once, so the frozen history cannot miss a task the cascade is about to delete.
        with pytest.raises(errors.LockNotAvailable):
            async with deletion_pg.pool.connection() as other:
                _ = await other.execute(
                    "SELECT id FROM agents WHERE id = %(id)s FOR KEY SHARE NOWAIT", {"id": deletion_pg.agent_id}
                )


async def test_the_freeze_locks_every_task_of_the_agent_and_no_other_so_no_log_can_slip_in(
    deletion_pg: DeletionPostgres,
) -> None:
    # Given an agent whose tasks carry logs, and another agent's tasks in the same company.
    other_id = await add_agent(deletion_pg)
    mine = await seed_history(deletion_pg, tasks=3, logs=2)
    theirs = await seed_history(deletion_pg, tasks=2, logs=1, agent_id=other_id)
    async with connection_ctx():
        _ = await cleanup_dao.enqueue(
            deletion_pg.agent_id, deletion_pg.runtime_root / "w", deletion_pg.runtime_root / "a"
        )
        # When another session tries to take the share lock a new log row needs on each task.
        held = [await can_share_lock(deletion_pg, task_id) for task_id in mine]
        free = [await can_share_lock(deletion_pg, task_id) for task_id in theirs]
    # Then every task of the deleted agent refuses it, so no log joins a task after its history was frozen, and no
    # task of another agent is held.
    assert held == [False] * len(mine)
    assert free == [True] * len(theirs)


async def test_completing_a_job_discards_its_pieces_and_keeps_the_job(deletion_pg: DeletionPostgres) -> None:
    # Given a frozen history and an archive that has been published.
    _ = await seed_history(deletion_pg, tasks=2, logs=2)
    job = await freeze(deletion_pg)
    assert job.history_pieces > 0
    # When the job completes.
    await cleanup_dao.progress(job.agent_id, completed=True)
    # Then the pieces are gone in the same step, and the job remembers how big its history was.
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_history") == []
    assert await deletion_pg.rows("SELECT phase, history_pieces, history_bytes FROM agent_deletion_cleanup") == [
        {"phase": "completed", "history_pieces": job.history_pieces, "history_bytes": job.history_bytes}
    ]
