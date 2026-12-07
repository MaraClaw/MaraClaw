"""Restart interruption evidence over real OpenClaw guest rows, read through ``read_turns``.

Each ``Session`` holds what one dump of the OpenClaw alignment lab (2026-12-03) left for one turn in the guest's
``agents/main/agent/openclaw-agent.sqlite`` (``dump`` names the capture), from the turn's own input event on: the
``session_nodes`` entry, the ``transcript_events`` of its current window and its ``session_pending_inputs`` rows.
Values are copied unchanged; fields neither OpenClaw's run linking nor these readers use (prompt and tool text, usage,
routing, operator snapshots) are left out and longer text is cut to 72 characters. ``open_guest`` builds the database
from the real DDL in ``fixtures/openclaw_2026_12_1_schema.sql`` and ``seed`` stores each event the way the guest did:
as text, or zstd-compressed with its navigation row.
"""

import json
import re
import sqlite3
from collections.abc import Callable
from compression import zstd
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.services.openclaw_guest_reads import GuestReadError, Turn, TurnRead, read_turns
from app.services.openclaw_interrupted_inputs import Interruption
from app.services.openclaw_recovered_inputs import MAX_ENTRY_CHARS, MAX_RECOVERY_EVENTS

FIXTURE = Path(__file__).parent / "fixtures" / "openclaw_2026_12_1_schema.sql"
AGENT_DB = "agents/main/agent/openclaw-agent.sqlite"
AGENT_SCHEMA = dict(
    re.findall(r"^-- @database (\S+)\n(.*?)(?=^-- @database |\Z)", FIXTURE.read_text(), re.DOTALL | re.MULTILINE)
)[AGENT_DB]
# Agent schema 42 (OpenClaw 2026.11.13) has no end_cause; sqlite_master text of a real 2026.11.13 agent database.
PENDING_INPUTS_SCHEMA_42 = """CREATE TABLE session_pending_inputs (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  input_id TEXT NOT NULL UNIQUE,
  session_key TEXT NOT NULL,
  session_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  run_id TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  message_json TEXT NOT NULL,
  lifecycle_generation TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'interrupted', 'cancelled')),
  accepted_at INTEGER NOT NULL,
  consumed_event_id TEXT,
  UNIQUE (session_id, idempotency_key),
  FOREIGN KEY (session_key) REFERENCES session_nodes(session_key) ON DELETE CASCADE,
  FOREIGN KEY (session_id) REFERENCES session_windows(session_id) ON DELETE CASCADE
) STRICT"""


def edited(text: str, *path: str, value: object) -> str:
    """``text`` (one JSON document) with the value at ``path`` set to ``value``."""
    document = json.loads(text)
    target = document
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return json.dumps(document)


@dataclass(frozen=True, slots=True)
class Event:
    seq: int
    text: str
    navigation: str | None = None
    """``navigation_json`` of an event the guest stored zstd-compressed; ``None`` for one stored as text."""

    @property
    def id(self) -> str:
        return str(json.loads(self.text)["id"])


@dataclass(frozen=True, slots=True)
class Pending:
    """One ``session_pending_inputs`` row in column order; ``seq``, ``session_key`` and ``session_id`` come from the session."""

    input_id: str
    idempotency_key: str
    run_id: str
    request_hash: str
    message_json: str
    lifecycle_generation: str
    state: str
    accepted_at: int
    consumed_event_id: str | None
    end_cause: str | None
    origin_source_json: str | None


@dataclass(frozen=True, slots=True)
class Session:
    dump: str
    key: str
    window: str
    messages: tuple[str, ...]
    """The turn's message id (the adapter's run id), then the turn queued behind it when the dump has one."""
    entry: str
    events: tuple[Event, ...]
    pending: tuple[Pending, ...] = ()

    @property
    def message(self) -> UUID:
        return UUID(self.messages[0])

    @property
    def binding(self) -> UUID:
        """The reply binding id an engine turn needs for ``runtime_session_key`` to name this session."""
        return UUID(self.key.rsplit(":", 1)[1])

    def turn(self, index: int = 0) -> Turn:
        return Turn(self.key, UUID(self.messages[index]))

    def event(self, seq: int) -> Event:
        return next(event for event in self.events if event.seq == seq)

    def with_entry(self, **fields: object) -> Session:
        return replace(self, entry=json.dumps(json.loads(self.entry) | fields))

    def with_event(self, seq: int, *path: str, value: object) -> Session:
        events = tuple(
            replace(event, text=edited(event.text, *path, value=value)) if event.seq == seq else event
            for event in self.events
        )
        return replace(self, events=events)

    def with_pending(self, **fields: object) -> Session:
        return replace(self, pending=tuple(replace(row, **fields) for row in self.pending))

    def plus(self, *events: Event) -> Session:
        return replace(self, events=(*self.events, *events))

    def rekeyed(self, key: str, *messages: UUID) -> Session:
        """The same rows under the session key and message ids of a test's own engine rows."""
        pairs = [(self.key, key), *zip(self.messages, map(str, messages), strict=True)]

        def swap(text: str) -> str:
            for old, new in pairs:
                text = text.replace(old, new)
            return text

        def swapped(row: Pending) -> Pending:
            return replace(
                row,
                input_id=swap(row.input_id),
                idempotency_key=swap(row.idempotency_key),
                run_id=swap(row.run_id),
                message_json=swap(row.message_json),
            )

        return replace(
            self,
            key=key,
            messages=tuple(map(str, messages)),
            entry=swap(self.entry),
            events=tuple(replace(event, text=swap(event.text)) for event in self.events),
            pending=tuple(map(swapped, self.pending)),
        )


