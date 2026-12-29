"""Pinned transcript storage contract, without a guest or model invocation."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from resource import RUSAGE_SELF, getrusage

import pytest

from app.services import openclaw_transcript
from app.services.isolated_calls import IsolatedCalls
from app.services.openclaw_transcript import TranscriptQuery, TranscriptRow, open_transcript

NATIVE = "6f1d3a3e-8c0b-4a55-9a53-0d6f3c1b7e42"
ANOTHER = "0b8a1c7e-52d4-4f0e-9a6b-3e7d5c2a9f10"


def transcript(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE session_windows (session_id TEXT, session_key TEXT)")
    db.execute(
        "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB, "
        "message_role TEXT, created_at INTEGER)"
    )
    return db


def append(
    db: sqlite3.Connection,
    session: str,
    seq: int,
    *,
    run: str = "tool:background:ok",
    text: str = "Finished\nMEDIA:/home/node/custom-state/media/result.jpg",
    event_id: str | None = None,
    run_terminal: bool = False,
    mirror: dict[str, str] | None = None,
    display: object = None,
    content: list[dict[str, object]] | None = None,
) -> None:
    event = {
        "type": "message",
        "id": event_id or f"event-{session}-{seq}",
        "timestamp": "2026-11-06T16:47:58.695Z",
        "message": {
            "role": "assistant",
            "stopReason": "stop",
            "content": content or [{"type": "text", "text": text}],
            "__openclaw": {"runId": run, **({"runTerminal": True} if run_terminal else {})},
            **({"openclawDeliveryMirror": mirror} if mirror is not None else {}),
            **({"display": display} if display is not None else {}),
        },
    }
    db.execute(
        "INSERT INTO transcript_events VALUES (?, ?, ?, NULL, 'assistant', ?)",
        (session, seq, json.dumps(event), seq),
    )
    db.commit()


@pytest.mark.parametrize(
    ("markers", "expected_seq"),
    [
        pytest.param((False, True), 2, id="interim-then-final"),
        pytest.param((True, False), 1, id="marked-reply-not-newest"),
        pytest.param((True, True), None, id="conflicting-final-markers"),
        pytest.param((False, False), None, id="ambiguous-legacy"),
        pytest.param((False,), 1, id="unique-legacy"),
    ],
)
def test_terminal_lookup_uses_explicit_run_owner(
    tmp_path: Path, markers: tuple[bool, ...], expected_seq: int | None
) -> None:
    from app.services.openclaw_transcript import ReplyMediaError, open_transcript

    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        for seq, marked in enumerate(markers, 1):
            append(
                db,
                "s",
                seq,
                run="native-run",
                text=f"MEDIA:/home/node/custom-state/workspace/result-{seq}.pdf",
                run_terminal=marked,
            )

        with open_transcript(tmp_path) as source:
            if expected_seq is None:
                with pytest.raises(ReplyMediaError, match="ambiguous_terminal_media"):
                    source.terminal("key", "native-run")
            else:
                reply = source.terminal("key", "native-run")
                assert reply is not None
                assert reply.text == f"MEDIA:/home/node/custom-state/workspace/result-{expected_seq}.pdf"


@pytest.mark.parametrize(
    ("run", "found"),
    [
        pytest.param(f"{NATIVE}:2", True, id="attempt-2"),
        pytest.param(f"{NATIVE}:3", True, id="attempt-3"),
        pytest.param(f"{NATIVE}:4", False, id="past-the-last-attempt"),
        pytest.param(f"{ANOTHER}:2", False, id="attempt-of-another-message"),
    ],
)
def test_terminal_lookup_finds_the_reply_of_a_retried_attempt(tmp_path: Path, run: str, found: bool) -> None:
    from app.services.openclaw_transcript import open_transcript

    # Given a reply the guest recorded under the run id of a retried attempt.
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=run, text="MEDIA:/home/node/custom-state/workspace/result.pdf")

        # When the engine asks for the terminal reply of the message.
        with open_transcript(tmp_path) as source:
            reply = source.terminal("key", NATIVE)

    # Then it finds the attempt's reply and no other message's.
    assert (reply is not None) == found
    assert reply is None or reply.run_id == NATIVE


def test_terminal_lookup_is_ambiguous_when_two_attempts_of_a_turn_replied(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import ReplyMediaError, open_transcript

    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=NATIVE)
        append(db, "s", 2, run=f"{NATIVE}:2")

        with open_transcript(tmp_path) as source, pytest.raises(ReplyMediaError, match="ambiguous_terminal_media"):
            source.terminal("key", NATIVE)


def test_a_model_fallback_notice_is_not_a_reply_of_its_run(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import TranscriptQuery, open_transcript

    # Given the answer of a fallback model and the notice OpenClaw records after it under the same run id.
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=NATIVE, text="The answer")
        notice = "Model switched from custom/a to vllm/b (overloaded)."
        append(db, "s", 2, run=NATIVE, text=notice, mirror={"kind": "model-fallback", "runId": NATIVE})

        # When the engine reads the run's terminal reply and the page the delayed replies come from.
        with open_transcript(tmp_path) as source:
            reply = source.terminal("key", NATIVE)
            ((answer, skipped),) = source.read([TranscriptQuery("key", {})])

    # Then only the answer is a reply, and the notice still moves the cursor.
    assert reply is not None
    assert reply.text == "The answer"
    assert answer.event == reply
    assert (skipped.seq, skipped.event) == (2, None)


PRIVATE_WAKE = "announce:v1:agent:main:subagent:03ccf9f6-06de-4b99-b1a3-e09b65274c76:6f0f4f0e"
SETTLE_WAKE = "announce:requester-settle:main:49045763-1b96-40c2-a7e5-11173bf7eb5d"


@pytest.mark.parametrize(
    ("run", "text", "display", "posted"),
    [
        pytest.param(PRIVATE_WAKE, "NO_REPLY", None, False, id="silent"),
        pytest.param(PRIVATE_WAKE, "\n no_reply \n", None, False, id="silent-in-any-case"),
        pytest.param(ANOTHER, "NO_REPLY", False, False, id="silent-automation"),
        pytest.param(PRIVATE_WAKE, "Reviewed the helper's result", False, False, id="private-note"),
        pytest.param(PRIVATE_WAKE, "The report is ready", None, True, id="answer-after-a-helper"),
        pytest.param(SETTLE_WAKE, "The report is ready", None, True, id="answer-after-a-yield"),
        pytest.param(ANOTHER, "Today's report", False, True, id="automation-result"),
        pytest.param(ANOTHER, "A reply of NO_REPLY stays silent", None, True, id="text-about-the-token"),
        pytest.param(ANOTHER, "The report is ready", "yes", True, id="unknown-display"),
    ],
)
def test_a_page_leaves_out_what_openclaw_shows_to_nobody(
    tmp_path: Path, run: str, text: str, display: object, posted: bool
) -> None:
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=run, text=text, display=display)

        with open_transcript(tmp_path) as source:
            ((row,),) = source.read([TranscriptQuery("key", {})])

    # The row is there either way, so the cursor moves past it.
    assert row.seq == 1
    assert (row.event.text if row.event is not None else None) == (text if posted else None)


def signed(text: str, signature: object) -> dict[str, object]:
    return {"type": "text", "text": text, "textSignature": signature}


COMMENTARY = signed("Running it now.", '{"v":1,"id":"msg_1","phase":"commentary"}')


@pytest.mark.parametrize(
    ("answer", "posted"),
    [
        pytest.param(signed("NO_REPLY", '{"v":1,"id":"msg_2","phase":"final_answer"}'), None, id="silent-answer"),
        pytest.param(
            signed("It is ready", '{"v":1,"id":"msg_2","phase":"final_answer"}'),
            "Running it now.\nIt is ready",
            id="answer",
        ),
        pytest.param(signed("NO_REPLY", "msg_2"), "Running it now.\nNO_REPLY", id="no-answer-is-named"),
        pytest.param(signed("NO_REPLY", {"phase": "final_answer"}), "Running it now.\nNO_REPLY", id="odd-signature"),
    ],
)
def test_a_comment_does_not_give_a_silent_answer_a_voice(
    tmp_path: Path, answer: dict[str, object], posted: str | None
) -> None:
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=ANOTHER, content=[COMMENTARY, answer])

        with open_transcript(tmp_path) as source:
            ((row,),) = source.read([TranscriptQuery("key", {})])

    assert (row.event.text if row.event is not None else None) == posted


def test_terminal_lookup_knows_the_final_reply_of_a_silent_turn(tmp_path: Path) -> None:
    # Given two interim replies of a turn before its marked, silent end.
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=NATIVE, text="Looking")
        append(db, "s", 2, run=NATIVE, text="Still looking")
        append(db, "s", 3, run=NATIVE, text="NO_REPLY", run_terminal=True)

        # When the engine looks for the reply that names the turn's files.
        with open_transcript(tmp_path) as source:
            reply = source.terminal("key", NATIVE)

    # Then it is the marked one, not an ambiguity between the two others.
    assert reply is not None
    assert reply.text == "NO_REPLY"


def test_delayed_reply_reader_sees_live_wal_and_pages_all_physical_sessions(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import TranscriptQuery, open_transcript

    path = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
    db = transcript(path)
    try:
        db.executemany("INSERT INTO session_windows VALUES (?, ?)", [("old", "key"), ("new", "key"), ("x", "other")])
        append(db, "old", 1)
        append(db, "new", 1)
        append(db, "x", 1)

        def page(after: dict[str, int], *, limit: int = 100) -> tuple[TranscriptRow, ...]:
            with open_transcript(tmp_path) as source:
                return source.read((TranscriptQuery("key", after),), limit=limit)[0]

        first = page({}, limit=1)
        cursor = {row.session_id: row.seq for row in first}
        second = page(cursor, limit=1)

        assert [row.event.id for row in first + second if row.event is not None] == ["event-new-1", "event-old-1"]
        cursor.update({row.session_id: row.seq for row in second})
        assert page(cursor, limit=1) == ()
        assert first[0].event is not None
        assert first[0].event.run_id == "tool:background:ok"
        assert "MEDIA:/home/node/custom-state/media/result.jpg" in first[0].event.text
        append(db, "new", 2)
        assert [row.session_id for row in page(cursor)] == ["new"]
    finally:
        db.close()


def test_source_reads_every_query_with_its_own_key_and_cursor(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import TranscriptQuery, open_transcript

    db = transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")
    try:
        db.executemany("INSERT INTO session_windows VALUES (?, ?)", [("a", "key-a"), ("b", "key-b")])
        for session in ("a", "b"):
            append(db, session, 1)
            append(db, session, 2)
        with open_transcript(tmp_path) as source:
            pages = source.read((TranscriptQuery("key-a", {}), TranscriptQuery("key-b", {"b": 1})))
        assert [[(row.session_id, row.seq) for row in page] for page in pages] == [[("a", 1), ("a", 2)], [("b", 2)]]
    finally:
        db.close()


def test_a_page_ends_early_at_large_events_and_the_next_one_goes_on_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page of the largest events would take two hundred megabytes."""
    monkeypatch.setattr(openclaw_transcript, "MAX_READ_BYTES", 5_000)
    pages: list[list[int]] = []
    cursor: dict[str, int] = {}
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        for seq in range(1, 8):
            append(db, "s", seq, text="x" * 2_000)
        with open_transcript(tmp_path) as source:
            while page := source.read((TranscriptQuery("key", cursor),))[0]:
                pages.append([row.seq for row in page])
                cursor = {"s": page[-1].seq}

    assert pages == [[1, 2, 3], [4, 5, 6], [7]]


