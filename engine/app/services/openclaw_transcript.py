"""OpenClaw 2026.12.1 SQLite adapter: read the live WAL, never replay guest work."""

import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Generator, Sequence
from compression import zstd
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Annotated, ClassVar, Literal, override

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    FailFast,
    Field,
    StrictBool,
    StrictInt,
    TypeAdapter,
    ValidationError,
)

from app.core.json_types import object_call
from app.records.chat_attachment import ChatAttachment
from app.records.openclaw_reply_binding import ReplyMedia, TranscriptReply
from app.services.openclaw_run_ids import engine_run_id
from app.services.storage_runtime.channel_files import open_guest_file
from app.services.storage_runtime.guest_sqlite import GuestDatabase, open_guest_database

PAGE_SIZE = 100
MAX_EVENT_BYTES = 2 * 1024 * 1024
MAX_READ_BYTES = 64 * 1024 * 1024  # of the events in one answer, where a page of the largest would take 200 MB
_MAX_NOTE_CHARS = 32 * 1024  # which leave the 500 for a chat, once it has replaced the names of models in them
_SILENT_REPLY = "NO_REPLY"  # the whole reply, in any case, of an agent that has nothing to tell the user
_MEDIA = re.compile(r"(?m)(?:^|(?<=\s))MEDIA:\s*([^\r\n]+)")
# A line that is only one directive in emphasis or a code span is the directive too (OpenClaw 2026.12.18). The first
# branch takes a whole fenced block, so an example inside one stays text.
_WRAPPED_MEDIA = re.compile(
    r"""^[ \t]*(?P<fence>`{3,}|~{3,})[^`\n]*\n(?s:.*?)(?:^[ \t]*(?P=fence)|\Z)
    |^[ \t]*(?:
        (?P<code>`+)[ \t]*(?P<quoted>MEDIA:[^`\r\n]+)(?P=code)
        |(?P<star>\*\*?)(?P<starred>MEDIA:[^*\r\n]+)(?<!\s)(?P=star)
        |(?P<bar>__?)(?P<barred>MEDIA:(?:[^_\r\n]|_(?=\w))+)(?<!\s)(?P=bar)
    )[ \t]*$""",
    re.MULTILINE | re.VERBOSE,
)
_TABLES = ("session_windows", "session_nodes", "session_pending_inputs", "transcript_events")
# SQLite keeps the written order of a CROSS JOIN, so the planner cannot go back to scanning all events. A guest can keep
# anything of any size in any column, so only keys like those of OpenClaw count.
_EVENTS_AFTER = (
    "SELECT w.session_id, e.seq FROM session_windows w CROSS JOIN transcript_events e ON e.session_id = w.session_id "
    "WHERE w.session_key = ? AND typeof(w.session_id) = 'text' AND octet_length(w.session_id) <= 512 "
    "AND typeof(e.seq) = 'integer' "
    "AND e.seq > COALESCE((SELECT value FROM json_each(?) WHERE key = w.session_id), 0) "
    "ORDER BY e.seq, w.session_id LIMIT ?"
)
_NEWEST_EVENTS = (
    "SELECT w.session_id, e.seq FROM session_windows w CROSS JOIN transcript_events e ON e.session_id = w.session_id "
    "WHERE w.session_key = ? AND typeof(w.session_id) = 'text' AND octet_length(w.session_id) <= 512 "
    "AND typeof(e.seq) = 'integer' "
    "ORDER BY e.seq DESC LIMIT 1000"
)
_keys = TypeAdapter(list[tuple[str, int]])
_event = TypeAdapter(tuple[str | None, bytes | None])
_cells = TypeAdapter(list[tuple[str | None]])
_DATABASE = "agents/main/agent/openclaw-agent.sqlite"


class _AnswerSignature(BaseModel):
    """What OpenAI's models sign a block with that is their answer, and not a comment on the way to it."""

    v: Literal[1]
    phase: Literal["final_answer"]


def _signs_answer(signature: object) -> bool:
    if not isinstance(signature, str):
        return False
    try:
        _ = _AnswerSignature.model_validate_json(signature)
    except ValidationError:
        return False
    return True


class _TextBlock(BaseModel):
    type: str
    text: str = ""
    is_answer: Annotated[bool, BeforeValidator(_signs_answer)] = Field(default=False, alias="textSignature")


class _Run(BaseModel):
    run_id: str = Field(alias="runId", min_length=1, max_length=512)
    run_terminal: StrictBool = Field(default=False, alias="runTerminal")


def _is_fallback_notice(kind: object) -> bool:
    return kind == "model-fallback"


def _is_false(value: object) -> bool:
    return value is False


