"""OpenClaw 2026.12.1 SQLite adapter: read the live WAL, never replay guest work."""

import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Generator, Sequence
from compression import zstd
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import ClassVar, override

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, TypeAdapter, ValidationError

from app.records.chat_attachment import ChatAttachment
from app.services.openclaw_run_ids import engine_run_id

PAGE_SIZE = 100
MAX_EVENT_BYTES = 2 * 1024 * 1024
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
_rows = TypeAdapter(list[tuple[str, int, str | None, bytes | None]])
_cells = TypeAdapter(list[tuple[str | None]])
_DATABASE = PurePosixPath("agents/main/agent/openclaw-agent.sqlite")
_WAL = PurePosixPath("agents/main/agent/openclaw-agent.sqlite-wal")


class _TextBlock(BaseModel):
    type: str
    text: str = ""


class _Run(BaseModel):
    run_id: str = Field(alias="runId", min_length=1, max_length=512)
    run_terminal: StrictBool = Field(default=False, alias="runTerminal")


class DeliveryMirror(BaseModel):
    """The mark OpenClaw puts on an assistant row that it wrote itself."""

    kind: JsonValue = None

    @property
    def fallback_notice(self) -> bool:
        """The row "Model switched from ...", recorded after a fallback model's answer under that answer's run id."""
        return self.kind == "model-fallback"