def test_a_read_without_room_for_every_query_answers_the_first_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(openclaw_transcript, "MAX_READ_BYTES", 1)
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.executemany("INSERT INTO session_windows VALUES (?, ?)", [("a", "key-a"), ("b", "key-b"), ("c", "key-c")])
        append(db, "b", 1)
        append(db, "c", 1)
        with open_transcript(tmp_path) as source:
            pages = source.read([TranscriptQuery(key, {}) for key in ("key-a", "key-b", "key-c")])

    assert [[row.session_id for row in page] for page in pages] == [[], ["b"]]


def test_the_newest_events_answer_a_terminal_lookup_without_room_for_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(openclaw_transcript, "MAX_READ_BYTES", 1)
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=NATIVE, text="Older")
        append(db, "s", 2, run=NATIVE, text="Newest")
        with open_transcript(tmp_path) as source:
            reply = source.terminal("key", NATIVE)

    assert reply is not None
    assert reply.text == "Newest"


def test_rows_unlike_any_of_openclaw_never_fail_the_page(tmp_path: Path) -> None:
    """A failure that is not one of SQLite would end the sweep over every other agent as well."""
    rows: list[tuple[object, object, object, object]] = [
        ("s", 1, b"\xff\xfe", None),
        ("s", 2, 7, 7),
        ("s", 3, None, "text"),
        ("s", 4, None, None),
        ("s", 5, json.dumps({"padding": "x" * 5_000_000}), None),
        ("s", "six", "{}", None),
        ("s", b"7", "{}", None),
        ("s", 7.5, "{}", None),
        (b"s", 8, "{}", None),
        ("s" * 5_000, 8, "{}", None),
    ]
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.executemany("INSERT INTO session_windows VALUES (?, 'key')", [("s",), (b"s",), ("s" * 5_000,), (None,)])
        db.executemany("INSERT INTO transcript_events VALUES (?, ?, ?, ?, 'assistant', 0)", rows)
        append(db, "s", 9)
        with open_transcript(tmp_path) as source:
            (page,) = source.read((TranscriptQuery("key", {}),))
            reply = source.terminal("key", "tool:background:ok")

    assert [(row.seq, row.event is None) for row in page] == [
        (1, True),
        (2, True),
        (3, True),
        (4, True),
        (5, True),
        (9, False),
    ]
    assert reply == page[-1].event


