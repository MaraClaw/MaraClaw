"""The history tables on a fresh schema, after a baseline rerun and upgraded from the shape that held the text inline."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from psycopg import errors, sql

from app.dao.agent_deletion_cleanup_dao import PIECE_BYTES, agent_deletion_cleanup_dao as cleanup_dao
from app.db.session import connection_ctx
from deletion_history_pg import frozen_bytes, seed_history
from tenant_deletion_pg_fixtures import BASELINE_SQL

if TYPE_CHECKING:
    from tenant_deletion_pg_fixtures import DeletionPostgres

pytest_plugins = ("tenant_deletion_pg_fixtures",)

# A schema from before the history was kept as pieces: the whole text sat in a column of the job row.
LEGACY_SHAPE = (
    "DROP TABLE agent_deletion_history",
    (
        "ALTER TABLE agent_deletion_cleanup DROP COLUMN history_pieces, DROP COLUMN history_bytes, "
        "ADD COLUMN task_history TEXT NOT NULL DEFAULT ''"
    ),
    "ALTER TABLE agent_deletion_cleanup ALTER COLUMN task_history DROP DEFAULT",
)
LEGACY_JOB = (
    "INSERT INTO agent_deletion_cleanup (agent_id, name, creator_id, workspace_path, archive_path, task_history, phase, "
    "attempts, last_error, completed_at) VALUES (%(id)s, 'Agent', %(creator)s, %(workspace)s, %(archive)s, %(text)s, "
    "%(phase)s, 2, %(error)s, CASE WHEN %(phase)s::text = 'completed' THEN now() END)"
)


def piece_of(size: int) -> sql.Composed:
    """The statement adding a piece of `size` bytes to every job's history."""
    return sql.SQL(
        "INSERT INTO agent_deletion_history (agent_id, seq, body) "
        "SELECT agent_id, 999, decode(repeat('78', {}), 'hex') FROM agent_deletion_cleanup"
    ).format(sql.Literal(size))


async def rerun_baseline(fixture: DeletionPostgres) -> None:
    async with fixture.pool.connection() as raw:
        _ = await raw.execute(BASELINE_SQL, prepare=False)


async def freeze(fixture: DeletionPostgres) -> None:
    async with connection_ctx():
        _ = await cleanup_dao.enqueue(fixture.agent_id, fixture.runtime_root / "w", fixture.runtime_root / "a")


@pytest.mark.parametrize(
    ("statement", "error"),
    [
        pytest.param(
            sql.SQL(
                "INSERT INTO agent_deletion_history (agent_id, seq, body) SELECT agent_id, 1, 'x'::bytea FROM agent_deletion_cleanup"
            ),
            errors.UniqueViolation,
            id="a piece number cannot repeat",
        ),
        pytest.param(
            sql.SQL(
                "INSERT INTO agent_deletion_history (agent_id, seq, body) VALUES (gen_random_uuid(), 1, 'x'::bytea)"
            ),
            errors.ForeignKeyViolation,
            id="a piece needs its job",
        ),
        pytest.param(
            sql.SQL(
                "INSERT INTO agent_deletion_history (agent_id, seq, body) SELECT agent_id, 0, 'x'::bytea FROM agent_deletion_cleanup"
            ),
            errors.CheckViolation,
            id="numbering starts at one",
        ),
        pytest.param(
            sql.SQL(
                "INSERT INTO agent_deletion_history (agent_id, seq, body) SELECT agent_id, 999, ''::bytea FROM agent_deletion_cleanup"
            ),
            errors.CheckViolation,
            id="a piece is never empty",
        ),
        pytest.param(
            piece_of(PIECE_BYTES + 1),
            errors.CheckViolation,
            id="a piece never holds more than a page can bound",
        ),
        pytest.param(
            sql.SQL("UPDATE agent_deletion_cleanup SET history_pieces = 0"),
            errors.CheckViolation,
            id="pieces and bytes are both zero or neither",
        ),
    ],
)
async def test_the_fresh_schema_refuses_a_piece_or_total_that_breaks_ownership(
    deletion_pg: DeletionPostgres, statement: sql.SQL | sql.Composed, error: type[Exception]
) -> None:
    # Given a frozen history on a freshly built schema.
    _ = await seed_history(deletion_pg, tasks=1, logs=1)
    await freeze(deletion_pg)
    # When a statement breaks the rules that tie pieces to their job, then the database refuses it.
    with pytest.raises(error):
        async with deletion_pg.pool.connection() as raw:
            _ = await raw.execute(statement)