class DeliveryMirror(BaseModel):
    """The mark OpenClaw puts on an assistant row that it wrote itself."""

    # The row "Model switched from ...", recorded after a fallback model's answer under that answer's run id.
    fallback_notice: Annotated[bool, BeforeValidator(_is_fallback_notice)] = Field(default=False, alias="kind")


class _Message(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(populate_by_name=True)
    role: str
    # An event has room for a million blocks, and an error for each would take hundreds of times its size.
    content: str | Annotated[list[_TextBlock], FailFast()]
    stop_reason: str | None = Field(default=None, alias="stopReason")
    run: _Run = Field(alias="__openclaw")
    mirror: DeliveryMirror = Field(default_factory=DeliveryMirror, alias="openclawDeliveryMirror")
    hidden: Annotated[bool, BeforeValidator(_is_false)] = Field(default=False, alias="display")


class _Envelope(BaseModel):
    type: str
    id: str = Field(min_length=1, max_length=512)
    message: _Message


class GoalStatus(StrEnum):
    """The statuses OpenClaw 2026.12.7 to 2026.12.10 give a session goal; any other is unreadable, never a guess."""

    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    USAGE_LIMITED = "usage_limited"
    BUDGET_LIMITED = "budget_limited"
    COMPLETE = "complete"


def _short(moment: object) -> object:
    return moment if isinstance(moment, int | float) or (isinstance(moment, str) and len(moment) <= 64) else None


def _cut_note(note: str) -> str:
    return note[:_MAX_NOTE_CHARS]


class _Goal(BaseModel):
    id: str = Field(min_length=1, max_length=512)
    status: GoalStatus
    updated_at: Annotated[int | float | str | None, BeforeValidator(_short)] = Field(default=None, alias="updatedAt")
    continuation_turns: StrictInt = Field(default=0, alias="continuationTurns")
    tokens_used: StrictInt = Field(default=0, alias="tokensUsed")
    last_status_note: Annotated[str, AfterValidator(_cut_note)] | None = Field(default=None, alias="lastStatusNote")


class _GoalEntry(BaseModel):
    goal: _Goal | None = None


@dataclass(frozen=True, slots=True)
class TranscriptRow:
    session_id: str
    seq: int
    event: TranscriptReply | None


@dataclass(slots=True)
class ReplyMediaError(Exception):
    code: str

    @override
    def __str__(self) -> str:
        return self.code


@dataclass(frozen=True, slots=True)
class SessionGoal:
    """One session's OpenClaw goal, the ``$.goal`` object of its ``session_nodes.entry_json``.

    ``updated_at`` is kept as stored: whether OpenClaw writes epoch milliseconds or an ISO string is not pinned, so
    compare it for equality only. The counters are 0 and the note is ``None`` when OpenClaw wrote none. The note is
    text the guest wrote: untrusted.
    """

    id: str
    status: GoalStatus
    updated_at: int | float | str | None
    continuation_turns: int
    tokens_used: int
    last_status_note: str | None


@dataclass(slots=True)
class SessionGoalUnreadableError(Exception):
    """A session entry is there but its goal cannot be trusted: never read it as complete, and never as no goal."""

    code: str

    @override
    def __str__(self) -> str:
        return self.code


type GoalRead = SessionGoal | SessionGoalUnreadableError | None


@dataclass(frozen=True, slots=True)
class FileStamp:
    device: int
    inode: int
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class TranscriptHint:
    """Change hint for one agent database: the stamps of the main file and its ``-wal``."""

    database: FileStamp
    wal: FileStamp | None


@dataclass(frozen=True, slots=True)
class TranscriptQuery:
    session_key: str
    after: dict[str, int]


def _stamp(info: os.stat_result) -> FileStamp:
    return FileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _deadline_handler(seconds: float) -> Callable[[], int]:
    deadline = time.monotonic() + seconds
    return lambda: int(time.monotonic() >= deadline)


@dataclass(slots=True)
class StoredEvents:
    """Reads the events of a transcript one at a time, as many as `MAX_READ_BYTES` has room for."""

    db: sqlite3.Connection
    left: int = field(default_factory=lambda: MAX_READ_BYTES)

    def read(self, keys: object) -> Generator[tuple[str, int, str | bytes]]:
        """The session id, the ``seq`` and the JSON of each of ``keys``, the rows of a query, in their order.

        The JSON is empty for an event that is larger than `MAX_EVENT_BYTES` or is nothing OpenClaw writes.
        """
        for session_id, seq in _keys.validate_python(keys):
            if self.left <= 0:
                return
            payload = self._json(session_id, seq)
            self.left -= len(payload)
            yield session_id, seq, payload

    def _json(self, session_id: str, seq: int) -> str | bytes:
        found = self.db.execute(
            "SELECT CASE WHEN octet_length(event_json) <= ? THEN event_json END, "
            "CASE WHEN octet_length(event_zstd) <= ? THEN event_zstd END "
            "FROM transcript_events WHERE session_id = ? AND seq = ? LIMIT 1",
            (MAX_EVENT_BYTES, MAX_EVENT_BYTES, session_id, seq),
        )
        try:
            plain, compressed = _event.validate_python(object_call(found.fetchone))
            if plain is not None or compressed is None:
                return plain or ""
            payload = zstd.ZstdDecompressor().decompress(compressed, max_length=MAX_EVENT_BYTES + 1)
        except ValidationError, zstd.ZstdError:
            return ""
        return payload if len(payload) <= MAX_EVENT_BYTES else ""


@dataclass(frozen=True, slots=True)
class TranscriptSource:
    """One agent database in its open folder; valid only inside :func:`open_transcript`."""

    hint: TranscriptHint
    database: GuestDatabase

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection]:
        """A short-lived connection that reads one state of the tables a transcript is in."""
        with self.database.connect(tables=_TABLES) as db:
            yield db

    def read(
        self, queries: Sequence[TranscriptQuery], *, limit: int = PAGE_SIZE
    ) -> tuple[tuple[TranscriptRow, ...], ...]:
        """One page for each query over one short-lived read-only connection, each with its own progress deadline.

        A row whose reply is silent is on its page without the reply.

        Once the events took `MAX_READ_BYTES` the page ends early, and the queries after it get none. So only an empty
        page says that a transcript has nothing after the cursor.
        """
        pages: list[tuple[TranscriptRow, ...]] = []
        with self.connect() as db:
            events = StoredEvents(db)
            for query in queries:
                if events.left <= 0:
                    break
                db.set_progress_handler(_deadline_handler(2), 1000)
                keys = db.execute(_EVENTS_AFTER, (query.session_key, json.dumps(query.after), limit)).fetchall()
                rows = [(guest, seq, _reply(event)) for guest, seq, event in events.read(keys)]
                pages.append(
                    tuple(
                        TranscriptRow(guest, seq, None if reply is None or reply.silent else reply)
                        for guest, seq, reply in rows
                    )
                )
        return tuple(pages)

    def terminal(self, session_key: str, run_id: str) -> TranscriptReply | None:
        """The final reply of a run among the newest events of the session, as many as `MAX_READ_BYTES` has room for."""
        with self.connect() as db:
            db.set_progress_handler(_deadline_handler(2), 1000)
            keys = db.execute(_NEWEST_EVENTS, (session_key,)).fetchall()
            replies = [_reply(payload) for _, _, payload in StoredEvents(db).read(keys)]
        matching = [reply for reply in replies if reply is not None and reply.run_id == run_id]
        # Codex also records interim assistant messages with stopReason=stop.
        candidates = [reply for reply in matching if reply.run_terminal] or matching
        if len(candidates) > 1:
            raise ReplyMediaError("ambiguous_terminal_media")
        return candidates[0] if candidates else None

    def goals(self, session_keys: Sequence[str]) -> dict[str, GoalRead]:
        """The goal of every session in ``session_keys`` from its ``session_nodes`` entry, in one read-only snapshot.

        Each key gets its own outcome as a value: a :class:`SessionGoal`, ``None`` when there is nothing to read (no
        ``session_nodes`` table, no entry for the key, or an entry without a goal object), or a
        :class:`SessionGoalUnreadableError` for an entry or goal that is there but untrustworthy (oversized, ambiguous,
        malformed, no id or status, an unknown status) or a SQLite failure on that key alone; its code never carries
        guest text. One bad key never hides its siblings. Each key reads under its own progress deadline. A failure of
        the snapshot itself (open, the table check) propagates.
        """
        found: dict[str, GoalRead] = {}
        with self.connect() as db:
            db.set_progress_handler(_deadline_handler(2), 1000)
            has_entries = _has_session_nodes(db)
            for key in dict.fromkeys(session_keys):
                db.set_progress_handler(_deadline_handler(2), 1000)
                try:
                    found[key] = _goal_of(_goal_rows(db, key) if has_entries else [])
                except SessionGoalUnreadableError as unreadable:
                    found[key] = unreadable
                except ValidationError:
                    found[key] = SessionGoalUnreadableError("malformed_entry")
                except sqlite3.Error:
                    found[key] = SessionGoalUnreadableError("read_failed")
        return found