def open_guest(root: Path, *, tables: bool = True) -> sqlite3.Connection:
    """A live-WAL guest database under ``root``; with ``tables`` it has the 2026.12.1 agent schema."""
    path = root / AGENT_DB
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    _ = db.execute("PRAGMA journal_mode=WAL")
    if tables:
        db.executescript(AGENT_SCHEMA)
    return db


def seed(db: sqlite3.Connection, session: Session) -> None:
    """Write ``session``'s rows; seeding a later dump of the same turn moves it on as the guest did."""
    _ = db.execute(
        "INSERT OR REPLACE INTO session_nodes (session_key, current_session_id, entry_json, updated_at, status) "
        "VALUES (?, ?, ?, 0, ?)",
        (session.key, session.window, session.entry, json.loads(session.entry).get("status")),
    )
    _ = db.execute(
        "INSERT OR IGNORE INTO session_windows (session_id, session_key, created_at, updated_at) VALUES (?, ?, 0, 0)",
        (session.window, session.key),
    )
    for event in session.events:
        payload = event.text.encode()
        _ = db.execute(
            "INSERT OR REPLACE INTO transcript_events (session_id, seq, event_json, created_at, event_zstd, "
            "event_utf8_bytes, navigation_json) VALUES (?, ?, ?, 0, ?, ?, ?)",
            (
                session.window,
                event.seq,
                event.text if event.navigation is None else None,
                None if event.navigation is None else zstd.compress(payload),
                None if event.navigation is None else len(payload),
                event.navigation,
            ),
        )
    for row in session.pending:
        _ = db.execute(
            "INSERT OR REPLACE INTO session_pending_inputs (input_id, session_key, session_id, idempotency_key, run_id, "
            "request_hash, message_json, lifecycle_generation, state, accepted_at, consumed_event_id, end_cause, "
            "origin_source_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.input_id,
                session.key,
                session.window,
                row.idempotency_key,
                row.run_id,
                row.request_hash,
                row.message_json,
                row.lifecycle_generation,
                row.state,
                row.accepted_at,
                row.consumed_event_id,
                row.end_cause,
                row.origin_source_json,
            ),
        )
    db.commit()


def read(root: Path, turn: Turn) -> TurnRead:
    return read_turns(root, [turn])[turn.message_id]


def as_attempt(session: Session, index: int, attempt: int) -> Session:
    """``session`` as the guest wrote it when its turn ``index`` ran as ``attempt``: every run id of the turn carries it."""
    run = session.messages[index]

    def swap(text: str) -> str:
        return text.replace(run, f"{run}:{attempt}")

    return replace(
        session,
        entry=swap(session.entry),
        events=tuple(replace(event, text=swap(event.text)) for event in session.events),
        pending=tuple(
            replace(
                row,
                input_id=swap(row.input_id),
                idempotency_key=swap(row.idempotency_key),
                run_id=swap(row.run_id),
                message_json=swap(row.message_json),
            )
            for row in session.pending
        ),
    )


K_STOPPED = Session(
    dump="L1b-A/graceful-stop/dump-final",
    key="agent:main:hook:maraclaw:eb2eecde-b53b-451a-acab-14f8fb9df67e",
    window="9bd0b04c-cb0f-4458-947b-92545c5dd7c9",
    messages=("3bb0bd07-732f-4bb3-8945-0550ea5b8eb3",),
    entry=(
        '{"sessionId":"9bd0b04c-cb0f-4458-947b-92545c5dd7c9","abortedLastRun":true,"activeWriterRun'
        'Id":"3bb0bd07-732f-4bb3-8945-0550ea5b8eb3","lifecycleRestartScope":"6e633b426b994483a4b415'
        'ac64a67451","startedAt":1796277393899,"status":"killed","endedAt":1796277421361,"lastRunId'
        '":"3bb0bd07-732f-4bb3-8945-0550ea5b8eb3"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"0c97db42-3ce8-41c5-b112-a81ec3da668d","parentId":"c5b93234-2b4e-49'
                '94-b31e-4c0454079dc4","timestamp":"2026-12-03T05:56:50.653Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"3bb0bd07-732f-4bb3-8945-0'
                '550ea5b8eb3:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"81f6fe33-a168-4c98-'
                '9e4e-d35fa28dface","parentId":"0c97db42-3ce8-41c5-b112-a81ec3da668d","timestamp":"2026-12-'
                '03T05:56:50.366Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"be86'
                '3641-48f0-41ae-b5ba-22aff32cc067","parentId":"81f6fe33-a168-4c98-9e4e-d35fa28dface","times'
                'tamp":"2026-12-03T05:56:51.270Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"be863641-48f0-41ae-b5ba-22aff32cc067","parentId":"81f6fe33-a168'
                '-4c98-9e4e-d35fa28dface"},"reset":{"type":"custom","id":"be863641-48f0-41ae-b5ba-22aff32cc'
                '067"},"model":{"type":"custom","id":"be863641-48f0-41ae-b5ba-22aff32cc067"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"d240bab5-348c-4232-87b7-295265175f6b","parentId":"be863641-48f0-41'
                'ae-b5ba-22aff32cc067","timestamp":"2026-12-03T05:56:59.458Z","message":{"role":"assistant"'
                ',"content":[],"stopReason":"aborted","errorCode":"OPENCLAW_RESTART_ABORT","__openclaw":{"r'
                'unId":"3bb0bd07-732f-4bb3-8945-0550ea5b8eb3"}}}'
            ),
        ),
    ),
)


