"""Exact guest evidence that OpenClaw resumed the interrupted run of a delivered native turn and finished it.

A gateway restart that resumes work (an in-place restart, or an image without a per-start restart-resume scope)
appends a user-role input whose ``provenance`` is ``{kind: internal_system, sourceTool: restart, runId: <interrupted
run>}`` and answers it under a NEW run id. The engine's message id is the interrupted run id, so that ``runId`` is the
only exact link from the new run back to the message; 2026.11.13 omits it, and its resumes stay unsettled.
"""

import sqlite3
from dataclasses import dataclass
from typing import Annotated, ClassVar, Final
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from app.services.openclaw_run_ids import engine_run_id
from app.services.openclaw_transcript import DeliveryMirror, StoredEvents, _deadline_handler

MAX_ENTRY_BYTES: Final = 1024 * 1024
MAX_RECOVERY_EVENTS: Final = 1000
READ_SECONDS: Final = 2.0
_nodes = TypeAdapter(list[tuple[str, str]])


def _is_there(value: object) -> bool:
    return value is not None


def _is_set(value: object) -> bool:
    return value is not None and value is not False


# `GuestSession` keeps many events, so none of their fields may be large.
type _Id = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512)]
type _Text = Annotated[str, StringConstraints(max_length=512)]
type _Flag = Annotated[bool, BeforeValidator(_is_set)]
type _IsThere = Annotated[bool, BeforeValidator(_is_there)]
# The run ids of the engine's own turns are read as the message id, whichever attempt ran (``openclaw_run_ids``).
type _EngineRunId = Annotated[_Text, AfterValidator(engine_run_id)]


class _Flags(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    aborted: _Flag = False
    error: _Flag = False
    yielded: _Flag = False
    continuation_pending: _Flag = Field(default=False, alias="continuationPending")

    @property
    def clean(self) -> bool:
        return not (self.aborted or self.error or self.yielded or self.continuation_pending)


class _Run(_Flags):
    run_id: Annotated[_Id, AfterValidator(engine_run_id)] | None = Field(default=None, alias="runId")
    run_terminal: StrictBool = Field(default=False, alias="runTerminal")


class _Provenance(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    kind: _Text
    source_tool: _Text | None = Field(default=None, alias="sourceTool")
    run_id: _EngineRunId | None = Field(default=None, alias="runId")


class _Message(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    role: _Text
    stop_reason: _Text | None = Field(default=None, alias="stopReason")
    idempotency_key: _Text | None = Field(default=None, alias="idempotencyKey")
    provenance: _Provenance | None = None
    run: _Run = Field(default_factory=_Run, alias="__openclaw")
    mirror: DeliveryMirror = Field(default_factory=DeliveryMirror, alias="openclawDeliveryMirror")


class SessionEvent(BaseModel):
    """The fields of one transcript event that link runs, inputs and replies; message text is never read here."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    type: _Text
    id: _Id
    parent_id: _Text | None = Field(default=None, alias="parentId")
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
    status: _Text | None = None
    aborted_last_run: StrictBool | None = Field(default=None, alias="abortedLastRun")
    last_run_id: _EngineRunId | None = Field(default=None, alias="lastRunId")
    lifecycle_run_id: _IsThere = Field(default=False, alias="lifecycleRunId")
    resume_after_restart: _IsThere = Field(default=False, alias="resumeAfterRestart")
    main_restart_recovery: _IsThere = Field(default=False, alias="mainRestartRecovery")

    @property
    def at_rest(self) -> bool:
        """No run in flight and no restart resume pending, so nothing OpenClaw still does can change the last run.

        Before a restarted gateway finishes its startup resume step the entry still shows the pre-restart state: a
        killed run keeps ``lifecycleRunId``, a stopped one keeps its ``resumeAfterRestart`` marker.
        """
        return not (self.lifecycle_run_id or self.resume_after_restart or self.main_restart_recovery)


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


def _event(payload: str | bytes) -> SessionEvent | None:
    try:
        return SessionEvent.model_validate_json(payload)
    except ValidationError:
        return None


def read_entry(db: sqlite3.Connection, session_key: str) -> tuple[str, SessionEntry] | None:
    """The current session id and the one entry of ``session_key``.

    ``None`` when a table is missing or the entry is absent, duplicated, oversized or malformed.
    """
    tables = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name IN ('session_nodes', 'transcript_events') LIMIT 3"
    ).fetchall()
    if len(tables) != 2:
        return None
    nodes = _nodes.validate_python(
        db.execute(
            "SELECT current_session_id, entry_json FROM session_nodes "
            "WHERE session_key = ? AND octet_length(current_session_id) <= 512 AND octet_length(entry_json) <= ? LIMIT 2",
            (session_key, MAX_ENTRY_BYTES),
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
    """The newest events of one transcript, as ``GuestSession.events`` holds them.

    They are ``MAX_RECOVERY_EVENTS`` at most, and fewer when `StoredEvents` has no room for all. Callers anchor every rule
    on an event inside this window, so a run older than the window is never judged on a partial transcript.
    """
    keys = db.execute(
        "SELECT ?, seq FROM transcript_events WHERE session_id = ? AND typeof(seq) = 'integer' ORDER BY seq DESC LIMIT ?",
        (session_id, session_id, MAX_RECOVERY_EVENTS),
    ).fetchall()
    return tuple(_event(payload) for _, _, payload in StoredEvents(db).read(keys))[::-1]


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
        if entry.status != "done" or entry.aborted_last_run is not False or not entry.at_rest or resumed is None:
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