@contextmanager
def open_transcript(root: Path) -> Generator[TranscriptSource]:
    with open_guest_database(root, _DATABASE) as database:
        main, wal = database.stat(), database.stat("-wal")
        if main is None:
            raise FileNotFoundError(_DATABASE)
        yield TranscriptSource(TranscriptHint(_stamp(main), None if wal is None else _stamp(wal)), database)


def read_session_goals(agent_dir: Path, session_keys: Sequence[str]) -> dict[str, GoalRead]:
    """The goal of every session in one guest's agent database; blocking, so call it off the event loop.

    A database that cannot be opened or read, a missing file included, leaves every key unreadable
    (``database_unreadable``): unlike a guest read for evidence, a missing database never means no goal.
    """
    try:
        with open_transcript(agent_dir) as source:
            return source.goals(session_keys)
    except OSError, sqlite3.Error:
        return {key: SessionGoalUnreadableError("database_unreadable") for key in session_keys}


def _has_session_nodes(db: sqlite3.Connection) -> bool:
    found = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_nodes'")
    return object_call(found.fetchone) is not None


def _goal_rows(db: sqlite3.Connection, session_key: str) -> list[tuple[str | None]]:
    return _cells.validate_python(
        db.execute(
            "SELECT CASE WHEN octet_length(entry_json) <= ? THEN entry_json END FROM session_nodes "
            "WHERE session_key = ? LIMIT 2",
            (MAX_EVENT_BYTES, session_key),
        ).fetchall()
    )


