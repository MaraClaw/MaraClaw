"""The scrub of a transferred agent with its real child process. The other tests of it run in one process."""

import json
import os
import signal
import sqlite3
import tempfile
from collections.abc import Callable, Generator, Iterable
from compression import zstd
from contextlib import closing, nullcontext
from itertools import count, repeat
from multiprocessing import active_children
from pathlib import Path
from time import sleep
from typing import Any
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.services import company_transfer_credentials as credentials, guest_secret_sources
from app.services.guest_secret_copies import MARKER, SecretCopies
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.storage_runtime import guest_sqlite
from app.services.storage_runtime.guest_sqlite import _Connection, distrust_schema
from guest_config_fakes import STATE_DATABASE, memory_is_limited, store_profiles, write_schema
from host_disk_fakes import private_ledger
from im_token_cache_fakes import captured_app_log
from secret_copy_fakes import hidden, make_key

AGENT_DATABASE = "agents/main/agent/openclaw-agent.sqlite"
KEY = "sk-company-0123456789abcdef"
LOGIN = "state-login-0123456789abcdef"
OF_AGENT = "agent-login-0123456789abcdef"  # each is in one of the databases as a login, and in both as a copy
OF_SERVER = make_key("mistral")  # of one of the company's servers
ROWS = TypeAdapter(list[tuple[object, ...]])
SAID = [(f"message {n} {'with some words ' * 9}",) for n in range(2000)]


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Path]:
    """An agent with a login in each database, and with copies of both and of a company's key beside many messages."""
    root = tmp_path / str(uuid4())
    store_profiles(root, "xai:default", access=LOGIN)
    with closing(sqlite3.connect(root / STATE_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT NOT NULL)")
        _ = db.executemany("INSERT INTO messages(content) VALUES (?)", [*SAID, (f"use {KEY}, {LOGIN}, {OF_AGENT}",)])
        _ = db.execute("CREATE INDEX by_content ON messages(content)")
    (root / AGENT_DATABASE).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / AGENT_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE auth_profile_store(store_json TEXT)")
        store = json.dumps({"profiles": {"xai:default": {"access": OF_AGENT}}})
        _ = db.execute("INSERT INTO auth_profile_store VALUES (?)", (store,))
        _ = db.execute("CREATE TABLE notes(content TEXT)")
        _ = db.execute("INSERT INTO notes VALUES (?)", (f"it was {LOGIN}, {OF_AGENT}",))
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("STORAGE_LOCAL_ROOT", str(private_ledger(monkeypatch)))  # for the child, which sees no patch
    before = active_children()  # the document parser keeps one waiting for the next document
    yield root
    assert set(active_children()) <= set(before)
    assert [*tmp_path.glob("maraclaw-*"), *root.rglob(".mirror-*")] == []


def scrub(root: Path, *known: str, servers: Iterable[str] = ()) -> None:
    secrets = SecretCopies([KEY, *known])
    credentials.scrub_credentials(root, free=False, source_tool_names=frozenset(servers), source_secrets=secrets)


def rows(database: Path, query: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(database)) as db:
        return ROWS.validate_python(db.execute(query).fetchall())


def assert_is_clean(root: Path, *, with_index: bool | None) -> None:
    """Everything is there but the secrets, and the index unless ``with_index`` is False; None when either will do."""
    assert rows(root / STATE_DATABASE, "SELECT content FROM messages") == [
        *SAID,
        (f"use {MARKER}, {MARKER}, {MARKER}",),
    ]
    assert rows(root / STATE_DATABASE, "SELECT * FROM config_machine_state WHERE state_key LIKE 'auth%'") == []
    indexes = "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
    assert with_index is None or rows(root / STATE_DATABASE, indexes) == ([("by_content",)] if with_index else [])
    assert rows(root / AGENT_DATABASE, "SELECT content FROM notes") == [(f"it was {MARKER}, {MARKER}",)]
    assert rows(root / AGENT_DATABASE, "SELECT * FROM auth_profile_store") == []
    stored = b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())
    assert [place for place, secret in enumerate((KEY, LOGIN, OF_AGENT)) if secret.encode() in stored] == []