class _Message(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(populate_by_name=True)
    role: str
    content: str | list[_TextBlock]
    stop_reason: str | None = Field(default=None, alias="stopReason")
    run: _Run = Field(alias="__openclaw")
    mirror: DeliveryMirror = Field(default_factory=DeliveryMirror, alias="openclawDeliveryMirror")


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


class _Goal(BaseModel):
    id: str = Field(min_length=1, max_length=512)
    status: GoalStatus
    updated_at: JsonValue = Field(default=None, alias="updatedAt")
    continuation_turns: StrictInt = Field(default=0, alias="continuationTurns")
    tokens_used: StrictInt = Field(default=0, alias="tokensUsed")
    last_status_note: str | None = Field(default=None, alias="lastStatusNote")


class _GoalEntry(BaseModel):
    goal: _Goal | None = None


@dataclass(frozen=True, slots=True)
class TranscriptReply:
    id: str
    run_id: str
    """The engine message id when the reply belongs to an attempt of a native turn, else the guest's own run id."""
    text: str
    run_terminal: bool = False


@dataclass(frozen=True, slots=True)
class TranscriptRow:
    session_id: str
    seq: int
    event: TranscriptReply | None


@dataclass(frozen=True, slots=True)
class ReplyMedia:
    text: str
    attachments: tuple[ChatAttachment, ...]
    pending: bool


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
    updated_at: JsonValue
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


@contextmanager
def _open_contained(root: Path, relative: PurePosixPath) -> Generator[int]:
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        for part in relative.parts[:-1]:
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Expected a regular guest file")
        yield fd


@dataclass(frozen=True, slots=True)
class FileStamp:
    device: int
    inode: int
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class TranscriptHint:
    """Change hint for one agent database: the open descriptors of the main file and its ``-wal``."""

    database: FileStamp
    wal: FileStamp | None


@dataclass(frozen=True, slots=True)
class TranscriptQuery:
    session_key: str
    after: dict[str, int]


def _stamp(fd: int) -> FileStamp:
    info = os.fstat(fd)
    return FileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _deadline_handler(seconds: float) -> Callable[[], int]:
    deadline = time.monotonic() + seconds
    return lambda: int(time.monotonic() >= deadline)


@dataclass(frozen=True, slots=True)
class TranscriptSource:
    """Contained descriptors for one agent database; valid only inside :func:`open_transcript`."""

    hint: TranscriptHint
    uri: str

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection]:
        """The one way the engine opens a guest database to read it: short-lived, no writes, schema not trusted.

        ``query_only`` refuses every write; ``trusted_schema=OFF`` keeps SQL functions that the guest's own schema
        (views, triggers, generated columns, CHECK constraints) calls from running unless SQLite marks them safe.
        """
        with closing(sqlite3.connect(self.uri, uri=True, timeout=1)) as db:
            _ = db.execute("PRAGMA query_only=ON")
            _ = db.execute("PRAGMA trusted_schema=OFF")
            yield db

    def read(
        self, queries: Sequence[TranscriptQuery], *, limit: int = PAGE_SIZE
    ) -> tuple[tuple[TranscriptRow, ...], ...]:
        """Run every query over one short-lived read-only connection, each with its own progress deadline."""
        pages: list[tuple[TranscriptRow, ...]] = []
        with self.connect() as db:
            for query in queries:
                db.set_progress_handler(_deadline_handler(2), 1000)
                # SQLite keeps the written order of a CROSS JOIN, so the planner cannot go back to scanning all events.
                rows = _rows.validate_python(
                    db.execute(
                        "SELECT e.session_id, e.seq, CASE WHEN length(e.event_json) <= ? THEN e.event_json END, "
                        "CASE WHEN length(e.event_zstd) <= ? THEN e.event_zstd END FROM session_windows w "
                        "CROSS JOIN transcript_events e ON e.session_id = w.session_id "
                        "WHERE w.session_key = ? "
                        "AND e.seq > COALESCE((SELECT value FROM json_each(?) WHERE key = w.session_id), 0) "
                        "ORDER BY e.seq, e.session_id LIMIT ?",
                        (MAX_EVENT_BYTES, MAX_EVENT_BYTES, query.session_key, json.dumps(query.after), limit),
                    ).fetchall()
                )
                pages.append(_decode(rows))
        return tuple(pages)

    def terminal(self, session_key: str, run_id: str) -> TranscriptReply | None:
        with self.connect() as db:
            db.set_progress_handler(_deadline_handler(2), 1000)
            rows = _rows.validate_python(
                db.execute(
                    "SELECT e.session_id, e.seq, CASE WHEN length(e.event_json) <= ? THEN e.event_json END, "
                    "CASE WHEN length(e.event_zstd) <= ? THEN e.event_zstd END FROM session_windows w "
                    "CROSS JOIN transcript_events e ON e.session_id = w.session_id "
                    "WHERE w.session_key = ? ORDER BY e.seq DESC LIMIT 1000",
                    (MAX_EVENT_BYTES, MAX_EVENT_BYTES, session_key),
                ).fetchall()
            )
        matching = [row.event for row in _decode(rows) if row.event is not None and row.event.run_id == run_id]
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
        the snapshot itself (open, ``BEGIN``, the table check) propagates.
        """
        found: dict[str, GoalRead] = {}
        with self.connect() as db:
            _ = db.execute("BEGIN")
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
    with ExitStack() as stack:
        database = stack.enter_context(_open_contained(root, _DATABASE))
        try:
            wal: int | None = stack.enter_context(_open_contained(root, _WAL))
        except FileNotFoundError:
            wal = None
        hint = TranscriptHint(_stamp(database), None if wal is None else _stamp(wal))
        uri = (
            f"file:/proc/self/fd/{database}?mode=ro"
            if Path("/proc/self/fd").is_dir()
            else f"{(root / _DATABASE).as_uri()}?mode=ro"
        )
        yield TranscriptSource(hint, uri)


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
    return bool(
        _cells.validate_python(
            db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'session_nodes'").fetchall()
        )
    )


def _goal_rows(db: sqlite3.Connection, session_key: str) -> list[tuple[str | None]]:
    return _cells.validate_python(
        db.execute(
            "SELECT CASE WHEN length(entry_json) <= ? THEN entry_json END FROM session_nodes "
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


def _decode(rows: list[tuple[str, int, str | None, bytes | None]]) -> tuple[TranscriptRow, ...]:
    replies: list[TranscriptRow] = []
    for physical, seq, plain, compressed in rows:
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
            if len(payload) > MAX_EVENT_BYTES:
                payload = b""
            event = _Envelope.model_validate_json(payload)
        except ValidationError, zstd.ZstdError:
            replies.append(TranscriptRow(str(physical), int(seq), None))
            continue
        message = event.message
        if (
            event.type != "message"
            or message.role != "assistant"
            or message.stop_reason not in ("stop", "end_turn")
            or message.mirror.fallback_notice
        ):
            replies.append(TranscriptRow(str(physical), int(seq), None))
            continue
        content = message.content
        text = content if isinstance(content, str) else "\n".join(part.text for part in content if part.type == "text")
        run_id = engine_run_id(message.run.run_id)
        reply = TranscriptReply(event.id, run_id, text, run_terminal=message.run.run_terminal)
        replies.append(TranscriptRow(str(physical), int(seq), reply))
    return tuple(replies)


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
            with _open_contained(root, PurePosixPath(ref.path)):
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