def _memory_of_a_page(root: Path) -> int:
    """How many bytes a page adds to the most that this process has taken so far."""
    before = getrusage(RUSAGE_SELF).ru_maxrss
    with open_transcript(root) as source:
        ((row,),) = source.read((TranscriptQuery("key", {}),))
    assert row.event is None
    return (getrusage(RUSAGE_SELF).ru_maxrss - before) * (1 if sys.platform == "darwin" else 1024)


def test_a_guest_cannot_have_one_event_take_hundreds_of_times_its_size(tmp_path: Path) -> None:
    """A million blocks that are none would give a million errors."""
    message = {"role": "assistant", "stopReason": "stop", "content": [0] * 1_000_000, "__openclaw": {"runId": "run"}}
    event = json.dumps({"type": "message", "id": "event", "message": message}, separators=(",", ":"))
    with closing(transcript(tmp_path / "agents/main/agent/openclaw-agent.sqlite")) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        db.execute("INSERT INTO transcript_events VALUES ('s', 1, ?, NULL, 'assistant', 0)", (event,))
        db.commit()
        with IsolatedCalls() as calls:
            taken = calls.call(60, _memory_of_a_page, tmp_path)

    assert taken < 100 * len(event)


def test_a_transcript_in_another_encoding_reads_the_same(tmp_path: Path) -> None:
    path = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        _ = db.execute("PRAGMA encoding = 'UTF-16le'")
        _ = db.execute("CREATE TABLE first(x)")
    with closing(transcript(path)) as db:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1, run=NATIVE, text="Đã xong \N{PARTY POPPER}")
        with open_transcript(tmp_path) as source:
            reply = source.terminal("key", NATIVE)

    assert reply is not None
    assert reply.text == "Đã xong \N{PARTY POPPER}"


