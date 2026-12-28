"""What the scrub of a transferred agent does beside its databases: its files, its old logins, and what is elsewhere."""

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.services import company_transfer_credentials as credentials, guest_secret_texts
from app.services.guest_database_rebuild import seconds_for
from app.services.guest_secret_copies import MARKER, SecretCopies
from app.services.isolated_calls import IsolatedCalls, LostCallError
from guest_config_fakes import STATE_DATABASE, CallsInThisProcess, store_profiles, stored_profiles
from host_disk_fakes import private_ledger
from im_token_cache_fakes import captured_app_log
from secret_copy_fakes import files_with, hidden, make_key

KEY: Final = make_key("uuid")  # of the company
PASSWORD: Final = make_key("password")[:7]  # of one of its servers
LOGIN: Final = make_key("uuid", 1)  # which only a file of the guest tells
COMPANY_SERVER: Final = {"pool": {"command": "pool", "env": {"DB_PASSWORD": PASSWORD}}}
NOTES: Final = "workspace/notes.md"
PROFILE: Final = {"profiles": {"openai:default": {"type": "api_key", "provider": "openai", "key": LOGIN}}}
PROVIDER: Final = {"models": {"providers": {"openai": {"baseUrl": "https://api.example.com/v1", "apiKey": LOGIN}}}}
OLD_LOGINS: Final[dict[str, object]] = {
    "agents/main/agent/auth-profiles.json": PROFILE,
    "agents/main/agent/auth-profiles.json.migrated-1": PROFILE,
    "credentials/oauth.json": {"openai": {"access": make_key("uuid", 2), "refresh": LOGIN, "expires": 1}},
    "credentials/oauth.json.migrated-1": {"openai": {"access": LOGIN}},
    "openclaw.json.bak": PROVIDER,
    "openclaw.json.bak.1": {"mcp": {"servers": {"pool": {"headers": {"Authorization": f"Bearer {LOGIN}"}}}}},
    "openclaw.json.pre-2026.12.6-release-0123.convergence": {"env": {"vars": {"OPENAI_API_KEY": LOGIN}}},
}
ROWS: Final = TypeAdapter(list[tuple[str]])


@pytest.fixture(autouse=True)
def in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "IsolatedCalls", CallsInThisProcess)
    _ = private_ledger(monkeypatch)


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / str(uuid4())
    root.mkdir()
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    return root


def write(path: Path, content: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())


def say(root: Path, *texts: str) -> None:
    """Have these texts in a chat that OpenClaw keeps."""
    (root / STATE_DATABASE).parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(root / STATE_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, content TEXT)")
        _ = db.executemany("INSERT INTO messages(content) VALUES (?)", [(text,) for text in texts])


def said(root: Path) -> list[str]:
    with closing(sqlite3.connect(root / STATE_DATABASE)) as db:
        return [text for (text,) in ROWS.validate_python(db.execute("SELECT content FROM messages").fetchall())]