def _goal_of(rows: list[tuple[str | None]]) -> SessionGoal | None:
    if not rows:
        return None
    if len(rows) > 1:
        raise SessionGoalUnreadableError("ambiguous_entry")
    (entry,) = rows[0]
    if entry is None:
        raise SessionGoalUnreadableError("oversized_entry")
    try:
        goal = _GoalEntry.model_validate_json(entry).goal
    except ValidationError:
        raise SessionGoalUnreadableError("malformed_entry") from None
    if goal is None:
        return None
    return SessionGoal(
        goal.id, goal.status, goal.updated_at, goal.continuation_turns, goal.tokens_used, goal.last_status_note
    )


def _reply(payload: str | bytes) -> TranscriptReply | None:
    """The finished reply that this event records, or ``None``."""
    try:
        event = _Envelope.model_validate_json(payload)
    except ValidationError:
        return None
    message = event.message
    if (
        event.type != "message"
        or message.role != "assistant"
        or message.stop_reason not in ("stop", "end_turn")
        or message.mirror.fallback_notice
    ):
        return None
    content = message.content
    blocks = [] if isinstance(content, str) else [part for part in content if part.type == "text"]
    text = content if isinstance(content, str) else "\n".join(part.text for part in blocks)
    run_id = message.run.run_id
    # When a helper of the agent finishes, OpenClaw wakes the agent in an ``announce:`` run, and it hides the reply when
    # the result was for the agent alone. It hides the result of an automation too, but that one is for the user.
    private = message.hidden and run_id.startswith("announce:")
    # A comment on the way does not count: OpenClaw hides it together with a silent answer.
    answer = "".join(part.text for part in blocks if part.is_answer) or text
    return TranscriptReply(
        event.id,
        engine_run_id(run_id),
        text,
        run_terminal=message.run.run_terminal,
        silent=private or answer.strip().upper() == _SILENT_REPLY,
    )


def recover_media(root: Path, text: str, strict: bool = False) -> ReplyMedia:
    text = _WRAPPED_MEDIA.sub(lambda m: m["quoted"] or m["starred"] or m["barred"] or m[0], text)
    attachments: list[ChatAttachment] = []
    pending = False
    for match in _MEDIA.finditer(text):
        raw = match.group(1).strip().strip("\"'")
        if strict and not raw.startswith("/home/node/custom-state/workspace/"):
            raise ReplyMediaError("foreign_media_path")
        relative = raw.removeprefix("/home/node/custom-state/")
        try:
            ref = ChatAttachment(path=relative, name=PurePosixPath(relative).name)
            if PurePosixPath(ref.path).parts[0] not in ("media", "workspace"):
                if strict:
                    raise ReplyMediaError("foreign_media_path")
                continue
            with open_guest_file(root, ref.path):
                pass
        except FileNotFoundError:
            if strict:
                raise ReplyMediaError("missing_media_file") from None
            pending = True
            continue
        except ValidationError, OSError:
            if strict:
                raise ReplyMediaError("invalid_media_file") from None
            continue
        if strict and ref not in attachments and len(attachments) == 10:
            raise ReplyMediaError("too_many_media_files")
        if ref not in attachments and len(attachments) < 10:
            attachments.append(ref)
    return ReplyMedia(_MEDIA.sub("", text).strip(), tuple(attachments), pending)
