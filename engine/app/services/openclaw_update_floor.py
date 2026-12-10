"""The OpenClaw floor: an image must not run on state that a newer OpenClaw has already written or migrated.

OpenClaw migrates its state databases in place at the first boot of a newer version, and an older gateway then refuses
them and exits 78 (docs/openclaw-updates.md, One-way schema floor). Two checks guard a guest creation, and either one
refuses:

* The stamp. The state database records a version in ``schema_meta.app_version``, the column OpenClaw reads itself for
  "It was written by OpenClaw <version>", and the image must not be older than it. It is the version that CREATED the
  database: a gateway boot and the startup migration from schema 40 to 41 left it in the lab, while OpenClaw's
  schema-ensure path (a fresh database, a repair, other migrations) rewrites it with the running version, and the
  2026.12.6 migration of the state database from 41 to 42 left it at 2026.12.5 (lab 2026-12-09). So a state created on
  an older image keeps that version after newer images migrated it, and the stamp does not refuse an older image then.
* The exact schema. ``PRAGMA user_version`` of each database the agent has (`schema_versions`) must not be above the
  schema the image itself runs, which `openclaw_update_preflight.schema_targets` reads from the image. It is the floor
  that works when the stamp does not.

A database that is missing, unreadable, unstamped or at version 0 gives no evidence, and the gateway's own exit 78 and
the cutover preflight are the backstop there.
"""

import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Final
from uuid import UUID

from pywhales import DockerClient

from app.core.json_types import object_call
from app.core.logging import logger
from app.services.agent_state_snapshot import CONTAINER_TMP, STATE_DBS, run_one_off
from app.services.agent_state_snapshot_restore import banner_version, parse_version
from app.services.storage_runtime.channel_files import open_guest_file

type Version = tuple[int, ...]

STATE_DB: Final = "state/openclaw.sqlite"
PROBE_ROLE: Final = "version"
_PROBE_SCRIPT: Final = "timeout -s KILL 30 openclaw --version"
_PROBE_ENVS: Final = {"HOME": CONTAINER_TMP, "TMPDIR": CONTAINER_TMP}
# An image id never changes what it holds, so the probe runs once per id for the life of the process.
_image_versions: dict[str, Version] = {}


def version_text(version: Version) -> str:
    return ".".join(str(part) for part in version)


@contextmanager
def _read_only(agent_dir: Path, relative: str) -> Generator[sqlite3.Connection]:
    """The agent's database at ``relative``, opened read-only through a descriptor contained in ``agent_dir``."""
    with open_guest_file(agent_dir, relative) as (descriptor, _stamp):
        uri = (
            f"file:/proc/self/fd/{descriptor}?mode=ro"
            if Path("/proc/self/fd").is_dir()
            else f"{(agent_dir / relative).as_uri()}?mode=ro"
        )
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            _ = db.execute("PRAGMA query_only=ON")
            _ = db.execute("PRAGMA trusted_schema=OFF")
            yield db


def state_version(agent_dir: Path) -> Version | None:
    """The OpenClaw version the agent's state database records; None when there is no evidence of one.

    A missing database is an agent that never ran. An unreadable one is logged and gives no evidence either: the guard
    then lets the start or upgrade through, and the exit-78 check of an upgrade and its rollback stay the backstop.
    """
    try:
        with _read_only(agent_dir, STATE_DB) as db:
            row = object_call(db.execute("SELECT app_version FROM schema_meta WHERE meta_key = 'primary'").fetchone)
    except FileNotFoundError:
        return None
    except (OSError, sqlite3.Error) as exc:
        logger.warning("[OpenClawUpdate] state database unreadable: {}", type(exc).__name__)
        return None
    match row:
        case (str() as text,):
            return parse_version(text)
        case _:
            return None


def schema_versions(agent_dir: Path) -> dict[str, int]:
    """``PRAGMA user_version`` of each database the agent has, by its path below ``agent_dir``.

    A database that is missing, unreadable (logged, like `state_version`) or at version 0 is absent: it gives no
    evidence, and the start goes on with the gateway's own exit-78 check as the backstop.
    """
    versions: dict[str, int] = {}
    for relative in STATE_DBS:
        try:
            with _read_only(agent_dir, relative) as db:
                row = object_call(db.execute("PRAGMA user_version").fetchone)
        except FileNotFoundError:
            continue
        except (OSError, sqlite3.Error) as exc:
            logger.warning("[OpenClawUpdate] database {} unreadable: {}", relative, type(exc).__name__)
            continue
        match row:
            case (int() as number,) if number > 0:
                versions[relative] = number
            case _:
                pass
    return versions


def image_version(client: DockerClient, image: str, agent_id: UUID) -> Version:
    """The OpenClaw version of ``image``, read by one removed one-off container per image id.

    Blocking Docker calls: run it on the Docker lane. Raises `OSError` when the image prints no version.
    """
    image_id = client.image.inspect(image).id
    known = _image_versions.get(image_id)
    if known is None:
        output = run_one_off(
            client,
            image_id,
            _PROBE_SCRIPT,
            name=f"maraclaw-version-probe-{agent_id}",
            role=PROBE_ROLE,
            agent_id=agent_id,
            mounts={},
            envs=_PROBE_ENVS,
        )
        known = banner_version(output)
        if known is None:
            raise OSError(f"Image {image} printed no OpenClaw version")
        _image_versions[image_id] = known
    return known
