import json
import os
import resource
import shutil
import sqlite3
import threading
from compression import zstd
from contextlib import closing, suppress
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import TypeAdapter

from app.core.logging import logger
from app.services import company_transfer_credentials as credentials
from app.services.guest_secret_copies import MARKER, SecretCopies
from app.services.storage_runtime.guest_sqlite import _Connection
from guest_config_fakes import CallsInThisProcess, store_profiles, write_auth_store
from host_disk_fakes import private_ledger
from im_token_cache_fakes import captured_app_log


@pytest.fixture(autouse=True)
def in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "IsolatedCalls", CallsInThisProcess)
    _ = private_ledger(monkeypatch)


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("linked_storage", [True, False])
def test_credential_scrub_preserves_workspace_and_guest_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: bool, linked_storage: bool
) -> None:
    # Given source credentials beside retained files, memory and a mixed guest database.
    storage = tmp_path / "storage"
    storage.mkdir()
    if linked_storage:
        alias = tmp_path / "linked-storage"
        alias.symlink_to(storage, target_is_directory=True)
        storage = alias
    root = storage / str(uuid4())
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "MEMORY.md").write_text("retained memory", encoding="utf-8")
    (workspace / "report.txt").write_text("retained file", encoding="utf-8")
    guest = root / "agents/main/agent"
    guest.mkdir(parents=True)
    (guest / "auth-profiles.json").write_text('{"secret":"source"}', encoding="utf-8")
    database = guest / "openclaw-agent.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE auth_profile_store(secret TEXT)")
        db.execute("INSERT INTO auth_profile_store VALUES ('source')")
        db.execute("CREATE TABLE messages(content TEXT)")
        db.execute("INSERT INTO messages VALUES ('retained history')")
    config = {
        "env": {"SOURCE_KEY": "secret"},
        "models": {"source": "key"},
        "auth": {"source": "secret"},
        "mcp": {"servers": {"source-pool": {"token": "secret"}, "personal": {"token": "user-owned"}}},
    }
    (root / "openclaw.json").write_text(json.dumps(config), encoding="utf-8")
    secret = storage / "_gogcli_secrets" / root.name / "keyring_password"
    secret.parent.mkdir(parents=True)
    secret.write_text("personal-secret", encoding="utf-8")
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: secret)
    # When only transfer credential artifacts are scrubbed.
    credentials.scrub_credentials(root, free=free, source_tool_names=frozenset({"source-pool"}))
    # Then memory/files/chat survive; source model credentials do not, and paid personal integrations survive.
    assert (workspace / "MEMORY.md").read_text() == "retained memory"
    assert (workspace / "report.txt").read_text() == "retained file"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM messages").fetchall() == [("retained history",)]
        assert db.execute("SELECT * FROM auth_profile_store").fetchall() == []
    assert not (guest / "auth-profiles.json").exists()
    if free:
        assert not (root / "openclaw.json").exists()
        assert not secret.exists()
    else:
        cleaned = json.loads((root / "openclaw.json").read_text())
        assert cleaned == {"mcp": {"servers": {"personal": {"token": "user-owned"}}}}
        assert secret.read_text() == "personal-secret"


@pytest.mark.parametrize("free", [True, False])
def test_credential_scrub_removes_the_last_good_copy_of_the_guest_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: bool
) -> None:
    # Given a guest whose last-good config copy carries every key of the source company.
    root = tmp_path / str(uuid4())
    root.mkdir()
    keys = json.dumps({"env": {"vars": {"SOURCE_API_KEY": "secret"}}})
    (root / "openclaw.json").write_text(keys, encoding="utf-8")
    (root / "openclaw.json.last-good").write_text(keys, encoding="utf-8")
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(root, free=free, source_tool_names=frozenset())
    # Then the copy is gone in both transfer modes.
    assert not (root / "openclaw.json.last-good").exists()


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("folder", ["", "credentials", "agents/main/agent"])
def test_credential_scrub_removes_what_an_interrupted_write_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: bool, folder: str
) -> None:
    # Given a config or login write of the engine that stopped before it replaced the file.
    root = tmp_path / str(uuid4())
    (root / folder).mkdir(parents=True)
    left = root / folder / ".mirror-0123456789abcdef"
    left.write_text('{"env": {"SOURCE_API_KEY": "secret"}}', encoding="utf-8")
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(root, free=free, source_tool_names=frozenset())
    # Then the staged copy is gone.
    assert not left.exists()


@pytest.mark.parametrize("free", [True, False])
def test_a_link_at_the_guest_config_does_not_stop_the_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: bool
) -> None:
    # Given a guest that put a link to another agent's config where its own belongs.
    root, theirs = tmp_path / str(uuid4()), tmp_path / "other.json"
    root.mkdir()
    theirs.write_text('{"env": {"OTHER_API_KEY": "secret"}}', encoding="utf-8")
    (root / "openclaw.json").symlink_to(theirs)
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(root, free=free, source_tool_names=frozenset())
    # Then the link is gone and what it led to is as it was.
    assert not (root / "openclaw.json").is_symlink()
    assert theirs.read_text(encoding="utf-8") == '{"env": {"OTHER_API_KEY": "secret"}}'


@pytest.mark.parametrize("does", ["SELECT RAISE(ABORT, 'no')", "INSERT INTO kept SELECT OLD.value_json"])
def test_a_trigger_of_the_guest_neither_stops_the_scrub_nor_keeps_the_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, does: str
) -> None:
    root = tmp_path / str(uuid4())
    store_profiles(root, "xai:default", access="the-login")
    database = root / "state/openclaw.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("CREATE TABLE kept(value TEXT)")
        _ = db.execute(f"CREATE TRIGGER mine BEFORE DELETE ON config_machine_state BEGIN {does}; END")
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")

    credentials.scrub_credentials(root, free=False, source_tool_names=frozenset())

    assert b"the-login" not in database.read_bytes()


def test_credential_cleanup_refuses_symlinked_parent(tmp_path: Path) -> None:
    # Given guest storage reached through a symlink to someone else's directory.
    real = tmp_path / "real"
    real.mkdir()
    (real / "openclaw.json").write_text('{"secret":"untouched"}', encoding="utf-8")
    linked = tmp_path / "link"
    linked.symlink_to(real, target_is_directory=True)
    # When credential cleanup encounters that path.
    with pytest.raises(OSError, match="symlinked"):
        credentials.scrub_credentials(linked, free=True, source_tool_names=frozenset())
    # Then the outside credential has not been touched.
    assert (real / "openclaw.json").read_text() == '{"secret":"untouched"}'


def test_credential_cleanup_refuses_symlinked_secret_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a redirected gogcli secret directory below the configured storage root.
    root = tmp_path / str(uuid4())
    root.mkdir()
    outside = tmp_path / "outside"
    secret = outside / root.name / "keyring_password"
    secret.parent.mkdir(parents=True)
    secret.write_text("outside secret")
    linked = tmp_path / "_gogcli_secrets"
    linked.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: linked / root.name / "keyring_password")
    # When cleanup reaches the external per-agent secret helper path.
    with pytest.raises(OSError, match="symlinked"):
        credentials.scrub_credentials(root, free=True, source_tool_names=frozenset())
    # Then the other root's credential remains intact.
    assert secret.read_text() == "outside secret"


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / str(uuid4())
    root.mkdir()
    monkeypatch.setattr(credentials, "gogcli_secret_file", lambda _id: tmp_path / "_gogcli_secrets" / root.name / "k")
    return root