def test_hint_moves_on_a_wal_only_commit_and_is_stable_when_idle(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import open_transcript

    path = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
    db = transcript(path)
    try:
        db.execute("INSERT INTO session_windows VALUES ('s', 'key')")
        append(db, "s", 1)
        with open_transcript(tmp_path) as source:
            before, size = source.hint, path.stat().st_size
        with open_transcript(tmp_path) as source:
            assert source.hint == before
        append(db, "s", 2)
        with open_transcript(tmp_path) as source:
            after = source.hint
        assert path.stat().st_size == size
        assert before.wal is not None
        assert after.database == before.database
        assert after.wal != before.wal
    finally:
        db.close()


def test_hint_has_no_wal_stamp_once_the_wal_is_gone(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import open_transcript

    path = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE marker (id INTEGER)")
    with open_transcript(tmp_path) as source:
        assert source.hint.wal is None


@pytest.mark.parametrize("link", ["database", "directory"])
def test_source_refuses_symlinked_database_and_parent(tmp_path: Path, link: str) -> None:
    from app.services.openclaw_transcript import open_transcript

    outside = tmp_path / "outside"
    transcript(outside / "agents/main/agent/openclaw-agent.sqlite").close()
    root = tmp_path / "root"
    if link == "database":
        (root / "agents/main/agent").mkdir(parents=True)
        (root / "agents/main/agent/openclaw-agent.sqlite").symlink_to(
            outside / "agents/main/agent/openclaw-agent.sqlite"
        )
    else:
        root.mkdir()
        (root / "agents").symlink_to(outside / "agents")
    with pytest.raises(OSError), open_transcript(root):
        pass


@pytest.mark.parametrize("reference", ["/etc/passwd", "../secret", "https://foreign/image.jpg", "media/../secret"])
def test_delayed_media_rejects_uncontained_references(tmp_path: Path, reference: str) -> None:
    from app.services.openclaw_transcript import recover_media

    result = recover_media(tmp_path, f"Answer\nMEDIA:{reference}")

    assert result.text == "Answer"
    assert result.attachments == ()
    assert not result.pending


@pytest.mark.parametrize("line", ["**{}**", "*{}*", "__{}__", "_{}_", "`{}`", "``{}``", "  **{}** "])
def test_a_media_line_wrapped_in_markdown_is_the_file(tmp_path: Path, line: str) -> None:
    """OpenClaw 2026.12.18 reads a line that is only one emphasised or code-quoted MEDIA directive as the directive."""
    from app.services.openclaw_transcript import recover_media

    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "my_first report.pdf").write_bytes(b"pdf")
    marker = line.format("MEDIA:/home/node/custom-state/workspace/my_first report.pdf")

    result = recover_media(tmp_path, f"Ready.\n{marker}\nAnything else?", strict=True)

    assert [ref.path for ref in result.attachments] == ["workspace/my_first report.pdf"]
    assert result.text.split() == ["Ready.", "Anything", "else?"]


@pytest.mark.parametrize(
    "text",
    [
        "Write **MEDIA:/home/node/custom-state/workspace/a.pdf** on its own line.",
        "**MEDIA:/home/node/custom-state/workspace/a.pdf** and **b.pdf**",
        "**MEDIA:/home/node/custom-state/workspace/a.pdf*",
        "**MEDIA:/home/node/custom-state/workspace/a.pdf **",
        "```md\n**MEDIA:/home/node/custom-state/workspace/a.pdf**\n```",
        "~~~\n`MEDIA:/home/node/custom-state/workspace/a.pdf`",
    ],
)
def test_a_wrapped_media_example_stays_text(tmp_path: Path, text: str) -> None:
    from app.services.openclaw_transcript import recover_media

    result = recover_media(tmp_path, text, strict=True)
    assert (result.text, result.attachments, result.pending) == (text, (), False)


def test_media_refuses_symlinks_and_nonregular_files(tmp_path: Path) -> None:
    from app.services.openclaw_transcript import recover_media

    media = tmp_path / "media"
    media.mkdir()
    (tmp_path / "secret").write_bytes(b"secret")
    (media / "link").symlink_to(tmp_path / "secret")
    (media / "directory").mkdir()
    result = recover_media(tmp_path, "MEDIA:media/link\nMEDIA:media/directory")
    assert result.attachments == ()
    assert not result.pending
