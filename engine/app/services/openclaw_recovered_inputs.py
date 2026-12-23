"""Exact guest evidence that OpenClaw resumed the interrupted run of a delivered native turn and finished it.

A gateway restart that resumes work (an in-place restart, or an image without a per-start restart-resume scope)
appends a user-role input whose ``provenance`` is ``{kind: internal_system, sourceTool: restart, runId: <interrupted
run>}`` and answers it under a NEW run id. The engine's message id is the interrupted run id, so that ``runId`` is the
only exact link from the new run back to the message; 2026.11.13 omits it, and its resumes stay unsettled.
"""

import sqlite3
from compression import zstd
from dataclasses import dataclass
from typing import Annotated, ClassVar, Final
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from app.core.json_types import JsonValue
from app.services.openclaw_run_ids import engine_run_id
from app.services.openclaw_transcript import MAX_EVENT_BYTES, DeliveryMirror, _deadline_handler

MAX_ENTRY_CHARS: Final = 1024 * 1024
MAX_RECOVERY_EVENTS: Final = 1000
READ_SECONDS: Final = 2.0
_nodes = TypeAdapter(list[tuple[str, str]])
_rows = TypeAdapter(list[tuple[int, str | None, bytes | None]])
type _Id = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512)]
# The run ids of the engine's own turns are read as the message id, whichever attempt ran (``openclaw_run_ids``).
type _EngineRunId = Annotated[str, AfterValidator(engine_run_id)]