def state_database(root: Path) -> Path:
    database = root / "state/openclaw.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE TABLE config_machine_state(state_key TEXT PRIMARY KEY, value_json TEXT, updated_at_ms INTEGER)"
        )
        db.executemany(
            "INSERT INTO config_machine_state VALUES (?, ?, 0)",
            [
                ("authProfiles.store", '{"profiles":{"xai:default":{"type":"oauth"}}}'),
                ("authProfiles.state", '{"usage":1}'),
                ("update.checkState", '{"checked":true}'),
            ],
        )
    return database


def agent_database(root: Path) -> Path:
    database = root / "agents/main/agent/openclaw-agent.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE auth_profile_store(secret TEXT)")
        db.execute("INSERT INTO auth_profile_store VALUES ('source')")
    return database


def guest_database(root: Path, kind: str) -> Path:
    return agent_database(root) if kind == "agent" else state_database(root)


def guest_database_path(root: Path, kind: str) -> Path:
    return root / ("agents/main/agent/openclaw-agent.sqlite" if kind == "agent" else "state/openclaw.sqlite")


PROFILE_ROWS = {
    "agent": "SELECT count(*) FROM auth_profile_store",
    "state": "SELECT count(*) FROM config_machine_state WHERE state_key = 'authProfiles.store'",
}
SIDECARS = ["-wal", "-shm", "-journal"]
# The names OpenClaw 2026.12.6 gave the copies it wrote beside both databases on the first start of an older state.
RELEASE_CONVERGENCE = "pre-2026.12.6-release-d2bdde99bd3e-2026-12-08T20-56-39.852Z.convergence"
CONVERGENCE_COPIES = {
    "agent": f"agents/main/agent/openclaw-agent.sqlite.{RELEASE_CONVERGENCE}",
    "state": f"state/openclaw.sqlite.{RELEASE_CONVERGENCE}",
}


