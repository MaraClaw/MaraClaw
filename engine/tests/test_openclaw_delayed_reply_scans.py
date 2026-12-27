"""Idle-tick cost and forced rereads of the delayed-reply sweep, over real transcript files and counting fakes."""

import asyncio
from collections.abc import AsyncGenerator, Collection, Iterator, Sequence
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from sqlite3 import Connection
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.db.errors import DbError
from app.records.chat import ChatMessageRecord
from app.records.openclaw_reply_binding import OpenClawReplyBinding
from app.services import (
    openclaw_delayed_replies as recovery,
    openclaw_reply_authorization as authorization,
    openclaw_transcript,
)
from app.services.openclaw_transcript import (
    TranscriptQuery,
    TranscriptReply,
    TranscriptRow,
    TranscriptSource,
    open_transcript,
)
from app.services.quota_guard import AgentExpired
from app.services.realtime_runtime.contracts import RoutingOutcome
from app.services.response_identity import ResponseGuard
from test_openclaw_delayed_replies import NATIVE, append, transcript
from worker_progress_fixtures import WorkerHTTP, worker_http

__all__ = ["worker_http"]

OWNER, USER, TENANT = uuid4(), uuid4(), uuid4()


@dataclass(slots=True)
class Counters:
    locks: int = 0
    access: int = 0
    checkpoints: list[dict[str, int]] = field(default_factory=list)
    persisted: list[str] = field(default_factory=list)
    opens: int = 0
    reads: list[int] = field(default_factory=list)
    pages: int = 0
    active: bool = True


class FakeReplies:
    """In-memory stand-in for the reply DAO that keeps the row-lock re-read and cursor semantics."""

    def __init__(self, counters: Counters, bindings: list[OpenClawReplyBinding]) -> None:
        self.counters = counters
        self.bindings = {binding.id: binding for binding in bindings}
        self.media: dict[UUID, tuple[TranscriptReply, ...]] = {}
        self.publications: dict[UUID, tuple[ChatMessageRecord, ...]] = {}
        self.native: set[str] = set()

    async def page(self, after: UUID | None) -> tuple[OpenClawReplyBinding, ...]:
        self.counters.pages += 1
        agents = sorted({row.agent_id for row in self.bindings.values() if after is None or row.agent_id > after})[:20]
        return tuple(
            sorted((row for row in self.bindings.values() if row.agent_id in agents), key=lambda r: (r.agent_id, r.id))
        )

    async def pending_media_many(self, ids: list[UUID]) -> dict[UUID, tuple[TranscriptReply, ...]]:
        return {key: self.media[key] for key in ids if key in self.media}

    async def pending_publications_many(
        self, ids: list[UUID], skip: Collection[UUID] = ()
    ) -> dict[UUID, tuple[ChatMessageRecord, ...]]:
        rows = {key: tuple(row for row in self.publications.get(key, ()) if row.id not in skip) for key in ids}
        return {key: left for key, left in rows.items() if left}

    async def pending_media(self, binding_id: UUID) -> tuple[TranscriptReply, ...]:
        return self.media.get(binding_id, ())

    async def pending_publications(
        self, binding_id: UUID, skip: Collection[UUID] = ()
    ) -> tuple[ChatMessageRecord, ...]:
        return (await self.pending_publications_many([binding_id], skip)).get(binding_id, ())

    async def pending_publication(self, binding_id: UUID, message_id: UUID) -> ChatMessageRecord | None:
        return next((row for row in self.publications.get(binding_id, ()) if row.id == message_id), None)

    async def pending_message_ids(
        self, binding_ids: Collection[UUID], message_ids: Collection[UUID]
    ) -> frozenset[UUID]:
        return frozenset(
            row.id for key in binding_ids for row in self.publications.get(key, ()) if row.id in message_ids
        )

    def clear_publication(self, binding_id: UUID, message_id: UUID) -> None:
        left = tuple(row for row in self.publications.get(binding_id, ()) if row.id != message_id)
        if left:
            self.publications[binding_id] = left
        else:
            self.publications.pop(binding_id, None)

    async def lock(self, binding: OpenClawReplyBinding) -> OpenClawReplyBinding | None:
        self.counters.locks += 1
        return self.bindings.get(binding.id)

    async def checkpoint(self, binding_id: UUID, cursor: dict[str, int]) -> None:
        self.counters.checkpoints.append(dict(cursor))
        self.bindings[binding_id] = replace(self.bindings[binding_id], cursor=dict(cursor))

    async def advance_cursor(self, binding: OpenClawReplyBinding, cursor: dict[str, int]) -> None:
        stored = self.bindings.get(binding.id)
        if stored is not None and stored.cursor == binding.cursor:
            await self.checkpoint(binding.id, cursor)

    async def model_refs(self, _binding_id: UUID) -> list[str]:
        return []

    async def is_native_run(self, _agent_id: UUID, run_id: str) -> bool:
        return run_id in self.native

    async def native_runs(self, _agent_id: UUID, run_ids: Collection[str]) -> frozenset[str]:
        return frozenset(self.native.intersection(run_ids))

    async def persist(self, _binding: OpenClawReplyBinding, reply: TranscriptReply, _media: object) -> None:
        self.counters.persisted.append(reply.id)