K_KILLED = Session(
    dump="L1b-A/docker-kill/dump-final",
    key="agent:main:hook:maraclaw:cf54c2ac-9600-48bc-8d21-77decae873d3",
    window="bdb5b533-b5a5-4c96-9431-5f70706d06c9",
    messages=("80a87786-3a7f-4249-a115-3b6938bd08e8",),
    entry=(
        '{"sessionId":"bdb5b533-b5a5-4c96-9431-5f70706d06c9","abortedLastRun":true,"activeWriterRun'
        'Id":"80a87786-3a7f-4249-a115-3b6938bd08e8","lifecycleRestartScope":"32e42af9fe854e3aa4b4a0'
        'd8734ec100","startedAt":1796277679874,"status":"killed","endedAt":1796277743325,"lastRunId'
        '":"80a87786-3a7f-4249-a115-3b6938bd08e8"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"097c1e41-2510-4391-8c22-2b48424936c0","parentId":"e4efac6b-b101-43'
                '35-be6a-c12d643bb360","timestamp":"2026-12-03T06:01:19.923Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"80a87786-3a7f-4249-a115-3'
                'b6938bd08e8:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"df8b9a08-3f09-4da3-'
                '929a-9f5f3922857b","parentId":"097c1e41-2510-4391-8c22-2b48424936c0","timestamp":"2026-12-'
                '03T06:01:18.418Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"c890'
                '6b32-86a6-41dc-b3dd-658d6b6777a3","parentId":"df8b9a08-3f09-4da3-929a-9f5f3922857b","times'
                'tamp":"2026-12-03T06:01:21.223Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"c8906b32-86a6-41dc-b3dd-658d6b6777a3","parentId":"df8b9a08-3f09'
                '-4da3-929a-9f5f3922857b"},"reset":{"type":"custom","id":"c8906b32-86a6-41dc-b3dd-658d6b677'
                '7a3"},"model":{"type":"custom","id":"c8906b32-86a6-41dc-b3dd-658d6b6777a3"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
    ),
)


K_CRASHED = Session(
    dump="L1b-A/crash-in-container/dump-final",
    key="agent:main:hook:maraclaw:14bf7557-0307-4302-95e9-b91f2e864b26",
    window="9c98a994-313f-4155-ad1e-05a248b2d305",
    messages=("5ed12af8-4a00-4c7c-a4d7-37886d90e5ac",),
    entry=(
        '{"sessionId":"9c98a994-313f-4155-ad1e-05a248b2d305","abortedLastRun":true,"activeWriterRun'
        'Id":"5ed12af8-4a00-4c7c-a4d7-37886d90e5ac","lifecycleRestartScope":"b5a0f8b16a824b07aa99b5'
        '82a03f23b1","startedAt":1796277201130,"status":"killed","endedAt":1796277242329,"lastRunId'
        '":"5ed12af8-4a00-4c7c-a4d7-37886d90e5ac"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"5ea0219a-e941-4df1-b4f3-8511fc5d11f1","parentId":"aa0cb6fa-b20a-49'
                '45-8110-a3b0294e9958","timestamp":"2026-12-03T05:53:21.335Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"5ed12af8-4a00-4c7c-a4d7-3'
                '7886d90e5ac:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"c84443a8-9684-4113-'
                'a9d0-76b6e44b4df3","parentId":"5ea0219a-e941-4df1-b4f3-8511fc5d11f1","timestamp":"2026-12-'
                '03T05:53:20.899Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"5983'
                '0ef0-0db4-4f35-af69-399f76ce6d6e","parentId":"c84443a8-9684-4113-a9d0-76b6e44b4df3","times'
                'tamp":"2026-12-03T05:53:21.694Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"59830ef0-0db4-4f35-af69-399f76ce6d6e","parentId":"c84443a8-9684'
                '-4113-a9d0-76b6e44b4df3"},"reset":{"type":"custom","id":"59830ef0-0db4-4f35-af69-399f76ce6'
                'd6e"},"model":{"type":"custom","id":"59830ef0-0db4-4f35-af69-399f76ce6d6e"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
    ),
)