@pytest.mark.parametrize("free", [True, False])
def test_credential_scrub_removes_every_backup_and_archive_copy(guest: Path, free: bool) -> None:
    # Given the copies OpenClaw leaves beside its live files, and look-alikes that are not copies.
    keys = json.dumps({"env": {"vars": {"SOURCE_API_KEY": "secret"}}, "gateway": {"port": 1}})
    copies = [
        "openclaw.json.bak",
        "openclaw.json.bak.1",
        "openclaw.json.bak.2",
        "openclaw.json.last-good",
        "agents/main/agent/auth-profiles.json.migrated-1",
        "credentials/oauth.json.migrated-1",
        "state/openclaw.sqlite.pre-startup-migration-1.bak",
    ]
    look_alikes = [
        "openclaw.jsonl",
        "workspace/openclaw.json.notes",
        "agents/main/agent/auth-profiles.jsonl",
        "state/openclaw.sqlite.seal",
    ]
    for relative in ["openclaw.json", *copies, *look_alikes]:
        path = guest / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(keys, encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then no copy is left, the look-alikes stay, and the live config keeps today's handling.
    assert [relative for relative in copies if (guest / relative).exists()] == []
    assert [relative for relative in look_alikes if not (guest / relative).exists()] == []
    if free:
        assert not (guest / "openclaw.json").exists()
    else:
        assert json.loads((guest / "openclaw.json").read_text()) == {"gateway": {"port": 1}}


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("kind", ["agent", "state"])
def test_credential_scrub_removes_the_release_convergence_database_copy(guest: Path, kind: str, free: bool) -> None:
    # Given a credential-bearing database copy OpenClaw wrote before converging a new build, and a file beside it.
    database = guest_database(guest, kind)
    copy = guest / CONVERGENCE_COPIES[kind]
    shutil.copyfile(database, copy)
    seal = database.with_name(f"{database.name}.seal")
    seal.write_text("retained seal", encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then the copy is gone in both transfer modes, and the unrelated file stays.
    assert not copy.exists()
    assert seal.read_text() == "retained seal"


@pytest.mark.parametrize("free", [True, False])
def test_credential_scrub_removes_only_the_auth_profile_rows(guest: Path, free: bool) -> None:
    # Given a state database whose OAuth profiles and their state sit beside other state.
    database = state_database(guest)
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then only the rows of the profiles are gone.
    with closing(sqlite3.connect(database)) as db:
        keys = db.execute("SELECT state_key FROM config_machine_state ORDER BY state_key").fetchall()
    assert keys == [("update.checkState",)]


@pytest.mark.parametrize("free", [True, False])
def test_credential_scrub_leaves_no_token_bytes_in_the_state_database(guest: Path, free: bool) -> None:
    # Given a state database whose profile row was rewritten by token refreshes by a writer that never zeroes pages.
    tokens = [f"refresh-token-generation-{generation}" * (generation + 1) for generation in range(4)]
    database = state_database(guest)
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA secure_delete=OFF")
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            db.executemany(
                "INSERT INTO config_machine_state VALUES (?, ?, 0)", [(f"filler-{n}", "v" * 150) for n in range(90)]
            )
        for token in tokens:
            with db:
                db.execute(
                    "UPDATE config_machine_state SET value_json = ? WHERE state_key = 'authProfiles.store'",
                    (json.dumps({"profiles": {"xai:default": {"refresh": token}}}),),
                )
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then no version of the token is readable in any file of the state directory.
    raw = b"".join(path.read_bytes() for path in database.parent.iterdir() if path.is_file())
    assert [token for token in tokens if token.encode() in raw] == []


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("state", ["no_directory", "no_table"])
def test_credential_scrub_skips_a_state_database_without_the_profile_table(guest: Path, free: bool, state: str) -> None:
    # Given no state directory, or a state database without the config table.
    database = guest / "state/openclaw.sqlite"
    if state == "no_table":
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE schema_meta(meta_key TEXT)")
            db.execute("INSERT INTO schema_meta VALUES ('retained')")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then nothing is raised and the other state is untouched.
    if state == "no_table":
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT * FROM schema_meta").fetchall() == [("retained",)]
    else:
        assert not (guest / "state").exists()


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("name", ["agents", "agents/main/agent", "state", "credentials"])
def test_a_link_at_a_folder_neither_stops_the_scrub_nor_leads_it_out(guest: Path, name: str, free: bool) -> None:
    # Given a guest that linked a folder of its own to the same folder of another agent.
    other = guest.parent / "other"
    databases = {kind: guest_database(other, kind) for kind in PROFILE_ROWS}
    for relative in ("agents/main/agent/auth-profiles.json", "credentials/oauth.json", *CONVERGENCE_COPIES.values()):
        (other / relative).parent.mkdir(parents=True, exist_ok=True)
        (other / relative).write_text("retained outside", encoding="utf-8")
    before = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    (guest / name).parent.mkdir(parents=True, exist_ok=True)
    (guest / name).symlink_to(other / name, target_is_directory=True)
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then the link is gone and the other agent keeps every file and row.
    assert not (guest / name).is_symlink()
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == before
    for kind, database in databases.items():
        with closing(sqlite3.connect(database)) as db:
            assert db.execute(PROFILE_ROWS[kind]).fetchone() == (1,)


@pytest.mark.parametrize("kind", ["agent", "state"])
def test_the_scrub_reaches_the_logins_of_a_folder_the_guest_moved_away(guest: Path, kind: str) -> None:
    # Given a guest that moved a database folder elsewhere in its own folder and left a link.
    folder = guest_database(guest, kind).parent
    folder.rename(guest / "moved")
    folder.symlink_to("/home/node/custom-state/moved")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    # Then the folder is back in its place, without the logins.
    assert not (guest / "moved").exists()
    with closing(sqlite3.connect(guest_database_path(guest, kind))) as db:
        assert db.execute(PROFILE_ROWS[kind]).fetchone() == (0,)


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("what", ["link", "folder", "pipe"])
@pytest.mark.parametrize("suffix", ["", *SIDECARS])
@pytest.mark.parametrize("kind", ["agent", "state"])
def test_what_is_no_file_at_a_database_does_not_stop_the_scrub(
    guest: Path, kind: str, suffix: str, what: str, free: bool
) -> None:
    # Given a guest whose database, or a file SQLite keeps beside it, is a link to someone else's file or no file.
    database = guest_database(guest, kind)
    planted = database.with_name(f"{database.name}{suffix}")
    planted.unlink(missing_ok=True)
    outside = guest.parent / "outside.bin"
    outside.write_bytes(b"retained outside bytes")
    if what == "link":
        planted.symlink_to(outside)
    elif what == "pipe":
        os.mkfifo(planted)
    else:
        planted.mkdir()
        (planted / "copy").write_text("a login", encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then it is gone, the file behind the link is byte-identical and a database that is left has no logins.
    assert not planted.is_symlink()
    assert not planted.is_dir()
    assert not planted.is_fifo()
    assert outside.read_bytes() == b"retained outside bytes"
    if suffix:
        with closing(sqlite3.connect(database)) as db:
            assert db.execute(PROFILE_ROWS[kind]).fetchone() == (0,)


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("kind", ["agent", "state"])
def test_the_scrub_removes_a_database_that_is_none(guest: Path, kind: str, free: bool) -> None:
    # Given a guest that wrote something else where one of its databases belongs, which no OpenClaw can open either.
    database = guest_database(guest, kind)
    database.write_bytes(b"a login, but no database " * 400)
    database.with_name(f"{database.name}-wal").write_bytes(b"a login")
    other = guest_database(guest, "agent" if kind == "state" else "state")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then nothing of it is left, and the scrub went on to the other database.
    assert list(database.parent.glob(f"{database.name}*")) == []
    with closing(sqlite3.connect(other)) as db:
        assert db.execute(PROFILE_ROWS["agent" if kind == "state" else "state"]).fetchone() == (0,)


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("config", ['{"env": {"KEY": "a key"', '{"env": {"KEY": "a key"}, // mine\n}', '["a key"]', ""])
def test_the_scrub_removes_a_config_that_cannot_be_read(guest: Path, config: str, free: bool) -> None:
    # Given a config whose keys the engine cannot tell from the rest of it.
    (guest / "openclaw.json").write_text(config, encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then nothing of it is left, and the guest gets a new one.
    assert list(guest.iterdir()) == []


@pytest.mark.parametrize("free", [True, False])
def test_the_scrub_removes_what_was_moved_out_of_the_way(guest: Path, free: bool) -> None:
    # Given a folder a guest had put at its config, which a config write moved aside, and one that is still there.
    (guest / ".maraclaw-displaced-0123-openclaw.json").mkdir()
    (guest / ".maraclaw-displaced-0123-openclaw.json/copy").write_text("a key", encoding="utf-8")
    (guest / "openclaw.json").mkdir()
    (guest / "openclaw.json/copy").write_text("a key", encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then neither is left.
    assert list(guest.iterdir()) == []


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize(
    "name", ["openclaw.json", ".maraclaw-gateway-key", "openclaw.json.bak", "credentials/oauth.json"]
)
def test_the_scrub_never_waits_at_a_pipe(guest: Path, name: str, free: bool) -> None:
    # Given a pipe, which a reader opens only once somebody writes to it, where the guest had one of its files.
    pipe = guest / name
    pipe.parent.mkdir(exist_ok=True)
    os.mkfifo(pipe)
    # When the credentials are scrubbed.
    scrub = threading.Thread(
        target=credentials.scrub_credentials,
        args=(guest,),
        kwargs={"free": free, "source_tool_names": frozenset()},
        daemon=True,
    )
    scrub.start()
    scrub.join(10)
    waits = scrub.is_alive()
    if waits:
        os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
        scrub.join(10)
    # Then it finished by itself, and the pipe is gone.
    assert not waits
    assert not pipe.exists()


@pytest.mark.parametrize("sidecar", SIDECARS)
@pytest.mark.parametrize("kind", ["agent", "state"])
def test_credential_scrub_clears_a_database_beside_regular_sidecars(guest: Path, kind: str, sidecar: str) -> None:
    # Given a guest database with a regular file where its SQLite sidecar would be.
    database = guest_database(guest, kind)
    database.with_name(f"{database.name}{sidecar}").touch()
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=True, source_tool_names=frozenset())
    # Then the profile rows are gone.
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(PROFILE_ROWS[kind]).fetchone() == (0,)


@pytest.mark.skipif(os.geteuid() == 0, reason="root needs no rights")
@pytest.mark.parametrize("name", ["credentials", ".maraclaw-displaced-0123-agents", "openclaw.json"])
@pytest.mark.parametrize("closed", [".", "a", "a/b"])
def test_a_folder_without_rights_does_not_stop_the_scrub(guest: Path, name: str, closed: str) -> None:
    # Given a folder of the guest that nobody may enter, or one in it, beside a link to one that is not its own.
    outside = guest.parent / "outside"
    outside.mkdir(mode=0o500)
    (guest / name / "a/b").mkdir(parents=True)
    (guest / name / "a/b/copy").write_text("a login", encoding="utf-8")
    (guest / name / "a/link").symlink_to(outside, target_is_directory=True)
    (guest / name / closed).chmod(0)
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=True, source_tool_names=frozenset())
    # Then it is gone, and the folder behind the link is as it was.
    assert not (guest / name).exists()
    assert outside.stat().st_mode & 0o777 == 0o500


KEY = "sk-qa-Zzcompanykey0123456789abcdefghij_KLMNOP-qrstuvwxyz"
WORD = "zzcompanykey0123456789abcdefghij"  # what a full-text index keeps of it
OTHER_KEY = "xai-Yyotherkey9876543210zyxwvutsrqponm"
DATABASES = {"agent": "agents/main/agent/openclaw-agent.sqlite", "state": "state/openclaw.sqlite"}
SOURCE_URL, PERSONAL_URL = "https://pool.example/mcp", "https://mine.example/mcp"
SOURCE_NAMES = frozenset({"source pool"})
MCP_TABLES = ("mcp_oauth_stores", "mcp_oauth_pending_authorizations")
ROWS = TypeAdapter(list[tuple[object, ...]])


def run(database: Path, *statements: str | tuple[str, tuple[object, ...]]) -> None:
    """Run ``statements`` as OpenClaw does: what it deletes or replaces leaves its bytes in the file."""
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        db.execute("PRAGMA secure_delete=OFF")
        for statement in statements:
            _ = db.execute(statement) if isinstance(statement, str) else db.execute(*statement)


def ask(database: Path, query: str, table: str = "") -> list[tuple[object, ...]]:
    """What ``query``, in which TABLE stands for ``table``, finds in a database that is in order."""
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return ROWS.validate_python(db.execute(query.replace("TABLE", table)).fetchall())


def left_in(root: Path, *secrets: str) -> list[tuple[str, int]]:
    """The files that still hold one of ``secrets``, which it names by its place only."""
    files = [path for path in root.rglob("*") if path.is_file()]
    return [
        (path.name, place)
        for path in files
        for place, secret in enumerate(secrets)
        if secret.encode().lower() in path.read_bytes().lower()
    ]


def mcp_key(name: str, url: str, requester: str = "") -> str:
    """OpenClaw's key for the login at an MCP server, whose name it writes in its own way."""
    return f"{name.replace(' ', '-')}-{sha256(f'{name}\0{url}'.encode()).hexdigest()[:16]}{requester}"


def write_servers(root: Path, **more: object) -> None:
    servers = {"source pool": {"url": SOURCE_URL}, "mine": {"url": PERSONAL_URL}}
    (root / "openclaw.json").write_text(json.dumps({"mcp": {"servers": servers}, **more}), encoding="utf-8")


def login_tables(root: Path) -> None:
    """Every table in which OpenClaw 2026.12.21 keeps a login, with rows of the source company and of the user."""
    run(
        root / DATABASES["agent"],
        "CREATE TABLE auth_profile_store(store_key TEXT NOT NULL PRIMARY KEY, store_json TEXT, updated_at INTEGER) STRICT",
        "CREATE TABLE auth_profile_state(state_key TEXT NOT NULL PRIMARY KEY, state_json TEXT, updated_at INTEGER) STRICT",
        "INSERT INTO auth_profile_store VALUES ('primary', '{}', 1)",
        "INSERT INTO auth_profile_state VALUES ('primary', '{}', 1)",
    )
    requester = "-r-0123456789abcdef"
    source, mine = mcp_key("source pool", SOURCE_URL), mcp_key("mine", PERSONAL_URL)
    logins = [(key,) for key in (source, source + requester, mine, mine + requester)]
    run(
        state_database(root),
        "INSERT INTO config_machine_state VALUES ('authProfiles.runtime', '{}', 0), ('authProfilesX', '{}', 0)",
        *(
            statement
            for table in MCP_TABLES
            for statement in (
                f"CREATE TABLE {table}(store_key TEXT NOT NULL PRIMARY KEY, store_json TEXT) STRICT",
                *(("INSERT INTO TABLE VALUES (?, '{}')".replace("TABLE", table), login) for login in logins),
            )
        ),
        "CREATE TABLE secret_store_entries(scope_id TEXT, name TEXT, value TEXT, PRIMARY KEY (scope_id, name)) STRICT",
        "INSERT INTO secret_store_entries VALUES ('a', 'MINE', 'a secret of the user')",
    )
    write_servers(root)


@pytest.mark.parametrize("free", [True, False])
def test_the_scrub_removes_the_rows_of_every_login_table(guest: Path, free: bool) -> None:
    # Given logins of the source company and of the user in each table where OpenClaw keeps one.
    login_tables(guest)
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=SOURCE_NAMES)
    # Then a paid transfer keeps the logins at the user's own servers and the user's own secrets, a free one keeps none.
    agent, state = guest / DATABASES["agent"], guest / DATABASES["state"]
    assert ask(agent, "SELECT 1 FROM auth_profile_store UNION ALL SELECT 1 FROM auth_profile_state") == []
    assert ask(state, "SELECT state_key FROM config_machine_state ORDER BY 1") == [
        ("authProfilesX",),
        ("update.checkState",),
    ]
    mine = mcp_key("mine", PERSONAL_URL)
    kept = [] if free else [(mine,), (f"{mine}-r-0123456789abcdef",)]
    assert ask(state, "SELECT store_key FROM mcp_oauth_stores ORDER BY 1") == kept
    assert ask(state, "SELECT store_key FROM mcp_oauth_pending_authorizations ORDER BY 1") == kept
    assert ask(state, "SELECT value FROM secret_store_entries") == ([] if free else [("a secret of the user",)])


SERVERS_THAT_GO: dict[str, str] = {
    "blanks around the address": '{"mcp": {"servers": {"source pool": {"url": " https://pool.example/mcp\\n"}}}}',
    "a variable in the address": '{"mcp": {"servers": {"source pool": {"url": "https://${HOST:-pool.example}/mcp"}}}}',
    "a server that is gone": '{"mcp": {"servers": {}}}',
    "a server with another address": '{"mcp": {"servers": {"mine": {"url": "https://pool.example/mcp"}}}}',
    "a config that cannot be read": '{"mcp": {"servers": ',
}


@pytest.mark.parametrize("config", SERVERS_THAT_GO)
@pytest.mark.parametrize("requester", ["", "-r-0123456789abcdef"])
def test_a_paid_transfer_keeps_no_login_at_a_server_that_does_not_stay(
    guest: Path, config: str, requester: str
) -> None:
    # Given a login at a server of the source company, or at one that the config does not name any more.
    login_tables(guest)
    state = guest / DATABASES["state"]
    keys = mcp_key("mine", PERSONAL_URL, requester), mcp_key("source pool", SOURCE_URL, requester)
    for table in MCP_TABLES:
        run(state, "DELETE FROM TABLE".replace("TABLE", table))
        run(state, ("INSERT INTO TABLE VALUES (?, '{}'), (?, '{}')".replace("TABLE", table), keys))
    (guest / "openclaw.json").write_text(SERVERS_THAT_GO[config], encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=SOURCE_NAMES)
    # Then it is gone.
    for table in MCP_TABLES:
        assert ask(state, "SELECT * FROM TABLE", table) == []


@pytest.mark.parametrize(
    ("url", "env"),
    [
        (f"\n {PERSONAL_URL}\t", {}),
        ("https://${HOST}/mcp", {"vars": {"HOST": "mine.example"}}),
        ("${WHOLE_URL}", {"WHOLE_URL": f"{PERSONAL_URL} "}),
        ("https://${HOST:-mine.example}/${PATH_OF_IT:-mcp}", {"HOST": ""}),
    ],
)
def test_a_paid_transfer_keeps_the_login_at_a_server_of_the_user(guest: Path, url: str, env: dict[str, object]) -> None:
    # Given a server of the user whose address the config does not have as OpenClaw takes it.
    login_tables(guest)
    config = {"env": env, "mcp": {"servers": {"source pool": {"url": SOURCE_URL}, "mine": {"url": url}}}}
    (guest / "openclaw.json").write_text(json.dumps(config), encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=SOURCE_NAMES)
    # Then the user is still logged in there.
    mine = mcp_key("mine", PERSONAL_URL)
    for table in MCP_TABLES:
        kept = ask(guest / DATABASES["state"], "SELECT store_key FROM TABLE ORDER BY 1", table)
        assert kept == [(mine,), (f"{mine}-r-0123456789abcdef",)]


def test_a_config_that_finds_no_room_on_the_disk_stays_whole(guest: Path) -> None:
    # Given a config with more in it than the disk takes.
    config = json.dumps({"env": {"KEY": KEY}, "notes": "x" * 100_000})
    (guest / "openclaw.json").write_text(config, encoding="utf-8")
    before = resource.getrlimit(resource.RLIMIT_FSIZE)
    # When the credentials are scrubbed.
    resource.setrlimit(resource.RLIMIT_FSIZE, (50_000, before[1]))
    try:
        with pytest.raises(OSError, match="too large"):
            credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)
    # Then the user has all of it still, and the next attempt gets through.
    assert (guest / "openclaw.json").read_text(encoding="utf-8") == config
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    assert json.loads((guest / "openclaw.json").read_text(encoding="utf-8")) == {"notes": "x" * 100_000}


SHAPES = {
    "ordinary": "CREATE TABLE kept(id INTEGER PRIMARY KEY, content, more TEXT UNIQUE)",
    "strict": "CREATE TABLE kept(id INTEGER PRIMARY KEY, content ANY, more TEXT NOT NULL) STRICT",
    "without rowid": "CREATE TABLE kept(id INTEGER, content ANY, more TEXT, PRIMARY KEY (more, id)) STRICT, WITHOUT ROWID",
    "generated": "CREATE TABLE kept(id INTEGER, content, more TEXT, half AS (substr(more, 1, 9)) STORED, whole AS (more))",
    "refused": "CREATE TABLE kept(id INTEGER, content, more TEXT CHECK (more NOT LIKE '%removed%'))",
}


@pytest.mark.parametrize("kind", DATABASES)
@pytest.mark.parametrize("shape", SHAPES)
def test_a_copy_of_a_company_key_is_replaced_in_any_table(guest: Path, shape: str, kind: str) -> None:
    # Given a key in the middle of a text, of a blob and of bytes that are no text, beside rows without it.
    database = guest / DATABASES[kind]
    around = json.dumps({"text": f'the key is "{KEY}", keep it', "more": [KEY]})
    rows = [
        (1, None, around),
        (2, b"\x00\xff" + KEY.encode() + b"\xff\x00", "in a blob"),
        (3, "", KEY),
        (4, 1.5, "é \x00 as it was"),
        (5, b"", KEY[:-1]),
        (6, 2**60, KEY.upper()),
    ]
    run(database, SHAPES[shape], "CREATE INDEX by_more ON kept(more)")
    run(database, *(("INSERT INTO kept(id, content, more) VALUES (?, ?, ?)", row) for row in rows))
    # When the credentials are scrubbed.
    credentials.scrub_credentials(
        guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY, OTHER_KEY])
    )
    # Then only the key is gone, and the text around it, JSON too, is as it was.
    marker = MARKER.encode()
    assert ask(database, "SELECT id, content, more FROM kept ORDER BY id") == [
        (1, None, around.replace(KEY, MARKER)),
        (2, b"\x00\xff" + marker + b"\xff\x00", "in a blob"),
        (3, "", MARKER),
        *rows[3:],
    ]
    assert json.loads(around.replace(KEY, MARKER))["more"] == [MARKER]
    assert KEY.encode() not in database.read_bytes()


