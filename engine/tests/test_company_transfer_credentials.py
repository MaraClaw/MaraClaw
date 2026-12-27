import json
import os
import resource
import shutil
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from app.services import company_transfer_credentials as credentials
from guest_config_fakes import store_profiles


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
def test_credential_scrub_removes_only_the_auth_profile_store_row(guest: Path, free: bool) -> None:
    # Given a state database whose OAuth profile store sits beside other state.
    database = state_database(guest)
    # When the credentials are scrubbed.
    credentials.scrub_credentials(guest, free=free, source_tool_names=frozenset())
    # Then only the profile store row is gone.
    with closing(sqlite3.connect(database)) as db:
        keys = db.execute("SELECT state_key FROM config_machine_state ORDER BY state_key").fetchall()
    assert keys == [("authProfiles.state",), ("update.checkState",)]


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