async def test_a_piece_of_exactly_the_page_bound_is_accepted(deletion_pg: DeletionPostgres) -> None:
    # Given a frozen history on a freshly built schema.
    _ = await seed_history(deletion_pg, tasks=1, logs=1)
    await freeze(deletion_pg)
    # When a piece of the most bytes the DAO ever cuts is stored.
    async with deletion_pg.pool.connection() as raw:
        _ = await raw.execute(piece_of(PIECE_BYTES))
    # Then the database keeps it whole.
    rows = await deletion_pg.rows("SELECT octet_length(body) AS size FROM agent_deletion_history WHERE seq = 999")
    assert rows == [{"size": PIECE_BYTES}]


async def test_deleting_a_job_takes_its_pieces_with_it(deletion_pg: DeletionPostgres) -> None:
    _ = await seed_history(deletion_pg, tasks=1, logs=1)
    await freeze(deletion_pg)
    async with deletion_pg.pool.connection() as raw:
        _ = await raw.execute("DELETE FROM agent_deletion_cleanup")
    assert await deletion_pg.rows("SELECT agent_id FROM agent_deletion_history") == []


async def test_a_baseline_rerun_keeps_outstanding_jobs_and_their_history(deletion_pg: DeletionPostgres) -> None:
    # Given a job whose cleanup failed once, holding its frozen history.
    _ = await seed_history(deletion_pg, tasks=2, logs=3)
    await freeze(deletion_pg)
    await cleanup_dao.begin_attempt(deletion_pg.agent_id)
    await cleanup_dao.progress(deletion_pg.agent_id, error="OSError: disk")
    job, history = await deletion_pg.rows("SELECT * FROM agent_deletion_cleanup"), await frozen_bytes(deletion_pg)
    # When the baseline runs again, twice.
    await rerun_baseline(deletion_pg)
    await rerun_baseline(deletion_pg)
    # Then the job and every piece are as they were.
    assert await deletion_pg.rows("SELECT * FROM agent_deletion_cleanup") == job
    assert await frozen_bytes(deletion_pg) == history


async def test_a_job_that_kept_its_history_inline_is_upgraded_in_place(deletion_pg: DeletionPostgres) -> None:
    # Given jobs from the older shape: two outstanding ones (one with a text larger than a piece) and a completed one.
    for statement in LEGACY_SHAPE:
        async with deletion_pg.pool.connection() as raw:
            _ = await raw.execute(statement)
    texts = {
        "archiving": '{"tasks": [], "pad": "' + "x" * (PIECE_BYTES * 2) + '"}',
        "pending": '{"tasks": []}',
        "completed": "{}",
    }
    ids = {phase: uuid4() for phase in texts}
    async with deletion_pg.pool.connection() as raw:
        for phase, text in texts.items():
            _ = await raw.execute(
                LEGACY_JOB,
                {
                    "id": ids[phase],
                    "creator": uuid4(),
                    "workspace": f"/w/{phase}",
                    "archive": f"/a/{phase}",
                    "text": text,
                    "phase": phase,
                    "error": "OSError: disk" if phase == "archiving" else None,
                },
            )
    # When the baseline runs, and again.
    await rerun_baseline(deletion_pg)
    await rerun_baseline(deletion_pg)
    # Then the text moved into pieces, the job rows kept their state and the inline column is gone.
    columns = await deletion_pg.rows(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'agent_deletion_cleanup' AND column_name = 'task_history'"
    )
    assert columns == []
    jobs = {row["phase"]: row for row in await deletion_pg.rows("SELECT * FROM agent_deletion_cleanup")}
    assert {phase: (row["attempts"], row["last_error"]) for phase, row in jobs.items()} == {
        "archiving": (2, "OSError: disk"),
        "pending": (2, None),
        "completed": (2, None),
    }
    for phase in ("archiving", "pending"):
        job = await cleanup_dao.get_pending(ids[phase])
        assert job is not None
        pieces = await cleanup_dao.history_page(ids[phase], 0, 100)
        assert b"".join(piece.body for piece in pieces).decode() == texts[phase]
        assert (job.history_pieces, job.history_bytes) == (len(pieces), len(texts[phase].encode()))
        assert all(len(piece.body) <= PIECE_BYTES for piece in pieces)
    assert jobs["completed"]["history_pieces"] == 0
    assert await cleanup_dao.history_page(ids["completed"], 0, 100) == []