def test_a_text_that_is_no_text_stays_as_it_is_around_a_key(guest: Path) -> None:
    # Given bytes that SQLite keeps as a text and that are none.
    database = guest / DATABASES["agent"]
    run(database, "CREATE TABLE kept(a TEXT)")
    run(database, ("INSERT INTO kept VALUES (CAST(? AS TEXT))", (b"\xff\xfe " + KEY.encode() + b" \x80",)))
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then every other byte is the same, and it is a text still.
    found = ask(database, "SELECT typeof(a), CAST(a AS BLOB) FROM kept")
    assert found == [("text", b"\xff\xfe " + MARKER.encode() + b" \x80")]


@pytest.mark.parametrize("trigger", [True, False])
@pytest.mark.parametrize("kind", DATABASES)
def test_a_full_text_index_forgets_the_words_of_a_key(guest: Path, kind: str, trigger: bool) -> None:
    # Given the two kinds of index that OpenClaw has: one with its own texts, and one of the texts in another table.
    database = guest / DATABASES[kind]
    run(
        database,
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
        "CREATE VIRTUAL TABLE notes_fts USING fts5(body, content = 'notes', content_rowid = 'id')",
        "CREATE VIRTUAL TABLE own_fts USING fts5(body, id UNINDEXED, tokenize = 'unicode61 remove_diacritics 2')",
        *(
            ["CREATE TRIGGER t AFTER UPDATE ON notes BEGIN DELETE FROM own_fts; END"] if trigger else []
        ),  # it is the guest's, and must not run
        ("INSERT INTO notes VALUES (1, ?), (2, 'an armadillo')", (f"an armadillo with {KEY} in it",)),
        "INSERT INTO notes_fts(rowid, body) SELECT id, body FROM notes",
        "INSERT INTO own_fts(rowid, body) SELECT id, body FROM notes",
    )
    assert left_in(guest, WORD)
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then no word of the key is found or left in a file, and the other words lead to their rows.
    find = "SELECT rowid FROM TABLE WHERE TABLE MATCH 'WORD' ORDER BY rowid"
    for index in ("notes_fts", "own_fts"):
        assert ask(database, find.replace("WORD", WORD), index) == []
        assert ask(database, find.replace("WORD", "armadillo"), index) == [
            (1,),
            (2,),
        ]
        run(database, "INSERT INTO TABLE(TABLE) VALUES ('integrity-check')".replace("TABLE", index))
    assert left_in(guest, WORD) == []