def test_the_engine_does_not_look_through_the_config_itself(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a server of the company with a key of its own, and one of the user with a copy of that and of another key.
    servers = {"crm": {"env": {"CRM_TOKEN": OF_SERVER}}, "mine": {"env": {"NOTE": f"it is {KEY}, {OF_SERVER}"}}}
    _ = (guest / "openclaw.json").write_text(json.dumps({"mcp": {"servers": servers}}))

    def refuse(*_arguments: object, **_options: object) -> None:
        raise AssertionError("the engine looked through it itself")

    # When the credentials are scrubbed.
    with monkeypatch.context() as patch:
        patch.setattr(SpelledSecrets, "masked", refuse)
        patch.setattr(guest_secret_sources, "_server_secrets", refuse)
        scrub(guest, servers={"crm"})
    # Then another process has read the one, and has taken both out of the other.
    assert json.loads((guest / "openclaw.json").read_text()) == {
        "mcp": {"servers": {"mine": {"env": {"NOTE": f"it is {hidden(KEY)}, {hidden(OF_SERVER)}"}}}}
    }


def test_a_healthy_pair_is_cleaned_in_another_process(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_arguments: object, **_options: object) -> None:
        raise AssertionError("the engine opened a database itself")

    monkeypatch.setattr(sqlite3, "connect", refuse)
    scrub(guest)
    monkeypatch.undo()

    assert_is_clean(guest, with_index=True)


@memory_is_limited
def test_memory_that_other_guests_take_does_not_cost_a_healthy_database_its_rows(guest: Path) -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        distrust_schema(db)  # which sets the limit for all of the process
        _ = db.execute("CREATE TABLE theirs(a)")
        for size in (1_000_000, 10_000):
            with pytest.raises(MemoryError):
                _ = db.executemany("INSERT INTO theirs VALUES (zeroblob(?))", repeat((size,)))

        scrub(guest)

    assert_is_clean(guest, with_index=True)


def clean_in_a_quarter_of_the_memory(*arguments: Any, **options: Any) -> None:
    """`_clean`, for which an old session of 64 MB is what one of 256 MB, the longest of OpenClaw, is without this."""
    with pytest.MonkeyPatch.context() as patch:
        for limit in ("_MEMORY", "_MEMORY_OF_A_CHILD"):
            patch.setattr(guest_sqlite, limit, getattr(guest_sqlite, limit) // 4)
        credentials._clean(*arguments, **options)


@memory_is_limited
@pytest.mark.parametrize("damaged", [True, False])
def test_two_of_the_longest_old_sessions_cost_a_database_none_of_them(
    guest: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool
) -> None:
    # Given two of the longest sessions that OpenClaw keeps one after the other, among short ones, and a key in one.
    texts = [os.urandom(100), os.urandom(64 * 1024**2), KEY.encode() + os.urandom(64 * 1024**2), os.urandom(100)]
    with closing(sqlite3.connect(guest / AGENT_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE session_transcript_archives(id INTEGER PRIMARY KEY, archive_blob BLOB) STRICT")
        _ = db.executemany(
            "INSERT INTO session_transcript_archives(archive_blob) VALUES (?)",
            [(zstd.compress(text),) for text in texts],
        )
        if damaged:
            write_schema(db, "notes", "CREATE nothing")
    before = (guest / AGENT_DATABASE).stat().st_ino
    monkeypatch.setattr(credentials, "_clean", clean_in_a_quarter_of_the_memory)

    scrub(guest)

    assert ((guest / AGENT_DATABASE).stat().st_ino == before) is not damaged
    kept = rows(guest / AGENT_DATABASE, "SELECT id, archive_blob FROM session_transcript_archives")
    assert [n for n, _ in kept] == [1, 2, 3, 4]
    clean = [zstd.decompress(blob) for _, blob in kept if isinstance(blob, bytes)]
    texts[2] = texts[2].replace(KEY.encode(), MARKER.ljust(len(KEY)).encode())
    assert [text == old for text, old in zip(clean, texts, strict=True)] == [True] * 4


def hang(*_arguments: object, **_options: object) -> None:
    sleep(600)


def hang_in_the_middle(agent_dir: Path, relative: str, *_arguments: object, **_options: object) -> None:
    """In a transaction that is on the disk in part, and beside a new file that was not put in its place."""
    _ = (agent_dir / relative).with_name(".mirror-0123456789abcdef").write_text("half", encoding="utf-8")
    with closing(sqlite3.connect(agent_dir / relative)) as db:
        _ = db.execute("PRAGMA cache_size=1")
        _ = db.execute("PRAGMA cache_spill=1")
        _ = db.execute("DELETE FROM messages" if relative == STATE_DATABASE else "DELETE FROM notes")
        sleep(600)


@pytest.fixture
def soon(monkeypatch: pytest.MonkeyPatch) -> None:
    """The time of a call that hangs is up in a second. The others have theirs, so that no slow host ends one."""
    call = IsolatedCalls.call

    def impatient[**P, T](
        self: IsolatedCalls, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        return call(self, 1 if function in {hang, hang_in_the_middle} else seconds, function, *args, **kwargs)

    monkeypatch.setattr(IsolatedCalls, "call", impatient)


@pytest.mark.usefixtures("soon")
@pytest.mark.parametrize(("step", "does"), [("_clean", hang), ("_clean", hang_in_the_middle), ("_login_secrets", hang)])
def test_a_database_that_hangs_once_keeps_its_rows(
    guest: Path, monkeypatch: pytest.MonkeyPatch, step: str, does: Callable[..., None]
) -> None:
    monkeypatch.setattr(credentials, step, does)

    with captured_app_log() as log:
        # Nobody can tell what the logins were when it is in them that it hangs.
        scrub(guest, *([LOGIN, OF_AGENT] if step == "_login_secrets" else []))

    assert_is_clean(guest, with_index=False)
    assert "ERROR" not in "".join(log)
    assert "its time was up" in "".join(log)
    assert [place for place, secret in enumerate((KEY, LOGIN, OF_AGENT)) if secret in "".join(log)] == []


@pytest.mark.usefixtures("soon")
def test_a_database_that_hangs_twice_is_removed(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "_clean", hang_in_the_middle)
    monkeypatch.setattr(credentials, "rebuild_bare", hang)

    with captured_app_log() as log:
        scrub(guest)

    assert list((guest / "state").iterdir()) == []
    assert list((guest / AGENT_DATABASE).parent.iterdir()) == []
    assert "".join(log).count("it cost two processes") == 2


SEEN = count(1)  # the statements that `clean_until_killed` waits for, in the process that the calls share


def clean_until_killed(*arguments: Any, **options: Any) -> None:
    """`_clean`, but its process dies after one of the statements, as when the host has no memory left."""
    start, last = os.environ["LAST_STATEMENT"].split()
    execute = _Connection.execute

    def counted(self: _Connection, sql: str, *parameters: Any) -> sqlite3.Cursor:
        cursor = execute(self, sql, *parameters)
        if sql.startswith(start) and next(SEEN) == int(last):
            os.kill(os.getpid(), signal.SIGKILL)
        return cursor

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_Connection, "execute", counted)
        credentials._clean(*arguments, **options)


class EngineIsGoneError(BaseException):
    pass


def end_the_engine(*_arguments: object) -> None:
    raise EngineIsGoneError


@pytest.mark.parametrize("engine_too", [False, True])
@pytest.mark.parametrize("statement", ["UPDATE 1", "DELETE 1", "VACUUM 2", "VACUUM 3"])
def test_a_process_that_dies_on_the_way_leaves_no_secret_that_nobody_knows(
    guest: Path, monkeypatch: pytest.MonkeyPatch, statement: str, engine_too: bool
) -> None:
    # The statements are in the first pass over the state database, then in the agent's, then in the state's again.
    monkeypatch.setenv("LAST_STATEMENT", statement)
    with monkeypatch.context() as patch, captured_app_log() as log:
        patch.setattr(credentials, "_clean", clean_until_killed)
        if engine_too:
            patch.setattr(credentials._Databases, "_got_stuck", end_the_engine)
        with pytest.raises(EngineIsGoneError) if engine_too else nullcontext():
            scrub(guest)

    if engine_too:
        scrub(guest)
    else:
        assert "its process ended with -9" in "".join(log)
    assert_is_clean(
        guest, with_index=True if engine_too else None
    )  # not every one of them has the state's written anew


def test_a_state_database_that_goes_is_there_until_the_agents_is_clean(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a state database that costs both processes in the first pass over it, and a kill in the next step.
    call = IsolatedCalls.call

    def ending[**P, T](
        self: IsolatedCalls, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if function in (credentials._clean, credentials.rebuild_bare):
            if AGENT_DATABASE in args:
                end_the_engine()
            raise LostCallError("its time was up")
        return call(self, seconds, function, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(IsolatedCalls, "call", ending)
        with pytest.raises(EngineIsGoneError):
            scrub(guest)

    # When there is another attempt.
    scrub(guest)

    # Then it knows the login that only the state database told.
    assert_is_clean(guest, with_index=True)
