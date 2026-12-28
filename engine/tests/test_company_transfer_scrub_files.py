"""What the scrub of a transferred agent does beside its databases: its files and its old logins."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.services import company_transfer_credentials as credentials
from app.services.guest_secret_copies import MARKER, SecretCopies
from guest_config_fakes import STATE_DATABASE, CallsInThisProcess, store_profiles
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


def scrub(root: Path, *, free: bool = False) -> str:
    """Scrub the folder of an agent whose company has one key and one server, and answer what the log says."""
    with captured_app_log() as log:
        credentials.scrub_credentials(
            root,
            free=free,
            source_tool_names=frozenset(COMPANY_SERVER),
            source_secrets=SecretCopies([KEY]),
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


def test_an_old_login_file_full_of_keys_hides_none_of_the_config(guest: Path) -> None:
    # Given a config with a key, and an old one with more keys than the engine looks for at once.
    write(guest / "openclaw.json", PROVIDER)
    write(guest / "openclaw.json.bak", {"env": {"vars": {f"KEY_{n}": make_key("uuid", 10 + n) for n in range(300)}}})
    write(guest / NOTES, f"It was {LOGIN}.".encode())
    # When the credentials are scrubbed.
    _ = scrub(guest)
    # Then that of the config is one of those that it does look for.
    assert (guest / NOTES).read_text() == f"It was {hidden(LOGIN)}."


@pytest.mark.parametrize("free", [True, False])
def test_what_goes_anyway_is_not_said_to_have_a_copy_left(guest: Path, free: bool) -> None:
    # Given a damaged archive among the logins of the user, which a free transfer removes.
    write(guest / "credentials/backup.gz", b"\x1f\x8b\x08\0 and no more")
    log = scrub(guest, free=free)
    assert ("credentials/backup.gz" in log) is not free
    assert (guest / "credentials").exists() is not free