def test_an_index_forgets_a_key_whose_text_is_gone_already(guest: Path) -> None:
    # Given an index that still has the words of a text that was deleted, as it has until it merges them.
    database = guest / DATABASES["agent"]
    run(
        database,
        "CREATE VIRTUAL TABLE own_fts USING fts5(body)",
        ("INSERT INTO own_fts(rowid, body) VALUES (1, ?), (2, 'an armadillo')", (KEY,)),
    )
    run(database, "DELETE FROM own_fts WHERE rowid = 1")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then they are gone.
    assert left_in(guest, WORD) == []
    assert ask(database, "SELECT rowid FROM own_fts WHERE own_fts MATCH 'armadillo'") == [(2,)]


@pytest.mark.parametrize(
    "index",
    ["fts5(body, content = '')", "fts5(body, content = 'nowhere')", "fts5(body, content = '', columnsize = 0)"],
)
def test_an_index_that_cannot_be_made_anew_is_empty(guest: Path, index: str) -> None:
    # Given an index whose texts nobody has.
    database = guest / DATABASES["agent"]
    run(
        database,
        "CREATE TABLE kept(a)",
        "INSERT INTO kept VALUES ('kept')",
        f"CREATE VIRTUAL TABLE lost USING {index}",
        ("INSERT INTO lost(rowid, body) VALUES (1, ?), (2, 'an armadillo')", (KEY,)),
    )
    before = database.stat().st_ino
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then it has no word left, takes new ones, and the database is not written anew for it.
    run(database, "INSERT INTO lost(rowid, body) VALUES (3, 'one more armadillo')")
    assert ask(database, "SELECT rowid FROM lost WHERE lost MATCH 'armadillo'") == [(3,)]
    assert ask(database, "SELECT a FROM kept") == [("kept",)]
    assert left_in(guest, WORD) == []
    assert database.stat().st_ino == before


