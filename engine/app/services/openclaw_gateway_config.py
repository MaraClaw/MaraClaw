"""Prepare the native Gateway client and retire the former inbox transport."""

import os
import secrets
import stat
from contextlib import suppress
from pathlib import Path
from typing import Final
from uuid import uuid4

from app.config import get_settings
from app.core.json_types import JsonObject
from app.services.service_contracts import GatewayResourceProfile, OpenClawGateway
from app.services.storage_runtime.base import StorageReadLimitExceededError
from app.services.storage_runtime.channel_files import make_way, open_guest_stage, read_guest_file

_ADAPTER = Path(__file__).resolve().parents[2] / "connectors" / "openclaw-dispatcher" / "gateway-rpc.mjs"
_LEGACY_BOOTSTRAP = b"""# Bootstrap

There is no extra founding ritual file for this agent.

Use `SOUL.md`, `IDENTITY.md`, and the `maraclaw-sync` skill.
On every wake, poll the MaraClaw inbox, answer, and report.
"""
_NEUTRAL_BOOTSTRAP = b"""# Bootstrap

There is no extra founding ritual file for this agent.

Use `SOUL.md` and `IDENTITY.md`.
"""
GATEWAY_AUTH_FILENAME: Final = ".openclaw-gateway-token"
_MAX_SECRET_BYTES: Final = 4096
_RETIRED_LIMIT = 1024
_retired_dirs: dict[str, None] = {}


def guest_engine_base_url() -> str:
    return get_settings().OPENCLAW_ENGINE_BASE_URL.rstrip("/")


def _open_directory(path: str | Path, *, parent: int | None = None) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def _atomic_write(directory: int, name: str, data: bytes, mode: int) -> None:
    try:
        existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise OSError(f"Refusing to replace non-file transport artifact: {name}")
    temporary = f".{name}.{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def _has_exact_contents(directory: int, name: str, data: bytes) -> bool:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(data):
            return False
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as stream:
        return stream.read() == data


def forget_native_retirement(agent_dir: Path) -> None:
    """Make the next preparation of ``agent_dir`` retire legacy assets again (the tree was rehydrated)."""
    _ = _retired_dirs.pop(str(agent_dir), None)


def read_gateway_secret(agent_dir: Path, name: str) -> str:
    """The secret the engine keeps at ``name`` in an agent's folder, "" when there is none.

    The guest can write there too: whatever is no file makes way (`make_way`), and what the engine cannot read, or is
    no line of text, is none.
    """
    _ = make_way(agent_dir, name)
    try:
        secret = read_guest_file(agent_dir, name, _MAX_SECRET_BYTES).decode("utf-8").strip()
    except FileNotFoundError, PermissionError, StorageReadLimitExceededError, UnicodeDecodeError:
        return ""
    return secret if secret.isprintable() else ""


def write_gateway_secret(agent_dir: Path, name: str, secret: str) -> None:
    """Write a secret only the agent's own guest may read, never through what the guest put there (`make_way`)."""
    _ = make_way(agent_dir, name)
    with open_guest_stage(agent_dir, name) as stage:
        os.fchmod(stage.stream.fileno(), 0o600)
        _ = stage.stream.write(secret.encode())
        _ = stage.publish(mode=0o600, keep_mode=False)


def ensure_gateway_token(agent_dir: Path) -> str:
    """Reuse the Gateway token; a missing one, or anything else the guest put there, is replaced by a new one."""
    token = read_gateway_secret(agent_dir, GATEWAY_AUTH_FILENAME)
    if not token:
        token = secrets.token_urlsafe(32)
        write_gateway_secret(agent_dir, GATEWAY_AUTH_FILENAME, token)
    return token


def gateway_config_block(gateway_token: str, resources_profile: GatewayResourceProfile | None = None) -> JsonObject:
    # The Control UI is off: nothing in the platform uses the dashboard (readiness is /readyz, turns use the WebSocket)
    # and `enabled` hot-applies. The origins stay: without them OpenClaw seeds them at every startup, UI on or off.
    gateway: OpenClawGateway = {
        "mode": "local",
        "bind": "lan",
        "port": 18789,
        "auth": {"mode": "token", "token": gateway_token},
        "controlUi": {"enabled": False, "allowedOrigins": ["http://localhost:18789", "http://127.0.0.1:18789"]},
    }
    if resources_profile is not None:
        gateway["resources"] = {"profile": resources_profile}
    block: JsonObject = {
        "mode": gateway["mode"],
        "bind": gateway["bind"],
        "port": gateway["port"],
        "auth": {**gateway["auth"]},
        "controlUi": {
            "enabled": gateway["controlUi"]["enabled"],
            "allowedOrigins": [*gateway["controlUi"]["allowedOrigins"]],
        },
    }
    resources = gateway.get("resources")
    if resources is not None:
        block["resources"] = {"profile": resources["profile"]}
    return {"gateway": block}


def _retire_workspace(directory: int) -> None:
    try:
        workspace = _open_directory("workspace", parent=directory)
    except FileNotFoundError:
        return
    try:
        try:
            info = os.stat("BOOTSTRAP.md", dir_fd=workspace, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode):
            fd = os.open("BOOTSTRAP.md", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=workspace)
            with os.fdopen(fd, "rb") as stream:
                if stream.read() == _LEGACY_BOOTSTRAP:
                    _atomic_write(workspace, "BOOTSTRAP.md", _NEUTRAL_BOOTSTRAP, info.st_mode & 0o777)
        try:
            skills = _open_directory("skills", parent=workspace)
        except FileNotFoundError:
            return
        try:
            with suppress(FileNotFoundError):
                os.rename(
                    "maraclaw-sync",
                    f".maraclaw-retired-sync-{uuid4().hex}",
                    src_dir_fd=skills,
                    dst_dir_fd=directory,
                )
        finally:
            os.close(skills)
    finally:
        os.close(workspace)


def prepare_native_gateway_files(agent_dir: Path) -> Path:
    """Stage the adapter and retire only the reserved legacy transport assets.

    The caller owns the per-agent workspace exclusion while invoking this function.
    The adapter is rewritten only when its bytes differ, and legacy retirement runs once per directory per
    process (see ``forget_native_retirement``). Retired skills are quarantined rather than discarded to
    preserve user edits.
    """
    source = _ADAPTER.read_bytes()
    directory = _open_directory(agent_dir)
    try:
        if not _has_exact_contents(directory, ".maraclaw-rpc.mjs", source):
            _ = make_way(agent_dir, ".maraclaw-rpc.mjs")
            _atomic_write(directory, ".maraclaw-rpc.mjs", source, 0o600)
        if str(agent_dir) in _retired_dirs:
            return agent_dir / ".maraclaw-rpc.mjs"
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries]
        for name in names:
            if name in {".maraclaw-poll.mjs", ".maraclaw-wake.mjs", ".openclaw-hooks-token"} or (
                name.startswith(".maraclaw-wake-") and name.endswith(".json")
            ):
                os.rename(
                    name,
                    f".maraclaw-retired-{uuid4().hex}-{name.lstrip('.')}",
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                )
        _retire_workspace(directory)
        _retired_dirs[str(agent_dir)] = None
        if len(_retired_dirs) > _RETIRED_LIMIT:
            del _retired_dirs[next(iter(_retired_dirs))]
    finally:
        os.close(directory)
    return agent_dir / ".maraclaw-rpc.mjs"