class FakeDb:
    """The one write ``_publish`` makes on its connection: clearing a receipt's publication flag."""

    def __init__(self, replies: FakeReplies) -> None:
        self.replies = replies

    async def execute(self, _sql: str, params: dict[str, UUID]) -> None:
        self.replies.clear_publication(params["binding"], params["message"])


@dataclass(frozen=True, slots=True)
class Sweep:
    counters: Counters
    replies: FakeReplies
    agent: UUID
    db: Connection
    root: Path

    def add_binding(self, agent: UUID | None = None) -> OpenClawReplyBinding:
        binding = OpenClawReplyBinding(uuid4(), agent or self.agent, uuid4(), OWNER, TENANT, USER, {})
        self.replies.bindings[binding.id] = binding
        self.db.execute("INSERT INTO session_windows VALUES (?, ?)", (f"s-{binding.id}", binding.session_key))
        return binding


@pytest.fixture
def sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Sweep]:
    from app.services import agent_manager as agents

    counters, agent = Counters(), uuid4()
    replies = FakeReplies(counters, [])
    db = transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")

    async def lock(*_args: object, **_kwargs: object) -> None:
        counters.locks += 1

    async def access(*_args: object) -> None:
        counters.access += 1

    async def agent_row(_agent_id: UUID) -> SimpleNamespace:
        return SimpleNamespace(id=agent, creator_id=OWNER, tenant_id=TENANT)

    async def session_row(_session: UUID, _agent: UUID) -> SimpleNamespace:
        return SimpleNamespace(user_id=USER, source_channel="web")

    async def user_row(_user: UUID, *, fresh: bool) -> SimpleNamespace:
        assert fresh
        return SimpleNamespace(
            is_active=counters.active, must_change_password=False, tenant_id=TENANT, identity_id=None, identity=None
        )

    async def guard(_agent: object, _turn: None) -> ResponseGuard:
        return ResponseGuard.build([])

    @asynccontextmanager
    async def connection() -> AsyncGenerator[FakeDb]:
        yield FakeDb(replies)

    def counted_open(root: Path) -> AbstractContextManager[TranscriptSource]:
        counters.opens += 1
        return open_transcript(root)

    read = TranscriptSource.read

    def counted_read(
        source: TranscriptSource, queries: Sequence[TranscriptQuery]
    ) -> tuple[tuple[TranscriptRow, ...], ...]:
        counters.reads.append(len(queries))
        return read(source, queries)

    monkeypatch.setattr(agents.agent_manager, "_agent_dir", lambda _agent_id: tmp_path)
    monkeypatch.setattr(recovery, "openclaw_reply_dao", replies)
    monkeypatch.setattr(recovery, "connection_ctx", connection)
    monkeypatch.setattr(authorization, "openclaw_reply_dao", replies)
    monkeypatch.setattr(authorization, "connection_ctx", connection)
    for name in ("lock_tenants", "lock_user", "lock_agent"):
        monkeypatch.setattr(authorization, name, lock)
    monkeypatch.setattr(authorization, "check_agent_access", access)
    monkeypatch.setattr(authorization, "load_agent_for_new_work", agent_row)
    monkeypatch.setattr(authorization.chat_session_dao, "lock_for_agent", session_row)
    monkeypatch.setattr(authorization.user_dao, "get_with_identity", user_row)
    monkeypatch.setattr(recovery, "response_guard", guard)
    monkeypatch.setattr(recovery, "open_transcript", counted_open)
    monkeypatch.setattr(TranscriptSource, "read", counted_read)
    try:
        yield Sweep(counters, replies, agent, db, tmp_path)
    finally:
        db.close()