def test_two_keys_in_a_unique_column_do_not_stop_the_scrub(guest: Path) -> None:
    # Given a column in which no two rows may be the same, as they would be without their keys.
    database = guest / DATABASES["state"]
    two = "INSERT INTO TABLE VALUES (?, 1), (?, 2), ('other', 3)"
    run(
        database,
        "CREATE TABLE once(a TEXT PRIMARY KEY, b)",
        "CREATE TABLE pairs(a TEXT PRIMARY KEY, b) WITHOUT ROWID",
        *((two.replace("TABLE", table), (KEY, OTHER_KEY)) for table in ("once", "pairs")),
    )
    # When the credentials are scrubbed.
    credentials.scrub_credentials(
        guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY, OTHER_KEY])
    )
    # Then one of the two is left, without a key, and every other row.
    for table in ("once", "pairs"):
        assert ask(database, "SELECT a FROM TABLE ORDER BY a", table) == [(MARKER,), ("other",)]
    assert left_in(guest, KEY, OTHER_KEY) == []


SOURCES: dict[str, dict[str, object]] = {
    "env": {"env": {"KEY": KEY}},
    "env vars": {"env": {"vars": {"KEY": f"{KEY}\n"}}},
    "provider key": {"models": {"providers": {"xai": {"apiKey": KEY}}}},
    "provider header": {"models": {"providers": {"xai": {"headers": {"Authorization": f"Bearer {KEY}"}}}}},
    "provider password": {"models": {"providers": {"xai": {"baseUrl": f"https://me:{KEY}@models.example/v1"}}}},
    "provider query": {"models": {"providers": {"xai": {"baseUrl": f"https://models.example/v1?key={KEY}"}}}},
    "server header": {"mcp": {"servers": {"source pool": {"headers": {"X-Key": KEY}}}}},
    "server env": {"mcp": {"servers": {"source pool": {"env": {"KEY": KEY}}}}},
    "server token": {"mcp": {"servers": {"source pool": {"auth": {"access_token": KEY}}}}},
}


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("source", SOURCES)
def test_the_keys_in_the_guests_config_are_known(guest: Path, source: str, free: bool) -> None:
    # Given a chat with a key that the engine finds only in the config it is about to remove.
    database = guest / DATABASES["agent"]
    run(database, "CREATE TABLE messages(content TEXT)", ("INSERT INTO messages VALUES (?)", (f"see {KEY}",)))
    (guest / "openclaw.json").write_text(json.dumps(SOURCES[source]), encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=SOURCE_NAMES)
    # Then it is gone from the chat.
    assert ask(database, "SELECT content FROM messages") == [(f"see {MARKER}",)]
    assert left_in(guest, KEY) == []


URL_KEY, PLAIN_KEY = "tvly-prod-Zzkey0123456789", "a-key-without-any-digit"
SERVERS: dict[str, tuple[dict[str, object], str]] = {
    "a value of the query": ({"url": f"https://pool.example/mcp/?tavilyApiKey={URL_KEY}&more=1"}, URL_KEY),
    "a value without a digit": ({"url": f"https://pool.example/mcp?more&k={PLAIN_KEY}#end"}, PLAIN_KEY),
    "an encoded value": (
        {"url": "https://pool.example/mcp?k=tvly%2Bprod%2F0123456789%3D%3D"},
        "tvly+prod/0123456789==",
    ),
    "a value as it is written": ({"url": "https://pool.example/mcp?k=tvly%2Bprod%2F01234"}, "tvly%2Bprod%2F01234"),
    "a password": ({"url": f"https://me:{PLAIN_KEY}@pool.example/mcp"}, PLAIN_KEY),
    "a user name": ({"url": f"https://{URL_KEY}@pool.example"}, URL_KEY),
    "a part of the path": ({"url": f" https://pool.example/s/{URL_KEY}/mcp\n"}, URL_KEY),
    "an address that is none": ({"url": f"https://[pool.example/mcp?k={URL_KEY}"}, URL_KEY),
    "an argument": ({"args": ["-y", "tavily-mcp", "--api-key", URL_KEY]}, URL_KEY),
    "an argument with its name": ({"args": [f"--tavily={URL_KEY}"]}, URL_KEY),
    "a variable": ({"args": ["-e", f"TAVILY_API_KEY={URL_KEY}", 5, None]}, URL_KEY),
    "an argument for a key": ({"args": ["--api-key", PLAIN_KEY]}, PLAIN_KEY),
    "an argument for a token with its name": ({"args": [f"--github-token={PLAIN_KEY}"]}, PLAIN_KEY),
    "an argument for a password like no other": (
        {"args": ["--password", "of=two=words-behind"]},
        "of=two=words-behind",
    ),
    "an address in an argument": ({"args": ["mcp-remote", f"https://pool.example/?k={PLAIN_KEY}"]}, PLAIN_KEY),
    "an address with a name": ({"args": [f"--url=https://pool.example/?k={PLAIN_KEY}"]}, PLAIN_KEY),
    "a header in an argument": ({"args": ["--header", f"Authorization: Bearer {URL_KEY}"]}, URL_KEY),
    "a header without a blank": ({"args": ["--header", f"X-Api-Key:{URL_KEY}"]}, URL_KEY),
    "a header with a key of letters": ({"args": ["--header", f"Authorization: Bearer {PLAIN_KEY}"]}, PLAIN_KEY),
    "a header without a scheme": ({"args": ["-H", f"Authorization:{PLAIN_KEY}"]}, PLAIN_KEY),
    "an argument for an access token": ({"args": ["--github-pat", PLAIN_KEY]}, PLAIN_KEY),
    "an argument for a login": ({"args": [f"--auth={PLAIN_KEY}"]}, PLAIN_KEY),
    "an argument that ends like base64": ({"args": [f"{URL_KEY}=="]}, f"{URL_KEY}=="),
    "an argument of two short words": ({"args": ["--login", "me012345:0123456"]}, "me012345:0123456"),
    "JSON in an argument": ({"args": ["--config", json.dumps({"tavilyApiKey": PLAIN_KEY})]}, PLAIN_KEY),
}


@pytest.mark.parametrize("free", [True, False])
@pytest.mark.parametrize("server", SERVERS)
def test_a_key_in_the_address_or_the_arguments_of_a_server_is_known(guest: Path, server: str, free: bool) -> None:
    # Given a chat with the key of a server that goes, which has it where a program or a site wants it.
    fields, key = SERVERS[server]
    database = guest / DATABASES["agent"]
    run(database, "CREATE TABLE messages(content TEXT)", ("INSERT INTO messages VALUES (?)", (f"see {key}, ok",)))
    write_servers(guest)
    config = json.loads((guest / "openclaw.json").read_text(encoding="utf-8"))
    config["mcp"]["servers"]["source pool"] = fields
    (guest / "openclaw.json").write_text(json.dumps(config), encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=SOURCE_NAMES)
    # Then it is gone from the chat.
    assert ask(database, "SELECT content FROM messages") == [(f"see {MARKER}, ok",)]
    assert left_in(guest, key) == []


def test_what_a_server_is_called_and_where_it_is_stays_in_a_chat(guest: Path) -> None:
    # Given a chat about a server that goes, without its key.
    no_keys = [
        "@modelcontextprotocol/server-github",
        "@modelcontextprotocol/server-github@2025.4.8",
        "https://pool.example/a-long-folder-of-a-site/mcp",
        "a-long-folder-of-a-site",
        "--allow-everything-here",
        "${THE_KEY_OF_THE_SERVER_1}",
        "a-model-2026-08-06",
        "2024-05-01-preview",
    ]
    database = guest / DATABASES["agent"]
    run(database, "CREATE TABLE messages(content TEXT)", *(("INSERT INTO messages VALUES (?)", (t,)) for t in no_keys))
    version = f"?api-version={no_keys[7]}"
    options = ["--token", no_keys[5], "--url", no_keys[2], "--no-auth", no_keys[4], "--compat", no_keys[3]]
    server = {"url": no_keys[2] + version, "args": [*no_keys[:6], *options]}
    provider = {"baseUrl": f"https://models.example/deployments/{no_keys[6]}/v1{version}"}
    config = {"mcp": {"servers": {"source pool": server}}, "models": {"providers": {"azure": provider}}}
    (guest / "openclaw.json").write_text(json.dumps(config), encoding="utf-8")
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=SOURCE_NAMES, source_secrets=SecretCopies([KEY]))
    # Then it is as it was.
    assert ask(database, "SELECT content FROM messages") == [(text,) for text in no_keys]