QUEUED_CANCELLED = Session(
    dump="L1b-D/queued-crash-in-container/dump-final",
    key="agent:main:hook:maraclaw:c287b535-b396-4588-89af-2f3ab013af90",
    window="38ad2b71-ac91-4655-827b-f19c6108164e",
    messages=("176ead0f-633a-4d42-920a-6d2347ccca57", "358503f3-a812-4e32-b31f-0383619fc2fb"),
    entry=(
        '{"sessionId":"38ad2b71-ac91-4655-827b-f19c6108164e","abortedLastRun":true,"activeWriterRun'
        'Id":"176ead0f-633a-4d42-920a-6d2347ccca57","lifecycleRestartScope":"538b0b4008ff40d4b514d0'
        '04381154ed","startedAt":1796279157772,"status":"killed","endedAt":1796279189652,"lastRunId'
        '":"176ead0f-633a-4d42-920a-6d2347ccca57"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"05bac6ea-bede-493b-a47b-4d9221986f20","parentId":"9b0a483a-db25-4e'
                '4e-b6ea-bde62bc01183","timestamp":"2026-12-03T06:25:57.785Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"176ead0f-633a-4d42-920a-6'
                'd2347ccca57:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"512335a5-bb2a-4309-'
                'a656-db5fb5a35715","parentId":"05bac6ea-bede-493b-a47b-4d9221986f20","timestamp":"2026-12-'
                '03T06:25:57.719Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"3837'
                '9c55-ff22-463a-8595-e91ea095ec02","parentId":"512335a5-bb2a-4309-a656-db5fb5a35715","times'
                'tamp":"2026-12-03T06:25:57.889Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"38379c55-ff22-463a-8595-e91ea095ec02","parentId":"512335a5-bb2a'
                '-4309-a656-db5fb5a35715"},"reset":{"type":"custom","id":"38379c55-ff22-463a-8595-e91ea095e'
                'c02"},"model":{"type":"custom","id":"38379c55-ff22-463a-8595-e91ea095ec02"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
    ),
    pending=(
        Pending(
            "9a8a00b3-5a3b-4bb0-83b8-874251b8e0ef",
            "358503f3-a812-4e32-b31f-0383619fc2fb:user",
            "358503f3-a812-4e32-b31f-0383619fc2fb",
            "3d62d2ce868a18d716f5ff29761e69a976f4fabb4d1f1bf006d3466bfb0490e1",
            '{"role":"user","content":"L1b queued second input: reply with one short sentence","timestamp":1796279159211,"idempotencyKey":"358503f3-a812-4e32-b31f-0383619fc2fb:user","__openclaw":{"senderIsOwner":true,"senderId":"gateway-owner","senderIdentity":{"type":"profile","id":"gateway-owner"},"requesterOrigin":{"sessionKey":"agent:main:hook:maraclaw:c287b535-b396-4588-89af-2f3ab013af90","operatorProfileId":"gateway-owner"}}}',
            "824e2482-1cb7-4f11-af8d-488571760b06",
            "cancelled",
            1796279159225,
            None,
            "restart-unrecoverable",
            None,
        ),
    ),
)


STOPPED_BEFORE_RESUME_STEP = Session(
    dump="L1b-A/graceful-stop/dump-after-interrupt",
    key="agent:main:hook:maraclaw:eb2eecde-b53b-451a-acab-14f8fb9df67e",
    window="9bd0b04c-cb0f-4458-947b-92545c5dd7c9",
    messages=("3bb0bd07-732f-4bb3-8945-0550ea5b8eb3",),
    entry=(
        '{"sessionId":"9bd0b04c-cb0f-4458-947b-92545c5dd7c9","abortedLastRun":true,"activeWriterRun'
        'Id":"3bb0bd07-732f-4bb3-8945-0550ea5b8eb3","lifecycleRestartScope":"6e633b426b994483a4b415'
        'ac64a67451","resumeAfterRestart":{"operatorSource":{"kind":"gateway"},"sourceRunId":"3bb0b'
        'd07-732f-4bb3-8945-0550ea5b8eb3","scope":"6e633b426b994483a4b415ac64a67451"},"startedAt":1'
        '796277393899,"status":"killed","endedAt":1796277421361,"lastRunId":"3bb0bd07-732f-4bb3-894'
        '5-0550ea5b8eb3"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"0c97db42-3ce8-41c5-b112-a81ec3da668d","parentId":"c5b93234-2b4e-49'
                '94-b31e-4c0454079dc4","timestamp":"2026-12-03T05:56:50.653Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"3bb0bd07-732f-4bb3-8945-0'
                '550ea5b8eb3:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"81f6fe33-a168-4c98-'
                '9e4e-d35fa28dface","parentId":"0c97db42-3ce8-41c5-b112-a81ec3da668d","timestamp":"2026-12-'
                '03T05:56:50.366Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"be86'
                '3641-48f0-41ae-b5ba-22aff32cc067","parentId":"81f6fe33-a168-4c98-9e4e-d35fa28dface","times'
                'tamp":"2026-12-03T05:56:51.270Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"be863641-48f0-41ae-b5ba-22aff32cc067","parentId":"81f6fe33-a168'
                '-4c98-9e4e-d35fa28dface"},"reset":{"type":"custom","id":"be863641-48f0-41ae-b5ba-22aff32cc'
                '067"},"model":{"type":"custom","id":"be863641-48f0-41ae-b5ba-22aff32cc067"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"d240bab5-348c-4232-87b7-295265175f6b","parentId":"be863641-48f0-41'
                'ae-b5ba-22aff32cc067","timestamp":"2026-12-03T05:56:59.458Z","message":{"role":"assistant"'
                ',"content":[],"stopReason":"aborted","errorCode":"OPENCLAW_RESTART_ABORT","__openclaw":{"r'
                'unId":"3bb0bd07-732f-4bb3-8945-0550ea5b8eb3"}}}'
            ),
        ),
    ),
)