def silent_row(db: Connection, session: str, seq: int, *, role: str = "user") -> None:
    """One transcript row that holds no reply."""
    db.execute("INSERT INTO transcript_events VALUES (?, ?, '{}', NULL, ?, ?)", (session, seq, role, seq))
    db.commit()


def reset(counters: Counters) -> None:
    counters.locks = counters.access = counters.opens = counters.pages = 0
    counters.checkpoints.clear()
    counters.persisted.clear()
    counters.reads.clear()


async def test_idle_tick_takes_no_locks_authorization_or_checkpoint(sweep: Sweep) -> None:
    counters = sweep.counters
    bindings = [sweep.add_binding() for _ in range(3)]
    append(sweep.db, f"s-{bindings[0].id}", 1, text="hello")
    scanner = recovery.DelayedReplyRecovery()

    assert await scanner.scan_once() == 0
    assert counters.persisted == ["event-s-" + str(bindings[0].id) + "-1"]
    assert counters.reads == [3]
    assert (counters.locks, counters.access) != (0, 0)
    assert len(counters.checkpoints) == 1

    reset(counters)
    await scanner.scan_once()
    assert counters.reads == [1]  # only the binding that just consumed rows is reread, on its empty page
    assert (counters.locks, counters.access, counters.checkpoints) == (0, 0, [])

    reset(counters)
    await scanner.scan_once()
    assert (counters.locks, counters.access, counters.checkpoints, counters.reads) == (0, 0, [], [])
    assert counters.opens == 1
    assert counters.pages == 1