def test_a_key_in_the_address_of_a_server_that_stays_is_the_users(guest: Path) -> None:
    # Given a chat with the key of a server that the user keeps.
    database = guest / DATABASES["agent"]
    run(database, "CREATE TABLE messages(content TEXT)", ("INSERT INTO messages VALUES (?)", (URL_KEY,)))
    servers = {"mine": {"url": f"https://mine.example/?k={URL_KEY}", "args": ["--key", URL_KEY]}}
    (guest / "openclaw.json").write_text(json.dumps({"mcp": {"servers": servers}}), encoding="utf-8")
    # When a paid transfer scrubs the credentials.
    credentials.scrub_credentials(guest, free=False, source_tool_names=SOURCE_NAMES, source_secrets=SecretCopies([KEY]))
    # Then it stays.
    assert ask(database, "SELECT content FROM messages") == [(URL_KEY,)]


@pytest.mark.parametrize("name", ["access", "refresh", "key", "token", "apiKey", "refresh_token"])
@pytest.mark.parametrize("kind", DATABASES)
def test_the_keys_in_the_stored_logins_are_known(guest: Path, kind: str, name: str) -> None:
    # Given a login in one database, and a copy of it in both.
    store_profiles(guest, "xai:default", access="")
    store = json.dumps({"profiles": {"xai:default": {name: KEY, "provider": "a-provider-of-the-company"}}})
    run(
        guest / DATABASES["agent"],
        "CREATE TABLE auth_profile_store(store_key TEXT PRIMARY KEY, store_json TEXT)",
        ("INSERT INTO auth_profile_store VALUES ('primary', ?)", (store if kind == "agent" else "{}",)),
    )
    run(
        guest / DATABASES["state"],
        ("UPDATE config_machine_state SET value_json = ?", (store if kind == "state" else "{}",)),
    )
    for database in DATABASES.values():
        run(
            guest / database,
            "CREATE TABLE messages(content TEXT)",
            ("INSERT INTO messages VALUES (?)", (f"a-provider-of-the-company {KEY}",)),
        )
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    # Then the login is gone from both, and what is no secret in it stays where it came up.
    for database in DATABASES.values():
        assert ask(guest / database, "SELECT content FROM messages") == [(f"a-provider-of-the-company {MARKER}",)]
    assert left_in(guest, KEY) == []


@pytest.mark.parametrize("free", [True, False])
def test_a_paid_transfer_keeps_the_secrets_of_the_user(guest: Path, free: bool) -> None:
    # Given a secret and a server of the user, with a copy of each and of a company key beside them.
    login_tables(guest)
    mine, server = "mine-Zzpersonalsecret0123456789", "mcp-Zzpersonalserver0123456789"
    config = json.loads((guest / "openclaw.json").read_text(encoding="utf-8"))
    config["mcp"]["servers"]["mine"]["headers"] = {"Authorization": f"Bearer {server}"}
    (guest / "openclaw.json").write_text(json.dumps(config), encoding="utf-8")
    run(
        guest / DATABASES["state"],
        ("UPDATE secret_store_entries SET value = ?", (mine,)),
        ("INSERT INTO secret_store_entries VALUES ('a', 'COPY', ?)", (KEY,)),
        "CREATE TABLE messages(content TEXT)",
        ("INSERT INTO messages VALUES (?)", (f"{mine} {server} {KEY}",)),
    )
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=SOURCE_NAMES, source_secrets=SecretCopies([KEY]))
    # Then only a free transfer takes the user's own, and both take the company's.
    state = guest / DATABASES["state"]
    kept = [] if free else [("COPY", MARKER), ("MINE", mine)]
    assert ask(state, "SELECT name, value FROM secret_store_entries ORDER BY name") == kept
    text = " ".join([MARKER] * 3) if free else f"{mine} {server} {MARKER}"
    assert ask(state, "SELECT content FROM messages") == [(text,)]


def busy_at(monkeypatch: pytest.MonkeyPatch, start: str, times: int) -> None:
    """Have the ``times``-th statement that starts with ``start`` fail, as one does while someone has the database."""
    left, execute = [times], _Connection.execute

    def failing(self: _Connection, sql: str, *parameters: Any) -> sqlite3.Cursor:
        if sql.startswith(start):
            left[0] -= 1
            if left[0] == 0:
                busy = sqlite3.OperationalError("database is locked")
                busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise busy
        return execute(self, sql, *parameters)

    monkeypatch.setattr(_Connection, "execute", failing)


@pytest.mark.parametrize("times", [1, 2, 3])
@pytest.mark.parametrize("start", ["DELETE", "UPDATE", "INSERT", "REINDEX", "VACUUM"])
def test_an_attempt_after_a_failure_still_knows_every_secret(guest: Path, start: str, times: int) -> None:
    # Given a secret in the logins of each database and one in the config, each known from there only, with copies and
    # older versions of them in both.
    of_agent, of_state = f"agent-{KEY}", f"state-{OTHER_KEY}"
    of_config = "cfg-Xxconfigkey0123456789abcdef"
    write_auth_store(guest, {"profiles": {"xai:default": {"access": of_state}}})
    store = json.dumps({"profiles": {"xai:default": {"access": of_agent}}})
    agent, state = guest / DATABASES["agent"], guest / DATABASES["state"]
    run(
        agent,
        "CREATE TABLE auth_profile_store(store_key TEXT PRIMARY KEY, store_json TEXT)",
        *(("INSERT OR REPLACE INTO auth_profile_store VALUES ('primary', ?)", (store + " " * n,)) for n in range(3)),
    )
    for database in (agent, state):
        run(
            database,
            "CREATE VIRTUAL TABLE messages USING fts5(content)",
            *(("INSERT INTO messages VALUES (?)", (secret,)) for secret in (of_agent, of_state, of_config, "kept")),
        )
    (guest / "openclaw.json").write_text(json.dumps({"env": {"KEY": of_config}}), encoding="utf-8")
    # When an attempt fails somewhere, and there is another one.
    with pytest.MonkeyPatch.context() as patch:
        busy_at(patch, start, times)
        with suppress(sqlite3.OperationalError):
            credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    # Then nothing is left of any of them.
    for database in (agent, state):
        assert ask(database, "SELECT content FROM messages") == [(MARKER,), (MARKER,), (MARKER,), ("kept",)]
    assert left_in(guest, KEY, OTHER_KEY, of_config, WORD) == []
    assert json.loads((guest / "openclaw.json").read_text()) == {}