KILLED_BEFORE_RESUME_STEP = Session(
    dump="L1b-A/docker-kill/dump-after-interrupt",
    key="agent:main:hook:maraclaw:cf54c2ac-9600-48bc-8d21-77decae873d3",
    window="bdb5b533-b5a5-4c96-9431-5f70706d06c9",
    messages=("80a87786-3a7f-4249-a115-3b6938bd08e8",),
    entry=(
        '{"sessionId":"bdb5b533-b5a5-4c96-9431-5f70706d06c9","abortedLastRun":false,"activeWriterRu'
        'nId":"80a87786-3a7f-4249-a115-3b6938bd08e8","lifecycleRunId":"80a87786-3a7f-4249-a115-3b69'
        '38bd08e8","lifecycleRestartScope":"32e42af9fe854e3aa4b4a0d8734ec100","startedAt":179627767'
        "9874}"
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"097c1e41-2510-4391-8c22-2b48424936c0","parentId":"e4efac6b-b101-43'
                '35-be6a-c12d643bb360","timestamp":"2026-12-03T06:01:19.923Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"80a87786-3a7f-4249-a115-3'
                'b6938bd08e8:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"df8b9a08-3f09-4da3-'
                '929a-9f5f3922857b","parentId":"097c1e41-2510-4391-8c22-2b48424936c0","timestamp":"2026-12-'
                '03T06:01:18.418Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"c890'
                '6b32-86a6-41dc-b3dd-658d6b6777a3","parentId":"df8b9a08-3f09-4da3-929a-9f5f3922857b","times'
                'tamp":"2026-12-03T06:01:21.223Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"c8906b32-86a6-41dc-b3dd-658d6b6777a3","parentId":"df8b9a08-3f09'
                '-4da3-929a-9f5f3922857b"},"reset":{"type":"custom","id":"c8906b32-86a6-41dc-b3dd-658d6b677'
                '7a3"},"model":{"type":"custom","id":"c8906b32-86a6-41dc-b3dd-658d6b6777a3"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
    ),
)


QUEUED_BEFORE_RESUME_STEP = Session(
    dump="L1b-D/queued-crash-in-container/dump-after-interrupt",
    key="agent:main:hook:maraclaw:c287b535-b396-4588-89af-2f3ab013af90",
    window="38ad2b71-ac91-4655-827b-f19c6108164e",
    messages=("176ead0f-633a-4d42-920a-6d2347ccca57", "358503f3-a812-4e32-b31f-0383619fc2fb"),
    entry=(
        '{"sessionId":"38ad2b71-ac91-4655-827b-f19c6108164e","abortedLastRun":false,"activeWriterRu'
        'nId":"176ead0f-633a-4d42-920a-6d2347ccca57","lifecycleRunId":"176ead0f-633a-4d42-920a-6d23'
        '47ccca57","lifecycleRestartScope":"538b0b4008ff40d4b514d004381154ed","startedAt":179627915'
        "7772}"
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"05bac6ea-bede-493b-a47b-4d9221986f20","parentId":"9b0a483a-db25-4e'
                '4e-b6ea-bde62bc01183","timestamp":"2026-12-03T06:25:57.785Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"176ead0f-633a-4d42-920a-6'
                'd2347ccca57:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"512335a5-bb2a-4309-'
                'a656-db5fb5a35715","parentId":"05bac6ea-bede-493b-a47b-4d9221986f20","timestamp":"2026-12-'
                '03T06:25:57.719Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"3837'
                '9c55-ff22-463a-8595-e91ea095ec02","parentId":"512335a5-bb2a-4309-a656-db5fb5a35715","times'
                'tamp":"2026-12-03T06:25:57.889Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"38379c55-ff22-463a-8595-e91ea095ec02","parentId":"512335a5-bb2a'
                '-4309-a656-db5fb5a35715"},"reset":{"type":"custom","id":"38379c55-ff22-463a-8595-e91ea095e'
                'c02"},"model":{"type":"custom","id":"38379c55-ff22-463a-8595-e91ea095ec02"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
    ),
    pending=(
        Pending(
            "9a8a00b3-5a3b-4bb0-83b8-874251b8e0ef",
            "358503f3-a812-4e32-b31f-0383619fc2fb:user",
            "358503f3-a812-4e32-b31f-0383619fc2fb",
            "3d62d2ce868a18d716f5ff29761e69a976f4fabb4d1f1bf006d3466bfb0490e1",
            '{"role":"user","content":"L1b queued second input: reply with one short sentence","timestamp":1796279159211,"idempotencyKey":"358503f3-a812-4e32-b31f-0383619fc2fb:user","__openclaw":{"senderIsOwner":true,"senderId":"gateway-owner","senderIdentity":{"type":"profile","id":"gateway-owner"},"requesterOrigin":{"sessionKey":"agent:main:hook:maraclaw:c287b535-b396-4588-89af-2f3ab013af90","operatorProfileId":"gateway-owner"}}}',
            "824e2482-1cb7-4f11-af8d-488571760b06",
            "queued",
            1796279159225,
            None,
            None,
            None,
        ),
    ),
)


