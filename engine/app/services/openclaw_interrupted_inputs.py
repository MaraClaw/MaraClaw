"""Exact guest evidence that a guest restart ended a delivered native turn for good, and how far it had got.

Two final shapes exist (lab dumps of OpenClaw 2026.12.1 and 2026.11.13, see docs/shared-openclaw-runtime.md):

- before start: the turn was queued behind another run and the restart cancelled it; its pending input row reads
  ``cancelled`` with end cause ``restart-unrecoverable`` and no consumed event.
- while running: the restarted gateway declined to resume the run (a per-start restart-resume scope changed); the
  session entry reads ``killed`` with ``abortedLastRun`` for this run and no resume pending, and the run never
  recorded a final reply.
"""

import sqlite3
from enum import StrEnum
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from app.services.openclaw_recovered_inputs import READ_SECONDS, GuestSession, read_entry, read_events
from app.services.openclaw_run_ids import message_run_ids
from app.services.openclaw_transcript import _deadline_handler

_names = TypeAdapter(list[tuple[str]])
_pending = TypeAdapter(list[tuple[str, str | None, str | None]])


class Interruption(StrEnum):
    BEFORE_START = "before_start"
    WHILE_RUNNING = "while_running"


def _cancelled_before_start(db: sqlite3.Connection, session_key: str, message_id: UUID) -> bool:
    columns = _names.validate_python(
        db.execute("SELECT name FROM pragma_table_info('session_pending_inputs')").fetchall()
    )
    # Agent schema 42 (2026.11.13) records no end cause, so a cancelled row there does not say why.
    if ("end_cause",) not in columns:
        return False
    rows = [
        row
        for run_id in message_run_ids(message_id)
        for row in _pending.validate_python(
            db.execute(
                "SELECT state, end_cause, consumed_event_id FROM session_pending_inputs "
                "WHERE session_key = ? AND run_id = ? AND idempotency_key = ? LIMIT 2",
                (session_key, run_id, f"{run_id}:user"),
            ).fetchall()
        )
    ]
    return len(rows) == 1 and rows[0] == ("cancelled", "restart-unrecoverable", None)


def _killed_while_running(db: sqlite3.Connection, session_key: str, run_id: str) -> bool:
    found = read_entry(db, session_key)
    if found is None:
        return False
    session_id, entry = found
    if (
        entry.status != "killed"
        or entry.aborted_last_run is not True
        or entry.last_run_id != run_id
        or not entry.at_rest
    ):
        return False
    session = GuestSession(entry, read_events(db, session_id))
    inputs = [position for position, event in enumerate(session.events) if event is not None and event.input_of(run_id)]
    if len(inputs) != 1:
        return False
    later = session.after(inputs[0])
    return later is not None and not any(event.reply_of(run_id) for event in later)


def interruption(db: sqlite3.Connection, session_key: str, message_id: UUID) -> Interruption | None:
    """How a guest restart ended this exact run for good, or ``None`` without exact final evidence.

    ``db`` is a read-only connection inside the caller's read transaction (``openclaw_guest_reads``); this call bounds
    its own queries by ``READ_SECONDS``. Anything missing, ambiguous, malformed or from an older schema is ``None``.
    Evidence of both kinds at once contradicts itself and is ``None`` too. SQLite failures propagate.
    """
    db.set_progress_handler(_deadline_handler(READ_SECONDS), 1000)
    try:
        before = _cancelled_before_start(db, session_key, message_id)
        during = _killed_while_running(db, session_key, str(message_id))
    except ValidationError:
        return None
    if before == during:
        return None
    return Interruption.BEFORE_START if before else Interruption.WHILE_RUNNING