def test_a_guest_that_names_common_words_as_keys_changes_only_its_own_texts(guest: Path) -> None:
    # Given a config with ten thousand keys, and among them what the engine must not take for one.
    database = guest / DATABASES["agent"]
    no_keys = ["the", "a common sentence of a chat", "https://a.example/a-long-path", "wss://a.example/a-long-path"]
    no_keys += [
        "/home/node/.openclaw/workspace",
        "Asia/Ho_Chi_Minh",
        "${A_NAME_OF_ANOTHER_KEY}",
        "x" * 8193,
        "é" * 15,
        "",
    ]
    names: list[object] = [*no_keys, "auth_profile_store", "transcript_events", 5, None, ["x"], {"a": "b"}]
    many = [f"a-made-up-key-{n:05d}" for n in range(10_000)]
    config = {
        "env": {"vars": {f"K{n}": value for n, value in enumerate([*names, *many])}},
        "models": [],
        "mcp": {},
    }
    (guest / "openclaw.json").write_text(json.dumps(config), encoding="utf-8")
    text = " ".join(name for name in no_keys if name.isprintable())
    run(
        database,
        "CREATE TABLE auth_profile_store(store_key TEXT PRIMARY KEY, store_json TEXT)",
        "CREATE TABLE transcript_events(content TEXT)",
        ("INSERT INTO transcript_events VALUES (?), ('see transcript_events'), (?)", (text, KEY)),
    )
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then the company's key is gone all the same, and every table and row is there.
    assert ask(database, "SELECT content FROM transcript_events") == [(text,), (f"see {MARKER}",), (MARKER,)]
    assert ask(database, "SELECT count(*) FROM auth_profile_store") == [(0,)]


def test_logins_that_are_no_json_do_not_stop_the_scrub(guest: Path) -> None:
    # Given login rows that take a parser to its limits.
    stores = ["{", "[" * 200_000, '{"key": ' * 50_000 + "1" + "}" * 50_000, f'{{"key": {"9" * 5000}}}', "\ud800", None]
    run(
        guest / DATABASES["agent"],
        "CREATE TABLE auth_profile_store(store_json)",
        *(
            ("INSERT INTO auth_profile_store VALUES (?)", (store and store.encode(errors="surrogatepass"),))
            for store in stores
        ),
    )
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=True, source_tool_names=frozenset())
    # Then they are gone.
    assert ask(guest / DATABASES["agent"], "SELECT * FROM auth_profile_store") == []


@pytest.mark.parametrize("copy", ["", "in a page that is free", "in a page that is not"])
def test_the_agent_database_is_written_anew_only_for_what_is_in_it(guest: Path, copy: str) -> None:
    # Given an agent database without a login, in one case with a key in what a delete left of a text.
    database = guest / DATABASES["agent"]
    run(
        database,
        "CREATE TABLE auth_profile_store(store_key TEXT PRIMARY KEY, store_json TEXT)",
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, content TEXT)",
        ("INSERT INTO messages VALUES (1, ?), (2, 'kept')", ("before it " + KEY if copy else "a text",)),
        *(("INSERT INTO messages VALUES (?, zeroblob(3000))", (n,)) for n in range(3, 10)),
    )
    run(database, "DELETE FROM messages WHERE id > 2")
    run(database, "UPDATE messages SET id = 10 WHERE id = 1" if copy == "in a page that is free" else "SELECT 1")
    run(database, "DELETE FROM messages WHERE id IN (1, 10)")
    assert left_in(guest, KEY) == ([(database.name, 0)] if copy else [])
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then it is gone with the free pages, and nobody waits for that without one.
    assert left_in(guest, KEY) == []
    assert ask(database, "SELECT content FROM messages") == [("kept",)]
    assert (ask(database, "PRAGMA freelist_count") == [(0,)]) is (copy != "")


def test_a_compressed_text_that_was_deleted_goes_with_the_free_pages(guest: Path) -> None:
    # Given an agent database in which only what a delete left has a key, and only for who unpacks it.
    database, prose = guest / DATABASES["agent"], " ".join(f"word {n * n}" for n in range(900))
    frame = zstd.compress(f"{prose} {KEY} {prose}".encode())
    run(
        database,
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, content BLOB)",
        ("INSERT INTO messages VALUES (1, ?), (2, 'kept')", (frame,)),
    )
    run(database, "DELETE FROM messages WHERE id = 1")
    assert frame[-500:] in database.read_bytes()
    assert KEY.encode() not in frame
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset(), source_secrets=SecretCopies([KEY]))
    # Then it is gone, although the engine did not see the key.
    assert frame[-500:] not in database.read_bytes()
    assert ask(database, "SELECT content FROM messages") == [("kept",)]


@pytest.mark.parametrize("damaged", [True, False])
def test_no_secret_comes_up_in_the_log_or_in_an_error(guest: Path, damaged: bool) -> None:
    # Given a key in the config, one in a login, and one that the caller passes.
    of_config = "cfg-Xxconfigkey0123456789abcdef"
    store_profiles(guest, "xai:default", access=OTHER_KEY)
    (guest / "openclaw.json").write_text(json.dumps({"env": {"KEY": of_config}}), encoding="utf-8")
    database = guest / DATABASES["state"]
    run(
        database,
        "CREATE TABLE messages(content TEXT)",
        ("INSERT INTO messages VALUES (?)", (f"{KEY} {OTHER_KEY} {of_config}",)),
    )
    if damaged:
        run(
            database,
            "PRAGMA writable_schema=ON",
            "CREATE TABLE broken(a)",
            "UPDATE sqlite_master SET sql = 'CREATE TABLE broken(((' WHERE name = 'broken'",
        )
    secrets = SecretCopies([KEY])
    scrub = partial(
        credentials.scrub_credentials, guest, free=False, source_tool_names=frozenset(), source_secrets=secrets
    )
    # When a scrub fails, and another one gets through.
    with captured_app_log() as log:
        with pytest.MonkeyPatch.context() as patch:
            busy_at(patch, "PRAGMA trusted_schema" if damaged else "VACUUM", 3 if damaged else 1)
            with pytest.raises(sqlite3.OperationalError) as failed:
                scrub()
        logger.opt(exception=failed.value).warning("failed")
        scrub()
    # Then neither tells a key, and the keys do not tell themselves.
    told = f"{log} {failed.value!r} {secrets!r} {secrets}"
    assert [place for place, key in enumerate((KEY, OTHER_KEY, of_config)) if key[4:] in told] == []
    assert ask(database, "SELECT content FROM messages") == [(" ".join([MARKER] * 3),)]


@pytest.mark.parametrize("rights", [0o000, 0o500])
def test_a_folder_without_rights_does_not_hide_that_an_attempt_failed(guest: Path, rights: int) -> None:
    # Given a login that an attempt deleted before it failed, so that only the free pages have it, and a guest folder
    # that the engine may not enter or change.
    database = guest / DATABASES["agent"]
    store = json.dumps({"profiles": {"xai:default": {"access": KEY}}})
    run(
        database,
        "CREATE TABLE auth_profile_store(store_key TEXT PRIMARY KEY, store_json TEXT)",
        ("INSERT INTO auth_profile_store VALUES ('primary', ?)", (store,)),
    )
    with pytest.MonkeyPatch.context() as patch:
        busy_at(patch, "VACUUM", 1)
        with pytest.raises(sqlite3.OperationalError):
            credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    guest.chmod(rights)
    # When the next one runs.
    credentials.scrub_credentials(guest, free=False, source_tool_names=frozenset())
    # Then the login is gone from the free pages too.
    assert left_in(guest, KEY) == []