COMPLETED = Session(
    dump="L1b-B/sigusr2-12.1/dump-final",
    key="agent:main:hook:maraclaw:391681d3-35cc-4b65-96ef-a6b0c191bbc6",
    window="5add96f3-df5e-4eb4-8a8b-1ef33a594d61",
    messages=("a0691fe0-064f-44b4-a050-4cd3163601b9",),
    entry=(
        '{"sessionId":"5add96f3-df5e-4eb4-8a8b-1ef33a594d61","abortedLastRun":false,"activeWriterRu'
        'nId":"a0691fe0-064f-44b4-a050-4cd3163601b9","startedAt":1796278293588,"status":"done","end'
        'edAt":1796278446547,"lastRunId":"a0691fe0-064f-44b4-a050-4cd3163601b9"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"ab864bf7-df50-44ee-8a45-68e951f21b87","parentId":"4783facd-be6b-47'
                'a0-af94-9705b6a49d6e","timestamp":"2026-12-03T06:11:36.143Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"a0691fe0-064f-44b4-a050-4'
                'cd3163601b9:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"cd62a1c1-6fb6-4eee-'
                'b17c-1c719b36c8ef","parentId":"ab864bf7-df50-44ee-8a45-68e951f21b87","timestamp":"2026-12-'
                '03T06:11:36.094Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"f535'
                'ba6f-81ee-4a4b-9e3f-716b606bbbb4","parentId":"cd62a1c1-6fb6-4eee-b17c-1c719b36c8ef","times'
                'tamp":"2026-12-03T06:11:36.208Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"f535ba6f-81ee-4a4b-9e3f-716b606bbbb4","parentId":"cd62a1c1-6fb6'
                '-4eee-b17c-1c719b36c8ef"},"reset":{"type":"custom","id":"f535ba6f-81ee-4a4b-9e3f-716b606bb'
                'bb4"},"model":{"type":"custom","id":"f535ba6f-81ee-4a4b-9e3f-716b606bbbb4"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"7c4d8688-02e9-4269-adf1-1abca379ed8c","parentId":"f535ba6f-81ee-4a'
                '4b-9e3f-716b606bbbb4","timestamp":"2026-12-03T06:14:06.383Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #11: held 150s"}],"stopReason":"stop","__ope'
                'nclaw":{"runId":"a0691fe0-064f-44b4-a050-4cd3163601b9"}}}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"custom","customType":"openclaw:bootstrap-context:full","data":{},"id":"2956438e-f'
                '2a8-4589-bd19-63d20663abc2","parentId":"7c4d8688-02e9-4269-adf1-1abca379ed8c","timestamp":'
                '"2026-12-03T06:14:06.430Z"}'
            ),
        ),
    ),
)


MARKER = json.loads(STOPPED_BEFORE_RESUME_STEP.entry)["resumeAfterRestart"]
OTHER_RUN = K_KILLED.messages[0]


@pytest.mark.parametrize(
    ("session", "index", "expected"),
    [
        pytest.param(K_STOPPED, 0, Interruption.WHILE_RUNNING, id="stopped-not-resumed"),
        pytest.param(K_KILLED, 0, Interruption.WHILE_RUNNING, id="killed-not-resumed"),
        pytest.param(K_CRASHED, 0, Interruption.WHILE_RUNNING, id="crashed-not-resumed"),
        pytest.param(QUEUED_CANCELLED, 0, Interruption.WHILE_RUNNING, id="run-ahead-of-a-queued-input"),
        pytest.param(QUEUED_CANCELLED, 1, Interruption.BEFORE_START, id="queued-input-cancelled"),
        pytest.param(STOPPED_BEFORE_RESUME_STEP, 0, None, id="stopped-before-the-resume-step"),
        pytest.param(KILLED_BEFORE_RESUME_STEP, 0, None, id="killed-before-the-resume-step"),
        pytest.param(QUEUED_BEFORE_RESUME_STEP, 0, None, id="run-before-the-resume-step"),
        pytest.param(QUEUED_BEFORE_RESUME_STEP, 1, None, id="queued-input-before-the-resume-step"),
        pytest.param(COMPLETED, 0, None, id="completed-across-an-in-process-restart"),
    ],
)
def test_real_guest_shapes_read_as_their_lab_verdict(
    tmp_path: Path, session: Session, index: int, expected: Interruption | None
) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, session)
        assert (tmp_path / f"{AGENT_DB}-wal").stat().st_size > 0
        assert read(tmp_path, session.turn(index)) == TurnRead(None, expected)
    finally:
        db.close()