def files_in(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def scrub(
    root: Path, *, free: bool = False, elsewhere: Callable[[SecretCopies, IsolatedCalls], None] | None = None
) -> str:
    """Scrub the folder of an agent whose company has one key and one server, and answer what the log says."""
    with captured_app_log() as log:
        credentials.scrub_credentials(
            root,
            free=free,
            source_tool_names=frozenset(COMPANY_SERVER),
            source_secrets=SecretCopies([KEY]),
            elsewhere=elsewhere,
        )
    return "".join(log)


@pytest.mark.parametrize("free", [True, False])
def test_the_files_of_the_user_lose_a_key_in_every_way_to_write_it(guest: Path, free: bool) -> None:
    # Given a key of the company and the password of one of its servers in files of the user, beside a file without.
    write(guest / "openclaw.json", {"mcp": {"servers": COMPANY_SERVER}})
    for name, text in files_with(KEY, PASSWORD).items():
        write(guest / name, text)
    write(guest / "workspace/harmless.md", b"Nothing in here is a secret.\n")
    before = (guest / "workspace/harmless.md").stat()
    # When the credentials are scrubbed.
    _ = scrub(guest, free=free)
    # Then none of them has one, everything else is as it was, and the file without one was not written at all.
    clean = files_with(hidden(KEY), hidden(PASSWORD))
    assert {name: text for name, text in files_in(guest).items() if name in clean} == clean
    after = (guest / "workspace/harmless.md").stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_database_of_openclaw_is_no_file_of_the_user(guest: Path) -> None:
    # A marker takes less room than the letters that a file gets, and OpenClaw's search finds it as one word.
    store_profiles(guest, "xai:default", access=LOGIN)
    say(guest, f"use {KEY} or {LOGIN}")
    log = scrub(guest)
    assert said(guest) == [f"use {MARKER} or {MARKER}"]
    assert "copies of a secret in" not in log


@pytest.mark.parametrize("name", OLD_LOGINS)
def test_a_key_that_only_an_old_login_file_tells_is_known(guest: Path, name: str) -> None:
    # Given one that the guest has closed, also to the engine, and copies of the key in it.
    write(guest / name, OLD_LOGINS[name])
    (guest / name).chmod(0)
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    say(guest, f"it was {LOGIN}")
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then neither the file nor a copy is left.
    assert not (guest / name).exists()
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."
    assert said(guest) == [f"it was {MARKER}"]


@pytest.mark.parametrize(
    "what", ["no JSON", "a list", "too deep", "too long", "a link", "a dead link", "a folder", "a pipe"]
)
def test_an_old_login_file_that_tells_nothing_hides_no_other(
    guest: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    # Given one that nobody can read, or that leads to the login of somebody else, beside a healthy one.
    path, theirs = guest / "openclaw.json.bak", guest.parent / "theirs.json"
    secret = make_key("uuid", 3)
    document = {"env": {"vars": {"THEIR_API_KEY": secret}}}
    write(theirs, document)
    match what:
        case "no JSON":
            write(path, json.dumps(document).encode()[:-1])
        case "a list":
            write(path, [document])
        case "too deep":
            write(path, b"[" * 100_000)
        case "too long":
            monkeypatch.setattr(credentials, "_LONGEST_LOGIN", 1_000)
            write(path, {**document, "more": "x" * 1_000})
        case "a link":
            path.symlink_to(theirs)
        case "a dead link":
            path.symlink_to(guest / "nowhere")
        case "a folder":
            path.mkdir()
        case _:
            os.mkfifo(path)
    write(guest / "openclaw.json.last-good", PROVIDER)
    write(guest / NOTES, f"It was {LOGIN}, and theirs is {secret}.".encode())
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then both are gone, the healthy one was read, and what a link leads to is nobody's here.
    assert [name for name in files_in(guest) if name.startswith("openclaw.json")] == []
    assert not os.path.lexists(path)
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}, and theirs is {secret}."
    assert json.loads(theirs.read_text()) == document


@pytest.mark.parametrize("name", ["openclaw.json", *OLD_LOGINS])
def test_half_a_letter_ends_no_attempt(guest: Path, name: str) -> None:
    # Given a file with half a letter in every name and in every value, which JSON can have and no other text.
    half = "\ud800"
    fields = {
        f"API_KEY{half}": LOGIN + half,
        "TOKEN": LOGIN + half,
        "access": LOGIN + half,
        "NOTE": f"key={half}{LOGIN}",
    }
    server = {"env": fields, "headers": fields, "args": [*fields.values()], "url": f"https://crm.example.com/{half}"}
    model = {"apiKey": LOGIN + half, "baseUrl": f"https://{half}@llm.example.com", "headers": fields}
    write(
        guest / name,
        {
            "env": {**fields, "vars": fields},
            "models": {"providers": {f"mine{half}": model}},
            "mcp": {"servers": {**COMPANY_SERVER, half: server}},
            "profiles": fields,
        },
    )
    write(guest / NOTES, f"It is {KEY}.".encode())
    # When the credentials are scrubbed.
    _ = scrub(guest, free=True)
    # Then both the file and the key of the company are gone.
    assert not (guest / name).exists()
    assert (guest / NOTES).read_text() == f"It is {hidden(KEY)}."


def test_an_old_config_that_is_nested_deeply_tells_its_keys(guest: Path) -> None:
    # Given one with ten thousand lists in each other, which a program can read, and a key beside them.
    deep = f'"deep": {"[" * 10_000}{"]" * 10_000}'
    write(guest / "openclaw.json.bak", f'{{"env": {{{deep}, "OPENAI_API_KEY": "{LOGIN}"}}, {deep}}}'.encode())
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then the key is gone, and so is the file.
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."
    assert not (guest / "openclaw.json.bak").exists()


def test_an_old_login_file_with_many_names_is_read_once(guest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given one with many names, and one of which nothing but the length is there.
    write(guest / "openclaw.json.bak", PROVIDER)
    for n in range(300):
        os.link(guest / "openclaw.json.bak", guest / f"openclaw.json.{n}")
    with (guest / "openclaw.json.empty").open("wb") as empty:
        _ = empty.truncate(credentials._LONGEST_LOGIN)
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    limits: list[float] = []
    names: list[str] = []
    call, read = CallsInThisProcess.call, credentials.read_guest_file

    def timed[**P, T](
        self: CallsInThisProcess, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if function is credentials._file_secrets:
            limits.append(seconds)
        return call(self, seconds, function, *args, **kwargs)

    def counted(root: Path, relative: str, limit: int) -> bytes:
        names.append(relative)
        return read(root, relative, limit)

    monkeypatch.setattr(CallsInThisProcess, "call", timed)
    monkeypatch.setattr(credentials, "read_guest_file", counted)
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then it was read under one of them, no name gave the process more time, and none is left.
    assert len([name for name in names if name.startswith("openclaw.json.")]) == 2
    assert limits == [pytest.approx(credentials._READING * seconds_for(0), abs=0.1)]
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."
    assert [name for name in files_in(guest) if name.startswith("openclaw.json")] == []


def test_an_old_config_that_has_the_name_of_a_login_as_well_is_read_as_both(guest: Path) -> None:
    # Given an old config that has the key in a variable, which is no name for one, and has another name as well.
    write(guest / "credentials/oauth.json", {"env": {"vars": {"POOL": LOGIN}}})
    os.link(guest / "credentials/oauth.json", guest / "openclaw.json.bak")
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then the key is known.
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."


def test_an_old_login_file_full_of_keys_hides_none_of_the_config(guest: Path) -> None:
    # Given a config with a key, and an old one with more keys than the engine looks for at once.
    write(guest / "openclaw.json", PROVIDER)
    write(guest / "openclaw.json.bak", {"env": {"vars": {f"KEY_{n}": make_key("uuid", 10 + n) for n in range(300)}}})
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then that of the config is one of those that it does look for.
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."


@pytest.mark.parametrize("lost", [1, 2])
def test_a_config_that_costs_two_processes_goes(guest: Path, monkeypatch: pytest.MonkeyPatch, lost: int) -> None:
    # Given a config with a copy, in which the search for it costs one or two processes.
    mine = {"env": {"NOTE": KEY}}
    write(guest / "openclaw.json", {"mcp": {"servers": {**COMPANY_SERVER, "mine": mine}}})
    calls: list[int] = []
    call = CallsInThisProcess.call

    def dying[**P, T](
        self: CallsInThisProcess, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if function is guest_secret_texts._masked:
            calls.append(1)
            if len(calls) <= lost:
                raise LostCallError("its process ended with -9")
        return call(self, seconds, function, *args, **kwargs)

    monkeypatch.setattr(CallsInThisProcess, "call", dying)
    # When a paid transfer has its credentials scrubbed.
    log = scrub(guest)
    # Then it is clean, or gone, which the log says.
    config = guest / "openclaw.json"
    assert config.exists() is (lost == 1)
    assert ("removed openclaw.json" in log) is (lost == 2)
    if lost == 1:
        assert json.loads(config.read_text()) == {"mcp": {"servers": {"mine": {"env": {"NOTE": hidden(KEY)}}}}}


@pytest.mark.parametrize("lost", [1, 2])
@pytest.mark.parametrize(
    ("name", "said"), [("openclaw.json", "openclaw.json"), ("openclaw.json.bak", "the old logins")]
)
def test_a_file_with_logins_that_costs_two_processes_goes_unread(
    guest: Path, monkeypatch: pytest.MonkeyPatch, name: str, said: str, lost: int
) -> None:
    # Given a config and an old one, each with a key of its own. Reading one of them costs one or two processes.
    keys = {"openclaw.json": make_key("uuid", 3), "openclaw.json.bak": LOGIN}
    for file, key in keys.items():
        write(guest / file, {"env": {"vars": {"OPENAI_API_KEY": key}}})
    write(guest / NOTES, " ".join([KEY, *keys.values()]).encode())
    calls: list[int] = []
    call = CallsInThisProcess.call

    def dying[**P, T](
        self: CallsInThisProcess, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if function is credentials._file_secrets and f"'{name}'" in repr(args):
            calls.append(1)
            if len(calls) <= lost:
                raise LostCallError("its process ended with -9")
        return call(self, seconds, function, *args, **kwargs)

    monkeypatch.setattr(CallsInThisProcess, "call", dying)
    # When a paid transfer has its credentials scrubbed.
    log = scrub(guest)
    # Then the logins are gone from both, and only what nobody could read twice is not known. The log says so.
    assert json.loads((guest / "openclaw.json").read_text()) == {}
    assert not (guest / "openclaw.json.bak").exists()
    unknown = {keys[name]} if lost == 2 else set[str]()
    left = [key if key in unknown else hidden(key) for key in (KEY, *keys.values())]
    assert (guest / NOTES).read_text() == " ".join(left)
    assert log.count(f"lost the process for {said} of guest") == lost


@pytest.mark.parametrize("step", ["elsewhere", "files", "database"])
def test_an_attempt_after_a_failure_still_knows_what_an_old_login_file_tells(
    guest: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given an attempt that ends in one of its steps.
    write(guest / "agents/main/agent/auth-profiles.json", PROFILE)
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    say(guest, f"it was {LOGIN}")

    def fail(*_arguments: object, **_options: object) -> None:
        raise OSError("the disk is full")

    with monkeypatch.context() as patch:
        if step == "files":
            patch.setattr(credentials, "clean_folder", fail)
        if step == "database":
            patch.setattr(credentials, "_clean", fail)
        with pytest.raises(OSError, match="the disk is full"):
            _ = scrub(guest, elsewhere=fail if step == "elsewhere" else None)
    # When there is another one.
    _ = scrub(guest)
    # Then no copy is left, and neither is the file.
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."
    assert said(guest) == [f"it was {MARKER}"]
    assert not (guest / "agents/main/agent/auth-profiles.json").exists()


@pytest.mark.parametrize("step", ["elsewhere", "files"])
def test_nothing_that_tells_a_secret_goes_before_the_copies_of_it(
    guest: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Given secrets in the config, in a login, in an old login file and from the company, and copies of them.
    write(guest / "openclaw.json", {"mcp": {"servers": COMPANY_SERVER}})
    store_profiles(guest, "xai:default", access=LOGIN)
    old = make_key("uuid", 2)
    write(guest / "credentials/oauth.json", {"openai": {"refresh": old}})
    write(guest / NOTES, f"{KEY} {LOGIN} {old} password: {PASSWORD}".encode())
    before = files_in(guest)
    known: list[set[str]] = []

    def fail(*_arguments: object, **_options: object) -> None:
        raise OSError("the disk is full")

    def look(copies: SecretCopies, _calls: IsolatedCalls) -> None:
        known.append(set(copies))
        if step == "elsewhere":
            fail()

    # When what is elsewhere, or a file of the user, cannot be cleaned.
    with monkeypatch.context() as patch:
        if step == "files":
            patch.setattr(credentials, "clean_folder", fail)
        with pytest.raises(OSError, match="the disk is full"):
            _ = scrub(guest, elsewhere=look)
    # Then the one who cleans elsewhere was told every secret, and all is still there for the next attempt.
    assert known == [{KEY, LOGIN, old, PASSWORD}]
    assert stored_profiles(guest)["xai:default"]["access"] == LOGIN
    assert {name: text for name, text in files_in(guest).items() if name in before} == before
    _ = scrub(guest, elsewhere=lambda copies, _calls: known.append(set(copies)))
    assert known[1] == known[0]
    assert (guest / NOTES).read_text() == f"{hidden(KEY)} {hidden(LOGIN)} {hidden(old)} password: {hidden(PASSWORD)}"


def test_the_config_that_stays_has_no_copy_of_a_key(guest: Path) -> None:
    # Given a server of the user that has the same key and the same password as one of the company.
    def mine(key: str, password: str) -> dict[str, object]:
        return {
            "url": "https://mine.example/mcp",
            "headers": {"Authorization": f"Bearer {key}", "X-Note": "Ghi chú"},
            "env": {"DB_PASSWORD": password, "TZ": "Asia/Ho_Chi_Minh"},
        }

    servers = {**COMPANY_SERVER, "mine": mine(KEY, PASSWORD)}
    write(guest / "openclaw.json", {"gateway": {"port": 1}, "mcp": {"servers": servers}})
    # When a paid transfer has its credentials scrubbed.
    _ = scrub(guest)
    # Then only the letters of those two are others.
    assert json.loads((guest / "openclaw.json").read_text()) == {
        "gateway": {"port": 1},
        "mcp": {"servers": {"mine": mine(hidden(KEY), hidden(PASSWORD))}},
    }


@pytest.mark.parametrize("free", [True, False])
def test_what_goes_anyway_is_not_said_to_have_a_copy_left(guest: Path, free: bool) -> None:
    # Given a damaged archive among the logins of the user, which a free transfer removes.
    write(guest / "credentials/backup.gz", b"\x1f\x8b\x08\0 and no more")
    log = scrub(guest, free=free)
    assert ("credentials/backup.gz" in log) is not free
    assert (guest / "credentials").exists() is not free
