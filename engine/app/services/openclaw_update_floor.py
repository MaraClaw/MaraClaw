"""The OpenClaw floor: an image must not run on state that a newer OpenClaw has already written or migrated.

OpenClaw migrates its state databases in place at the first boot of a newer version, and an older gateway then refuses
them and exits 78 (docs/openclaw-updates.md, One-way schema floor). Two checks guard a guest creation, and either one
refuses:

* The stamp. The agent's state records the version of an OpenClaw that wrote it in two files, and the image must not be
  older than the newer of the two (`newest_stamp`):
  - The state database records a version in ``schema_meta.app_version``, the column OpenClaw reads itself for "It was
    written by OpenClaw <version>". It is the version that CREATED the database: a gateway boot and the startup
    migration from schema 40 to 41 left it in the lab, while OpenClaw's schema-ensure path (a fresh database, a repair,
    other migrations) rewrites it with the running version, and the 2026.12.6 migration of the state database from 41 to
    42 left it at 2026.12.5 (lab 2026-12-09). So a state created on an older image keeps that version after newer
    images migrated it, and this stamp does not refuse an older image then.
  - ``openclaw.json`` records ``meta.lastTouchedVersion``, the version that last WROTE the config: ``openclaw config set``
    and the doctor of a login import write it, a gateway boot does not (lab 2026-12-10). The gateway reads it itself and
    exits 1 when its own version is older (``Refusing to run gateway state preparation because this OpenClaw binary (X)
    is older than the config last written by OpenClaw Y.``). 2026.12.7 adds no schema step and leaves the database
    stamp of a state 2026.12.6 created alone, so this one is the only stamp that tells those two images apart. 2026.12.8
    adds none either: it left the stamp of a state 2026.12.7 created alone, and a state it creates carries 2026.12.8
    (lab 2026-12-11).
* The exact schema. ``PRAGMA user_version`` of each database the agent has (`schema_versions`) must not be above the
  schema the image itself runs, which `openclaw_update_preflight.schema_targets` reads from the image. It is the floor
  that works when the stamp does not.

A file that is missing, unreadable, unstamped, stamped with a version the gateway cannot parse or at version 0 gives no
evidence, and the gateway's own exit 78 and exit 1 and the cutover preflight are the backstop there.
"""

import re
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

from pywhales import DockerClient

from app.core.json_types import is_str_dict, json_as_str, json_loads_value, object_call
from app.core.logging import logger
from app.services.agent_state_snapshot import CONTAINER_TMP, STATE_DBS, run_one_off
from app.services.agent_state_snapshot_restore import banner_version, parse_version
from app.services.storage_runtime.channel_files import open_guest_file, read_guest_file

type Version = tuple[int, ...]

STATE_DB: Final = "state/openclaw.sqlite"
CONFIG: Final = "openclaw.json"
# The guest can write its config, so one read stops here; an OpenClaw config is a few kilobytes.
_CONFIG_LIMIT_BYTES: Final = 4 * 1024 * 1024
# The gateway reads a stamp as strict semver (ASCII, no leading zeros, numbers below 2**53, at most 256 characters,
# surrounding whitespace trimmed) and takes one it cannot parse for no stamp, so the engine reads no more than that and
# trims only the ASCII whitespace that JavaScript's trim removes too.
_NUMBER: Final = r"(0|[1-9][0-9]{0,14})"
_IDENTIFIER: Final = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_STAMP: Final = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-{_IDENTIFIER}(?:\.{_IDENTIFIER})*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_STAMP_MAX_LENGTH: Final = 256
_STAMP_SPACE: Final = " \t\n\v\f\r"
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


def config_version(agent_dir: Path) -> Version | None:
    """The OpenClaw version that last wrote the agent's ``openclaw.json``; None when there is no evidence of one.

    It is ``meta.lastTouchedVersion``, the field the gateway checks itself, and its main version counts. The guest can
    write the file, so it is read through a contained descriptor and a size bound. A config that is missing,
    unreadable, too large, nested deeper than the JSON parser allows, not a JSON object or without a version string the
    gateway can parse gives no evidence, like `state_version`: the gateway's own exit 1 stays the backstop.
    """
    try:
        document = json_loads_value(read_guest_file(agent_dir, CONFIG, _CONFIG_LIMIT_BYTES))
    except FileNotFoundError:
        return None
    except (OSError, RecursionError, ValueError) as exc:
        logger.warning("[OpenClawUpdate] config unreadable: {}", type(exc).__name__)
        return None
    meta = document.get("meta") if is_str_dict(document) else None
    text = json_as_str(meta.get("lastTouchedVersion")) if is_str_dict(meta) else None
    return None if text is None else _stamp_version(text)


def _stamp_version(text: str) -> Version | None:
    stripped = text.strip(_STAMP_SPACE)
    match = _STAMP.fullmatch(stripped) if len(stripped) <= _STAMP_MAX_LENGTH else None
    return None if match is None else tuple(int(part) for part in match.groups())


@dataclass(frozen=True, slots=True)
class Stamp:
    """An OpenClaw version the agent's state records, and the file below the agent directory that holds it."""

    version: Version
    path: str


def newest_stamp(agent_dir: Path) -> Stamp | None:
    """The newest OpenClaw version the agent's state records, and the file that holds it; None without evidence."""
    stamps = [
        Stamp(version, path)
        for path, version in ((STATE_DB, state_version(agent_dir)), (CONFIG, config_version(agent_dir)))
        if version is not None
    ]
    return max(stamps, key=lambda stamp: stamp.version, default=None)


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