@pytest.mark.parametrize(
    ("session", "index", "expected"),
    [
        pytest.param(K_STOPPED, 0, Interruption.WHILE_RUNNING, id="killed-while-running"),
        pytest.param(QUEUED_CANCELLED, 1, Interruption.BEFORE_START, id="cancelled-before-start"),
    ],
)
@pytest.mark.parametrize(
    ("attempt", "settled"),
    [
        pytest.param(2, True, id="attempt-2"),
        pytest.param(3, True, id="attempt-3"),
        pytest.param(4, False, id="attempt-4"),
    ],
)
def test_a_retried_attempt_is_read_as_its_message_and_no_other_attempt_is(
    tmp_path: Path, session: Session, index: int, expected: Interruption, attempt: int, settled: bool
) -> None:
    # Given a guest that ran the turn as a retried attempt and was restarted for good.
    db = open_guest(tmp_path)
    try:
        seed(db, as_attempt(session, index, attempt))
        # When the engine reads the evidence of its message.
        answer = read(tmp_path, session.turn(index))
        another = read(tmp_path, Turn(session.key, uuid4()))
        # Then an attempt the adapter makes settles the message, and another message stays unsettled.
        assert answer == TurnRead(None, expected if settled else None)
        assert another == TurnRead(None, None)
    finally:
        db.close()


def test_a_retried_run_that_replied_is_not_interrupted(tmp_path: Path) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, as_attempt(K_STOPPED, 0, 2).with_event(8, "message", "stopReason", value="stop"))
        assert read(tmp_path, K_STOPPED.turn()) == TurnRead(None, None)
    finally:
        db.close()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda s: s.with_entry(status="done"), id="not-killed"),
        pytest.param(lambda s: s.with_entry(abortedLastRun=False), id="not-aborted"),
        pytest.param(lambda s: s.with_entry(lastRunId=OTHER_RUN), id="another-last-run"),
        pytest.param(lambda s: s.with_entry(lifecycleRunId=s.messages[0]), id="run-in-flight"),
        pytest.param(lambda s: s.with_entry(resumeAfterRestart=MARKER), id="resume-pending"),
        pytest.param(lambda s: s.with_entry(mainRestartRecovery=MARKER), id="main-recovery-pending"),
        pytest.param(lambda s: s.with_event(8, "message", "stopReason", value="stop"), id="run-replied"),
        pytest.param(
            lambda s: s.with_event(5, "message", "idempotencyKey", value=f"{OTHER_RUN}:user"), id="input-missing"
        ),
        pytest.param(lambda s: s.plus(replace(s.event(5), seq=9)), id="input-twice"),
        pytest.param(lambda s: s.plus(Event(9, "not json")), id="unreadable-later-event"),
    ],
)
def test_a_killed_run_without_every_part_of_its_final_shape_is_not_settled(
    tmp_path: Path, change: Callable[[Session], Session]
) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, change(K_STOPPED))
        assert read(tmp_path, K_STOPPED.turn()) == TurnRead(None, None)
    finally:
        db.close()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda s: s.with_pending(state="queued"), id="still-queued"),
        pytest.param(lambda s: s.with_pending(state="interrupted"), id="interrupted"),
        pytest.param(lambda s: s.with_pending(end_cause=None), id="no-end-cause"),
        pytest.param(lambda s: s.with_pending(consumed_event_id=s.event(5).id), id="consumed"),
        pytest.param(lambda s: s.with_pending(run_id=OTHER_RUN), id="another-run"),
        pytest.param(lambda s: s.with_pending(idempotency_key=f"{OTHER_RUN}:user"), id="another-input"),
    ],
)
def test_a_cancelled_queued_input_without_every_part_of_its_final_shape_is_not_settled(
    tmp_path: Path, change: Callable[[Session], Session]
) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, change(QUEUED_CANCELLED))
        assert read(tmp_path, QUEUED_CANCELLED.turn(1)) == TurnRead(None, None)
    finally:
        db.close()


def test_both_final_shapes_for_one_run_contradict_each_other(tmp_path: Path) -> None:
    session = QUEUED_CANCELLED
    run = session.messages[0]
    cancelled = replace(session.pending[0], input_id=str(uuid4()), idempotency_key=f"{run}:user", run_id=run)
    db = open_guest(tmp_path)
    try:
        seed(db, replace(session, pending=(*session.pending, cancelled)))
        assert read(tmp_path, session.turn()) == TurnRead(None, None)
    finally:
        db.close()


