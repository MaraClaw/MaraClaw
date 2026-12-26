import shutil
import sqlite3
from contextlib import closing
from json import dumps
from pathlib import Path
from typing import Final

from app.core.json_types import json_loads_object, json_object_from
from app.services.gogcli_runtime import gogcli_secret_file
from app.services.guest_folders import put_back_guest_folders
from app.services.openclaw_convergence import CONVERGENCE_COPIES
from app.services.storage_runtime.channel_files import guest_file_blocked
from app.services.storage_runtime.guest_sqlite import SIDECARS

_DATABASES: Final = ("agents/main/agent/openclaw-agent.sqlite", "state/openclaw.sqlite")


def credential_path(root: Path, relative: str) -> Path:
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise OSError("Credential cleanup refuses paths outside owned storage")
    path = root / relative
    for parent in path.parents:
        if parent == root:
            break
        if parent.is_symlink():
            raise OSError("Credential cleanup refuses symlinked storage")
    return path


def remove_artifact(root: Path, relative: str) -> None:
    path = credential_path(root, relative)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def guest_database(agent_dir: Path, relative: str) -> Path | None:
    """The guest database at ``relative``, or None when there is none; a symlinked database or sidecar is refused."""
    database = credential_path(agent_dir, relative)
    if not database.exists():
        return None
    if database.is_symlink():
        raise OSError("Credential cleanup refuses symlinked guest database")
    for suffix in SIDECARS:
        # SQLite writes through a sidecar symlink the guest planted, so it is refused like the database itself.
        if database.with_name(f"{database.name}{suffix}").is_symlink():
            raise OSError("Credential cleanup refuses symlinked guest database sidecar")
    return database


def _delete_rows(agent_dir: Path, relative: str, table: str, statement: str, *, vacuum: bool = False) -> None:
    database = guest_database(agent_dir, relative)
    if database is None:
        return
    with closing(sqlite3.connect(database)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            with db:
                _ = db.execute(statement)
            if vacuum:
                # A DELETE leaves the bytes of earlier versions of the row in the page's free space.
                _ = db.execute("VACUUM")


def scrub_credentials(agent_dir: Path, *, free: bool, source_tool_names: frozenset[str]) -> None:
    if agent_dir.is_symlink():
        raise OSError("Credential cleanup refuses symlinked agent storage")
    # The guest is gone, so nothing it left in the way may keep the engine from the logins it has to remove.
    put_back_guest_folders(agent_dir)
    for relative in ("openclaw.json", *(f"{name}{suffix}" for name in _DATABASES for suffix in ("", *SIDECARS))):
        if guest_file_blocked(agent_dir, relative):
            remove_artifact(agent_dir, relative)
    for relative in (
        ".maraclaw-gateway-key",
        ".openclaw-hooks-token",
        ".openclaw-gateway-token",
        "agents/main/agent/auth-profiles.json",
        "credentials/oauth.json",
    ):
        remove_artifact(agent_dir, relative)
    for pattern in (
        "openclaw.json.*",
        ".maraclaw-displaced-*",
        "agents/main/agent/auth-profiles.json.*",
        "credentials/oauth.json.*",
        # The staged copy of the three files above, left by an engine that stopped before it replaced one.
        ".mirror-*",
        "agents/main/agent/.mirror-*",
        "credentials/.mirror-*",
        "state/openclaw.sqlite.pre-startup-migration-*.bak",
        # The copies OpenClaw makes before it converges a new build still hold the profile rows the live databases
        # lose below.
        *CONVERGENCE_COPIES,
    ):
        for path in list(agent_dir.glob(pattern)):
            remove_artifact(agent_dir, path.relative_to(agent_dir).as_posix())
    agent_database, state_database = _DATABASES
    _delete_rows(agent_dir, agent_database, "auth_profile_store", "DELETE FROM auth_profile_store")
    _delete_rows(
        agent_dir,
        state_database,
        "config_machine_state",
        "DELETE FROM config_machine_state WHERE state_key = 'authProfiles.store'",
        vacuum=True,
    )
    config_path = agent_dir / "openclaw.json"
    if free:
        remove_artifact(agent_dir, "openclaw.json")
        remove_artifact(agent_dir, "credentials")
        remove_artifact(agent_dir, "gogcli/data")
        secret = gogcli_secret_file(agent_dir.name)
        remove_artifact(secret.parent.parent.parent, f"{secret.parent.parent.name}/{secret.parent.name}")
    elif config_path.exists():
        previous = json_loads_object(config_path.read_text(encoding="utf-8"))
        for section in ("env", "models", "auth"):
            previous.pop(section, None)
        mcp = json_object_from(previous.get("mcp"))
        servers = json_object_from(mcp.get("servers"))
        for name in source_tool_names:
            servers.pop(name, None)
        if mcp:
            previous["mcp"] = {**mcp, "servers": servers}
        _ = config_path.write_text(dumps(previous), encoding="utf-8")