class _Flags(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    aborted: JsonValue = None
    error: JsonValue = None
    yielded: JsonValue = None
    continuation_pending: JsonValue = Field(default=None, alias="continuationPending")

    @property
    def clean(self) -> bool:
        return all(
            value is None or value is False
            for value in (self.aborted, self.error, self.yielded, self.continuation_pending)
        )


class _Run(_Flags):
    run_id: Annotated[_Id, AfterValidator(engine_run_id)] | None = Field(default=None, alias="runId")
    run_terminal: StrictBool = Field(default=False, alias="runTerminal")


class _Provenance(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    kind: str
    source_tool: str | None = Field(default=None, alias="sourceTool")
    run_id: _EngineRunId | None = Field(default=None, alias="runId")


class _Message(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    role: str
    stop_reason: str | None = Field(default=None, alias="stopReason")
    idempotency_key: str | None = Field(default=None, alias="idempotencyKey")
    provenance: _Provenance | None = None
    run: _Run = Field(default_factory=_Run, alias="__openclaw")
    mirror: DeliveryMirror = Field(default_factory=DeliveryMirror, alias="openclawDeliveryMirror")


class SessionEvent(BaseModel):
    """The fields of one transcript event that link runs, inputs and replies; message text is never read here."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    type: str
    id: _Id
    parent_id: str | None = Field(default=None, alias="parentId")
    message: _Message | None = None

    @property
    def said(self) -> _Message | None:
        return self.message if self.type == "message" else None

    def input_of(self, run_id: str) -> bool:
        """The engine's own input of ``run_id``: the adapter submits it with idempotency key ``<run id>:user``."""
        said = self.said
        key = None if said is None else said.idempotency_key
        return (
            said is not None
            and said.role == "user"
            and key is not None
            and key.endswith(":user")
            and engine_run_id(key.removesuffix(":user")) == run_id
        )

    def reply_of(self, run_id: str) -> bool:
        """A completed assistant reply of ``run_id``, with the stop reasons the reply reader accepts."""
        said = self.said
        return (
            said is not None
            and said.role == "assistant"
            and said.stop_reason in ("stop", "end_turn")
            and said.run.run_id == run_id
            and not said.mirror.fallback_notice
        )

    def resumes(self, run_id: str) -> bool:
        said = self.said
        origin = None if said is None else said.provenance
        return (
            said is not None
            and said.role == "user"
            and origin is not None
            and (origin.kind, origin.source_tool, origin.run_id) == ("internal_system", "restart", run_id)
        )


class SessionEntry(BaseModel):
    """The run lifecycle fields of ``session_nodes.entry_json``."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    status: JsonValue = None
    aborted_last_run: JsonValue = Field(default=None, alias="abortedLastRun")
    last_run_id: JsonValue = Field(default=None, alias="lastRunId")
    lifecycle_run_id: JsonValue = Field(default=None, alias="lifecycleRunId")
    resume_after_restart: JsonValue = Field(default=None, alias="resumeAfterRestart")
    main_restart_recovery: JsonValue = Field(default=None, alias="mainRestartRecovery")

    @field_validator("last_run_id")
    @classmethod
    def _engine_last_run(cls, run_id: JsonValue) -> JsonValue:
        return engine_run_id(run_id) if isinstance(run_id, str) else run_id

    @property
    def at_rest(self) -> bool:
        """No run in flight and no restart resume pending, so nothing OpenClaw still does can change the last run.

        Before a restarted gateway finishes its startup resume step the entry still shows the pre-restart state: a
        killed run keeps ``lifecycleRunId``, a stopped one keeps its ``resumeAfterRestart`` marker.
        """
        return (
            self.lifecycle_run_id is None and self.resume_after_restart is None and self.main_restart_recovery is None
        )


@dataclass(frozen=True, slots=True)
class GuestSession:
    entry: SessionEntry
    events: tuple[SessionEvent | None, ...]
    """The newest events of the current transcript, oldest first; ``None`` for one that could not be read."""

    def after(self, anchor: int) -> tuple[SessionEvent, ...] | None:
        """Every event after position ``anchor``, or ``None`` when one of them could not be read."""
        later = self.events[anchor + 1 :]
        readable = tuple(event for event in later if event is not None)
        return readable if len(readable) == len(later) else None


@dataclass(frozen=True, slots=True)
class SuccessfulRecovery:
    source_run_id: UUID
    session_key: str
    transcript_run_id: str
    event_id: str


def _event(plain: str | None, compressed: bytes | None) -> SessionEvent | None:
    try:
        payload = (
            plain
            if plain is not None
            else (
                zstd.ZstdDecompressor().decompress(compressed, max_length=MAX_EVENT_BYTES + 1)
                if compressed is not None
                else b""
            )
        )
        return SessionEvent.model_validate_json(payload) if len(payload) <= MAX_EVENT_BYTES else None
    except ValidationError, zstd.ZstdError:
        return None


def read_entry(db: sqlite3.Connection, session_key: str) -> tuple[str, SessionEntry] | None:
    """The current session id and the one entry of ``session_key``.

    ``None`` when a table is missing or the entry is absent, duplicated, oversized or malformed.
    """
    tables = db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('session_nodes', 'transcript_events')"
    ).fetchall()
    if len(tables) != 2:
        return None
    nodes = _nodes.validate_python(
        db.execute(
            "SELECT current_session_id, entry_json FROM session_nodes "
            "WHERE session_key = ? AND length(entry_json) <= ? LIMIT 2",
            (session_key, MAX_ENTRY_CHARS),
        ).fetchall()
    )
    if len(nodes) != 1:
        return None
    session_id, entry = nodes[0]
    try:
        return session_id, SessionEntry.model_validate_json(entry)
    except ValidationError:
        return None


def read_events(db: sqlite3.Connection, session_id: str) -> tuple[SessionEvent | None, ...]:
    """The newest ``MAX_RECOVERY_EVENTS`` events of one transcript, as ``GuestSession.events`` holds them.

    Callers anchor every rule on an event inside this window, so a run older than the window is never judged on a partial
    transcript.
    """
    rows = _rows.validate_python(
        db.execute(
            "SELECT seq, CASE WHEN length(event_json) <= ? THEN event_json END, "
            "CASE WHEN length(event_zstd) <= ? THEN event_zstd END FROM transcript_events "
            "WHERE session_id = ? ORDER BY seq DESC LIMIT ?",
            (MAX_EVENT_BYTES, MAX_EVENT_BYTES, session_id, MAX_RECOVERY_EVENTS),
        ).fetchall()
    )
    return tuple(_event(plain, compressed) for _, plain, compressed in reversed(rows))


def _final_reply(session: GuestSession, run_id: str) -> SessionEvent | None:
    replies = [event for event in session.events if event is not None and event.reply_of(run_id)]
    # Codex also records interim assistant messages with stopReason=stop; runTerminal marks the final one.
    finals = [event for event in replies if event.said is not None and event.said.run.run_terminal] or replies
    return finals[0] if len(finals) == 1 else None


def _answered_input(session: GuestSession, reply: SessionEvent, run_id: str) -> int | None:
    """Position of the user-role input ``reply`` answers: its ``parentId`` chain may pass only through other events
    of ``run_id`` and non-message events (system prompt, runtime context) on the way there."""
    positions = {event.id: position for position, event in enumerate(session.events) if event is not None}
    if len(positions) != sum(event is not None for event in session.events):
        return None
    current = reply
    for _ in session.events:
        position = positions.get(current.parent_id or "")
        parent = None if position is None else session.events[position]
        if position is None or parent is None:
            return None
        said = parent.said
        if said is not None and said.role == "user":
            return position
        if said is not None and said.run.run_id != run_id:
            return None
        current = parent
    return None


def successful_recovery(db: sqlite3.Connection, session_key: str, message_id: UUID) -> SuccessfulRecovery | None:
    """The finished resume of exactly this run: its single clean final reply, linked by ``provenance.runId``.

    The entry must show the resuming run as the session's last run, done and at rest; its final reply must answer
    the restart-resume input naming ``message_id``, and every event after that input must be readable.

    ``db`` is a read-only connection inside the caller's read transaction (``openclaw_guest_reads``); this call bounds
    its own queries by ``READ_SECONDS``. Anything missing, ambiguous or malformed is ``None``; SQLite failures propagate.
    """
    db.set_progress_handler(_deadline_handler(READ_SECONDS), 1000)
    try:
        found = read_entry(db, session_key)
        if found is None:
            return None
        session_id, entry = found
        resumed = entry.last_run_id
        if (
            entry.status != "done"
            or entry.aborted_last_run is not False
            or not entry.at_rest
            or not isinstance(resumed, str)
        ):
            return None
        session = GuestSession(entry, read_events(db, session_id))
    except ValidationError:
        return None
    final = _final_reply(session, resumed)
    if final is None or final.said is None or not final.said.run.clean:
        return None
    position = _answered_input(session, final, resumed)
    resume = None if position is None else session.events[position]
    if position is None or resume is None or not resume.resumes(str(message_id)) or session.after(position) is None:
        return None
    return SuccessfulRecovery(message_id, session_key, resumed, final.id)