def test_the_same_cancelled_input_in_two_windows_is_ambiguous(tmp_path: Path) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, QUEUED_CANCELLED)
        seed(db, replace(QUEUED_CANCELLED, window=str(uuid4())).with_pending(input_id=str(uuid4())))
        _ = db.execute(
            "UPDATE session_nodes SET current_session_id = ? WHERE session_key = ?",
            (QUEUED_CANCELLED.window, QUEUED_CANCELLED.key),
        )
        db.commit()
        assert read(tmp_path, QUEUED_CANCELLED.turn(1)) == TurnRead(None, None)
    finally:
        db.close()


def test_two_users_sessions_settle_independently(tmp_path: Path) -> None:
    queued = UUID(QUEUED_CANCELLED.messages[1])
    db = open_guest(tmp_path)
    try:
        seed(db, K_STOPPED)
        seed(db, QUEUED_CANCELLED)
        answers = [
            read(tmp_path, turn).interrupted
            for turn in (
                K_STOPPED.turn(),
                QUEUED_CANCELLED.turn(1),
                Turn(QUEUED_CANCELLED.key, K_STOPPED.message),
                Turn(K_STOPPED.key, queued),
                Turn(K_STOPPED.key, uuid4()),
            )
        ]
        assert answers == [Interruption.WHILE_RUNNING, Interruption.BEFORE_START, None, None, None]
    finally:
        db.close()


def test_agent_schema_42_without_an_end_cause_is_not_settled_and_raises_nothing(tmp_path: Path) -> None:
    session = QUEUED_CANCELLED
    row = session.pending[0]
    db = open_guest(tmp_path)
    try:
        db.executescript(f"DROP TABLE session_pending_inputs; {PENDING_INPUTS_SCHEMA_42}; PRAGMA user_version = 42;")
        seed(db, replace(session, pending=()))
        _ = db.execute(
            "INSERT INTO session_pending_inputs (input_id, session_key, session_id, idempotency_key, run_id, "
            "request_hash, message_json, lifecycle_generation, state, accepted_at, consumed_event_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.input_id,
                session.key,
                session.window,
                row.idempotency_key,
                row.run_id,
                row.request_hash,
                row.message_json,
                row.lifecycle_generation,
                row.state,
                row.accepted_at,
                row.consumed_event_id,
            ),
        )
        db.commit()
        assert read(tmp_path, session.turn(1)) == TurnRead(None, None)
        assert read(tmp_path, session.turn()) == TurnRead(None, Interruption.WHILE_RUNNING)
    finally:
        db.close()


@pytest.mark.parametrize(
    "entry",
    [
        "not json",
        "[]",
        '"killed"',
        K_STOPPED.entry[:-1] + ',"padding":"' + "x" * MAX_ENTRY_CHARS + '"}',
    ],
    ids=["text", "array", "string", "oversize"],
)
def test_a_malformed_or_unbounded_entry_is_not_settled(tmp_path: Path, entry: str) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, K_STOPPED)
        _ = db.execute("UPDATE session_nodes SET entry_json = ?", (entry,))
        db.commit()
        assert read(tmp_path, K_STOPPED.turn()) == TurnRead(None, None)
    finally:
        db.close()


def test_an_input_older_than_the_read_window_is_not_settled(tmp_path: Path) -> None:
    last = K_KILLED.events[-1].seq
    later = (
        Event(seq, json.dumps({"type": "custom", "customType": "openclaw.cache-ttl", "id": f"later-{seq}"}))
        for seq in range(last + 1, last + 1 + MAX_RECOVERY_EVENTS)
    )
    db = open_guest(tmp_path)
    try:
        seed(db, K_KILLED.plus(*later))
        assert read(tmp_path, K_KILLED.turn()) == TurnRead(None, None)
    finally:
        db.close()


def test_a_missing_database_or_table_is_not_settled(tmp_path: Path) -> None:
    assert read(tmp_path / "absent", K_KILLED.turn()) == TurnRead(None, None)
    db = open_guest(tmp_path / "empty", tables=False)
    try:
        _ = db.execute("CREATE TABLE session_pending_inputs (run_id TEXT)")
        db.commit()
        assert read(tmp_path / "empty", K_KILLED.turn()) == TurnRead(None, None)
    finally:
        db.close()


def test_an_unexpected_column_layout_is_unreadable_instead_of_settling(tmp_path: Path) -> None:
    db = open_guest(tmp_path, tables=False)
    try:
        _ = db.execute("CREATE TABLE session_nodes (session_key TEXT, entry_json TEXT)")
        _ = db.execute("CREATE TABLE transcript_events (session_id TEXT, seq INTEGER)")
        _ = db.execute("INSERT INTO session_nodes VALUES (?, ?)", (K_KILLED.key, K_KILLED.entry))
        db.commit()
        answer = read(tmp_path, K_KILLED.turn())
        assert isinstance(answer.recovery, GuestReadError)
        assert isinstance(answer.interrupted, GuestReadError)
    finally:
        db.close()