async def test_commit_touching_only_the_wal_is_recovered_after_idle_ticks(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    sweep.db.commit()
    scanner = recovery.DelayedReplyRecovery()
    await scanner.scan_once()
    await scanner.scan_once()
    reset(sweep.counters)
    database = sweep.root / "agents/main/agent/openclaw-agent.sqlite"
    size = database.stat().st_size

    append(sweep.db, f"s-{binding.id}", 1, text="late")
    await scanner.scan_once()

    assert database.stat().st_size == size
    assert sweep.counters.persisted == [f"event-s-{binding.id}-1"]
    assert len(sweep.counters.checkpoints) == 1


async def test_rows_without_replies_advance_the_cursor(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    silent_row(sweep.db, f"s-{binding.id}", 5)

    await recovery.DelayedReplyRecovery().scan_once()

    assert sweep.counters.persisted == []
    assert sweep.counters.checkpoints == [{f"s-{binding.id}": 5}]
    assert (sweep.counters.locks, sweep.counters.access) == (0, 0)


async def test_user_rows_and_native_replies_advance_the_cursor_without_locks(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    sweep.replies.native.add(NATIVE)
    silent_row(sweep.db, f"s-{binding.id}", 1)
    append(sweep.db, f"s-{binding.id}", 2, run=NATIVE)

    await recovery.DelayedReplyRecovery().scan_once()

    assert (sweep.counters.locks, sweep.counters.access) == (0, 0)
    assert sweep.counters.persisted == []
    assert sweep.counters.checkpoints == [{f"s-{binding.id}": 2}]


async def test_pending_media_takes_the_authorized_path_beside_a_user_row(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    silent_row(sweep.db, f"s-{binding.id}", 1)
    sweep.replies.media[binding.id] = (TranscriptReply("event-pending", "", "Waiting"),)

    await recovery.DelayedReplyRecovery().scan_once()

    assert sweep.counters.access == 1
    assert sweep.counters.persisted == ["event-pending"]
    assert sweep.counters.checkpoints == [{f"s-{binding.id}": 1}]


async def test_a_binding_without_access_passes_silent_rows_and_stops_at_a_reply(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    session = f"s-{binding.id}"
    silent_row(sweep.db, session, 1)
    sweep.counters.active = False
    scanner = recovery.DelayedReplyRecovery()

    await scanner.scan_once()
    assert sweep.replies.bindings[binding.id].cursor == {session: 1}

    append(sweep.db, session, 2, text="held")
    for _ in range(2):
        await scanner.scan_once()
    assert sweep.replies.bindings[binding.id].cursor == {session: 1}
    assert sweep.counters.persisted == []

    sweep.counters.active = True
    await scanner.scan_once()
    assert sweep.counters.persisted == [f"event-{session}-2"]
    assert sweep.replies.bindings[binding.id].cursor == {session: 2}


async def test_a_database_error_on_a_silent_page_stays_with_its_binding(
    sweep: Sweep, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = sorted([sweep.add_binding(), sweep.add_binding()], key=lambda binding: binding.id)
    for binding in (first, second):
        silent_row(sweep.db, f"s-{binding.id}", 1)
    advance = sweep.replies.advance_cursor

    async def broken(binding: OpenClawReplyBinding, cursor: dict[str, int]) -> None:
        if binding.id == first.id:
            raise DbError("database unavailable")
        await advance(binding, cursor)

    monkeypatch.setattr(sweep.replies, "advance_cursor", broken)
    scanner = recovery.DelayedReplyRecovery()

    await scanner.scan_once()

    assert scanner.database_failed
    assert sweep.replies.bindings[first.id].cursor == {}
    assert sweep.replies.bindings[second.id].cursor == {f"s-{second.id}": 1}


async def test_unauthorized_binding_keeps_its_cursor_until_reactivated(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    append(sweep.db, f"s-{binding.id}", 1, text="held")
    sweep.counters.active = False
    scanner = recovery.DelayedReplyRecovery()

    for _ in range(2):
        await scanner.scan_once()
    assert sweep.counters.checkpoints == []
    assert sweep.counters.persisted == []
    assert sweep.replies.bindings[binding.id].cursor == {}

    sweep.counters.active = True
    await scanner.scan_once()
    assert sweep.counters.persisted == [f"event-s-{binding.id}-1"]
    assert sweep.replies.bindings[binding.id].cursor == {f"s-{binding.id}": 1}


async def test_pending_media_and_the_backstop_force_rereads(sweep: Sweep) -> None:
    binding = sweep.add_binding()
    sweep.db.commit()
    now = [0.0]
    scanner = recovery.DelayedReplyRecovery(backstop=30.0, clock=lambda: now[0])
    await scanner.scan_once()
    reset(sweep.counters)

    await scanner.scan_once()
    assert sweep.counters.reads == []

    now[0] = 31.0
    await scanner.scan_once()
    assert sweep.counters.reads == [1]

    reset(sweep.counters)
    sweep.replies.media[binding.id] = (TranscriptReply("event-pending", "", "Waiting"),)
    await scanner.scan_once()
    await scanner.scan_once()
    assert sweep.counters.reads == [1, 1]
    assert sweep.counters.persisted == ["event-pending", "event-pending"]


async def test_a_binding_without_room_in_one_scan_is_read_in_the_next(
    sweep: Sweep, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(openclaw_transcript, "MAX_READ_BYTES", 1)
    first, second = sorted((sweep.add_binding() for _ in range(2)), key=lambda binding: binding.id)
    for binding in (first, second):
        append(sweep.db, f"s-{binding.id}", 1)
    scanner = recovery.DelayedReplyRecovery()

    await scanner.scan_once()
    assert sweep.counters.persisted == [f"event-s-{first.id}-1"]

    await scanner.scan_once()
    assert sweep.counters.persisted == [f"event-s-{first.id}-1", f"event-s-{second.id}-1"]


async def test_new_binding_is_read_while_the_others_stay_skipped(sweep: Sweep) -> None:
    sweep.add_binding()
    late = sweep.add_binding()
    sweep.db.commit()
    del sweep.replies.bindings[late.id]
    scanner = recovery.DelayedReplyRecovery()
    await scanner.scan_once()
    reset(sweep.counters)

    sweep.replies.bindings[late.id] = late
    await scanner.scan_once()

    assert sweep.counters.reads == [1]


async def test_agent_with_many_bindings_opens_once_and_keeps_separate_cursors(sweep: Sweep) -> None:
    bindings = [sweep.add_binding() for _ in range(25)]
    for binding in bindings:
        append(sweep.db, f"s-{binding.id}", 1, text="hello")

    assert await recovery.DelayedReplyRecovery().scan_once() == 0

    assert (sweep.counters.opens, sweep.counters.reads, sweep.counters.pages) == (1, [25], 1)
    assert sorted(sweep.counters.persisted) == sorted(f"event-s-{binding.id}-1" for binding in bindings)
    assert all(sweep.replies.bindings[b.id].cursor == {f"s-{b.id}": 1} for b in bindings)


async def test_sweep_budget_stops_between_whole_agent_groups_and_resumes(sweep: Sweep) -> None:
    bindings = [sweep.add_binding(uuid4()) for _ in range(21)]
    sweep.db.commit()
    scanner = recovery.DelayedReplyRecovery(budget=0.0)

    for _ in bindings:
        await scanner.scan_once()
    assert sweep.counters.reads == [1] * 21
    assert sweep.counters.opens == 21

    reset(sweep.counters)
    await scanner.scan_once()
    assert sweep.counters.reads == []


async def test_default_budget_finishes_the_whole_lap_in_one_scan(sweep: Sweep) -> None:
    for _ in range(21):
        sweep.add_binding(uuid4())
    sweep.db.commit()

    await recovery.DelayedReplyRecovery().scan_once()

    assert (sweep.counters.pages, sweep.counters.reads) == (2, [1] * 21)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("binding failed"),
        ValidationError.from_exception_data("reply", [{"type": "missing", "loc": ("id",), "input": {}}]),
        HTTPException(503, "unavailable"),
        AgentExpired("Agent"),
        asyncio.CancelledError(),
    ],
)
async def test_binding_failure_does_not_starve_following_bindings_or_agents(
    sweep: Sweep, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    first, sibling = sorted([sweep.add_binding(UUID(int=1)) for _ in range(2)], key=lambda binding: binding.id)
    later, last = sweep.add_binding(UUID(int=2)), sweep.add_binding(UUID(int=3))
    for binding in (first, sibling, later, last):
        append(sweep.db, f"s-{binding.id}", 1, text="reply")
    record_page = recovery._record_page
    now = [0.0]

    async def record(binding: OpenClawReplyBinding, rows: tuple[TranscriptRow, ...], root: Path):
        if binding.id == first.id:
            raise failure
        result = await record_page(binding, rows, root)
        if binding.id == later.id:
            now[0] = 2.0
        return result

    warning = Mock()
    monkeypatch.setattr(recovery, "_record_page", record)
    monkeypatch.setattr(recovery.logger, "warning", warning)
    scanner = recovery.DelayedReplyRecovery(budget=1.0, clock=lambda: now[0])

    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await scanner.scan_once()
        assert sweep.counters.persisted == []
        assert scanner._after is None
        return

    await scanner.scan_once()

    assert sweep.counters.persisted == [f"event-s-{binding.id}-1" for binding in (sibling, later)]
    assert sweep.replies.bindings[first.id].cursor == {}
    assert sweep.replies.bindings[last.id].cursor == {}
    assert scanner._after == later.agent_id
    assert warning.call_count == (0 if isinstance(failure, AgentExpired) else 1)
    await scanner.scan_once()
    assert sweep.replies.bindings[last.id].cursor == {f"s-{last.id}": 1}
    assert scanner._after is None


async def start_budgeted_loop(monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP) -> asyncio.Task[object]:
    monkeypatch.setattr(recovery.anyio, "sleep", worker_http.pacing.wait)
    task = worker_http.start_loop(
        "openclaw_delayed_replies",
        recovery.openclaw_delayed_reply_loop(),
        budget_seconds=recovery.PROGRESS_BUDGET_SECONDS,
    )
    await worker_http.pacing.paused()
    return task


@pytest.mark.usefixtures("sweep")
async def test_idle_scan_passes_beat_so_readiness_outlives_the_budget(
    monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP
) -> None:
    # Given the delayed-reply loop as a budgeted worker loop with no bindings.
    task = await start_budgeted_loop(monkeypatch, worker_http)
    # When four idle passes carry the clock past the budget.
    for _ in range(4):
        await worker_http.pacing.step()
        # Then each finished pass has beaten.
        await worker_http.ready(expected=True)
    assert not task.done()


@pytest.mark.parametrize("failing", ["page", "binding"])
async def test_database_failures_do_not_beat_so_readiness_goes_stale_then_recovers(
    sweep: Sweep, monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, failing: str
) -> None:
    # Given a binding with an unread reply, and a database failing either the page read (raised to the loop)
    # or the binding's receipt write (caught while scanning the binding).
    binding = sweep.add_binding()
    append(sweep.db, f"s-{binding.id}", 1, text="reply")
    sweep.db.commit()
    broken = AsyncMock(return_value=(), side_effect=DbError("database unavailable"))
    if failing == "page":
        monkeypatch.setattr(sweep.replies, "page", broken)
    else:
        monkeypatch.setattr(recovery, "_record_page", broken)
    task = await start_budgeted_loop(monkeypatch, worker_http)
    # When failing passes alone carry the clock past the budget.
    for _ in range(4):
        await worker_http.pacing.step()
    # Then readiness fails while health holds and the loop keeps running.
    await worker_http.ready(expected=False)
    assert not task.done()
    # And the next pass that reads and writes successfully beats.
    broken.side_effect = None
    await worker_http.pacing.step()
    await worker_http.ready(expected=True)


@pytest.mark.parametrize("failing", ["transcript", "publish"])
async def test_guest_and_delivery_failures_still_beat(
    sweep: Sweep, monkeypatch: pytest.MonkeyPatch, worker_http: WorkerHTTP, failing: str
) -> None:
    # Given a binding whose guest transcript cannot be opened, or whose live publication cannot be delivered.
    binding = sweep.add_binding()
    sweep.db.commit()
    if failing == "transcript":
        broken = Mock(side_effect=OSError("transcript unreadable"))
        monkeypatch.setattr(recovery, "open_transcript", broken)
    else:
        reply = ChatMessageRecord(uuid4(), sweep.agent, USER, "assistant", "reply")
        pending = AsyncMock(return_value={binding.id: (reply,)})
        monkeypatch.setattr(sweep.replies, "pending_publications_many", pending)
        broken = AsyncMock(side_effect=RuntimeError("client socket closed"))
        monkeypatch.setattr(recovery, "_publish", broken)
    task = await start_budgeted_loop(monkeypatch, worker_http)
    # When the failing passes carry the clock past the budget.
    for _ in range(4):
        await worker_http.pacing.step()
        # Then every finished pass still beats.
        await worker_http.ready(expected=True)
    assert broken.call_count == 5
    assert not task.done()


DELIVERED = RoutingOutcome(local_targets=1, delivered=1)
RETRYABLE = {
    "skipped_socket": RoutingOutcome(local_targets=1, skipped=1),
    "failed_send_without_eviction": RoutingOutcome(local_targets=1, failed=1),
    "remote_publish_error": RoutingOutcome(remote_instances=1, remote_publish_errors=1),
    "failed_publication": RoutingOutcome(publication_failed=True),
}
SETTLED = {
    "evicted_by_the_send": RoutingOutcome(local_targets=1, failed=1, evicted=1),
    "found_evicted": RoutingOutcome(local_targets=1, evicted=1, evicted_before_send=1),
    "nobody_watching": RoutingOutcome(),
}


@dataclass(slots=True)
class Wire:
    """Scripted ``manager.send_to_session``: each call takes the next step, then falls back to ``default``."""

    script: list[RoutingOutcome | BaseException] = field(default_factory=list)
    default: RoutingOutcome | BaseException = DELIVERED
    events: list[dict[str, object]] = field(default_factory=list)
    users: list[str] = field(default_factory=list)

    async def send(
        self, _agent: str, _session: str, event: dict[str, object], *, user_id: str, send_timeout: float
    ) -> RoutingOutcome:
        assert send_timeout == 1.0
        self.events.append(event)
        self.users.append(user_id)
        step = self.script.pop(0) if self.script else self.default
        if isinstance(step, BaseException):
            raise step
        return step


@dataclass(frozen=True, slots=True)
class Receipt:
    """One binding with one pending publication, whose sends go through ``wire``."""

    replies: FakeReplies
    binding: OpenClawReplyBinding
    message: ChatMessageRecord
    wire: Wire

    def pending(self) -> bool:
        return any(row.id == self.message.id for row in self.replies.publications.get(self.binding.id, ()))


@pytest.fixture
def receipt(sweep: Sweep, monkeypatch: pytest.MonkeyPatch) -> Receipt:
    from app.api.websocket import manager

    binding = sweep.add_binding()
    sweep.db.commit()
    message = ChatMessageRecord(uuid4(), sweep.agent, USER, "assistant", "reply")
    sweep.replies.publications[binding.id] = (message,)
    wire = Wire()
    monkeypatch.setattr(manager, "send_to_session", wire.send)
    return Receipt(sweep.replies, binding, message, wire)


async def scan_times(scanner: recovery.DelayedReplyRecovery, scans: int) -> None:
    for _ in range(scans):
        await scanner.scan_once()


@pytest.mark.parametrize("dropped", list(RETRYABLE.values()), ids=list(RETRYABLE))
async def test_retryable_drop_keeps_the_receipt_pending_until_a_later_scan_delivers_it(
    receipt: Receipt, dropped: RoutingOutcome
) -> None:
    receipt.wire.script = [dropped]
    scanner = recovery.DelayedReplyRecovery()

    await scanner.scan_once()
    assert receipt.pending()
    await scanner.scan_once()

    assert not receipt.pending()
    assert [event["message_id"] for event in receipt.wire.events] == [str(receipt.message.id)] * 2
    assert receipt.wire.users == [str(USER)] * 2


@pytest.mark.parametrize("outcome", list(SETTLED.values()), ids=list(SETTLED))
async def test_eviction_only_and_unwatched_replies_are_cleared_at_once(
    receipt: Receipt, outcome: RoutingOutcome
) -> None:
    receipt.wire.default = outcome
    scanner = recovery.DelayedReplyRecovery()

    await scanner.scan_once()
    assert not receipt.pending()
    await scanner.scan_once()

    assert len(receipt.wire.events) == 1


@pytest.mark.parametrize(
    ("failure", "warnings"),
    [(RETRYABLE["skipped_socket"], 1), (RuntimeError("redis down"), recovery.MAX_PUBLISH_ATTEMPTS + 1)],
    ids=["outcome", "raised"],
)
async def test_attempt_cap_keeps_the_flag_but_stops_sending_reading_and_authorizing(
    sweep: Sweep,
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
    failure: RoutingOutcome | RuntimeError,
    warnings: int,
) -> None:
    warning = Mock()
    monkeypatch.setattr(recovery.logger, "warning", warning)
    receipt.wire.default = failure
    scanner = recovery.DelayedReplyRecovery(clock=lambda: 0.0)

    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS)
    assert len(receipt.wire.events) == recovery.MAX_PUBLISH_ATTEMPTS
    reset(sweep.counters)
    await scan_times(scanner, 2)

    assert receipt.pending()
    assert len(receipt.wire.events) == recovery.MAX_PUBLISH_ATTEMPTS
    assert (sweep.counters.locks, sweep.counters.access, sweep.counters.reads) == (0, 0, [])
    assert warning.call_count == warnings


async def test_fresh_worker_retries_an_exhausted_receipt_with_the_same_message_id(receipt: Receipt) -> None:
    receipt.wire.default = RETRYABLE["skipped_socket"]
    await scan_times(recovery.DelayedReplyRecovery(), recovery.MAX_PUBLISH_ATTEMPTS)
    receipt.wire.default = DELIVERED

    await recovery.DelayedReplyRecovery().scan_once()

    assert not receipt.pending()
    assert {event["message_id"] for event in receipt.wire.events} == {str(receipt.message.id)}
    assert len(receipt.wire.events) == recovery.MAX_PUBLISH_ATTEMPTS + 1


@pytest.mark.parametrize(
    "failure", [DbError("database unavailable"), asyncio.CancelledError()], ids=["db", "cancelled"]
)
async def test_database_errors_and_cancellation_pass_through_without_spending_attempts(
    receipt: Receipt, failure: BaseException
) -> None:
    receipt.wire.script = [failure] * recovery.MAX_PUBLISH_ATTEMPTS
    receipt.wire.default = RETRYABLE["skipped_socket"]
    scanner = recovery.DelayedReplyRecovery()

    for _ in range(recovery.MAX_PUBLISH_ATTEMPTS):
        if isinstance(failure, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await scanner.scan_once()
        else:
            await scanner.scan_once()
            assert scanner.database_failed
        assert receipt.pending()
    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS + 1)

    assert receipt.pending()
    assert len(receipt.wire.events) == 2 * recovery.MAX_PUBLISH_ATTEMPTS


async def test_dropped_receipt_does_not_hold_back_the_next_one(receipt: Receipt) -> None:
    later = ChatMessageRecord(uuid4(), receipt.message.agent_id, USER, "assistant", "later")
    receipt.replies.publications[receipt.binding.id] = (receipt.message, later)
    receipt.wire.script = [RETRYABLE["skipped_socket"]]

    await recovery.DelayedReplyRecovery().scan_once()

    assert [row.id for row in receipt.replies.publications[receipt.binding.id]] == [receipt.message.id]
    assert [event["message_id"] for event in receipt.wire.events] == [str(receipt.message.id), str(later.id)]


async def test_exhausted_receipt_is_skipped_while_an_independent_receipt_publishes(receipt: Receipt) -> None:
    receipt.wire.default = RETRYABLE["skipped_socket"]
    scanner = recovery.DelayedReplyRecovery()
    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS)
    later = ChatMessageRecord(uuid4(), receipt.message.agent_id, USER, "assistant", "later")
    receipt.replies.publications[receipt.binding.id] = (receipt.message, later)
    receipt.wire.default = DELIVERED

    await scanner.scan_once()

    sent = [event["message_id"] for event in receipt.wire.events]
    assert sent.count(str(receipt.message.id)) == recovery.MAX_PUBLISH_ATTEMPTS
    assert sent.count(str(later.id)) == 1
    assert [row.id for row in receipt.replies.publications[receipt.binding.id]] == [receipt.message.id]


async def test_attempt_count_ends_with_the_receipt(receipt: Receipt) -> None:
    receipt.wire.default = RETRYABLE["skipped_socket"]
    scanner = recovery.DelayedReplyRecovery()
    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS - 1)
    # When the receipt leaves the queue for a lap and is flagged again, as a media enrichment does.
    queued = receipt.replies.publications.pop(receipt.binding.id)
    await scanner.scan_once()
    receipt.replies.publications[receipt.binding.id] = queued

    # Then it gets a whole budget again.
    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS + 1)
    assert len(receipt.wire.events) == 2 * recovery.MAX_PUBLISH_ATTEMPTS - 1


@pytest.mark.parametrize("fault", ["transcript_unreadable", "unauthorized"])
async def test_attempt_count_survives_a_lap_that_cannot_reach_the_receipt(
    sweep: Sweep, receipt: Receipt, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    receipt.wire.default = RETRYABLE["skipped_socket"]
    scanner = recovery.DelayedReplyRecovery()
    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS - 1)

    with monkeypatch.context() as broken:
        if fault == "transcript_unreadable":
            broken.setattr(recovery, "open_transcript", Mock(side_effect=OSError("transcript unreadable")))
        else:
            sweep.counters.active = False
        await scanner.scan_once()
    sweep.counters.active = True
    await scan_times(scanner, 2)

    assert receipt.pending()
    assert len(receipt.wire.events) == recovery.MAX_PUBLISH_ATTEMPTS


async def test_enrichment_of_an_exhausted_receipt_is_sent_with_a_fresh_budget(
    receipt: Receipt, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt.wire.default = RETRYABLE["skipped_socket"]
    scanner = recovery.DelayedReplyRecovery()
    await scan_times(scanner, recovery.MAX_PUBLISH_ATTEMPTS)

    async def enrich(binding: OpenClawReplyBinding, _page: tuple[TranscriptRow, ...], _root: Path):
        del receipt.replies.media[binding.id]
        return (receipt.message,)

    monkeypatch.setattr(recovery, "_record_page", enrich)
    receipt.replies.media[receipt.binding.id] = (TranscriptReply("event-media", "", "Waiting"),)
    await scanner.scan_once()

    assert len(receipt.wire.events) == recovery.MAX_PUBLISH_ATTEMPTS + 1


async def test_a_tool_only_page_still_sends_the_pending_publication(sweep: Sweep, receipt: Receipt) -> None:
    silent_row(sweep.db, f"s-{receipt.binding.id}", 1, role="toolResult")

    await recovery.DelayedReplyRecovery().scan_once()

    assert len(receipt.wire.events) == 1
    assert not receipt.pending()
    assert sweep.counters.checkpoints == [{f"s-{receipt.binding.id}": 1}]


@pytest.mark.parametrize(("channel", "authorized"), [("web", True), ("shared", False), ("agent", False)])
async def test_reply_binding_is_authorized_only_for_web_sessions(
    sweep: Sweep, monkeypatch: pytest.MonkeyPatch, channel: str, authorized: bool
) -> None:
    binding = sweep.add_binding()

    async def session_row(_session: UUID, _agent: UUID) -> SimpleNamespace:
        return SimpleNamespace(user_id=USER, source_channel=channel)

    monkeypatch.setattr(authorization.chat_session_dao, "lock_for_agent", session_row)
    assert (await authorization.authorize_reply_binding(binding) is not None) is authorized
