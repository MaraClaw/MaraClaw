import os
import stat
from json import dumps
from pathlib import Path, PurePosixPath
from typing import Final, NotRequired, TypedDict

from pydantic import TypeAdapter

from app.core.json_types import JsonObject, is_json_object, json_loads_object, json_object_from, str_list_from_row
from app.services.storage_runtime.channel_files import _DIRECTORY, lstat_guest_path, read_guest_file, set_aside

_MAX_CONFIG_BYTES: Final = 16 * 1024 * 1024


class _Entries(TypedDict):
    entries: NotRequired[dict[str, JsonObject]]


class _SkillLoad(TypedDict):
    extraDirs: NotRequired[list[str]]


class _Skills(_Entries):
    load: NotRequired[_SkillLoad]


class _Mcp(TypedDict):
    servers: NotRequired[dict[str, JsonObject]]


class _Agents(_Entries):
    defaults: NotRequired[JsonObject]


class _GuestConfig(TypedDict):
    agents: NotRequired[_Agents]
    skills: NotRequired[_Skills]
    plugins: NotRequired[_Entries]
    mcp: NotRequired[_Mcp]


_GUEST_CONFIG = TypeAdapter(_GuestConfig)

# Paths the generator emits (or that shadow them). A guest value at one of these is stale: it is dropped so the
# generated value, or its absence (a retired provider's alias, key or auth profile, or the retired memory-core
# embedding search), is authoritative. `plugins.slots` is guest-owned: the guest image selects the memory plugin.
_PLATFORM_PATHS: Final[tuple[tuple[str, ...], ...]] = (
    ("env",),
    ("auth",),
    ("models",),
    ("gateway",),
    ("tools",),
    ("hooks",),
    ("memory", "search"),
    ("meta", "migrations", "skillWorkshopPlugin"),
    ("plugins", "enabled"),
    ("agents", "defaults", "workspace"),
    ("agents", "defaults", "model"),
    ("agents", "defaults", "models"),
    ("agents", "defaults", "modelPolicy", "allow"),
    ("agents", "defaults", "subagents"),
    ("agents", "defaults", "embeddedAgent", "cyberFailover", "mode"),
    ("skills", "limits", "maxSkillsPromptChars"),
    ("agents", "defaults", "memorySearch"),
    ("agents", "defaults", "heartbeat"),
)
# Optional thinking/bootstrap defaults remain guest-owned when omitted; explicit generated values win in _merge.
# Guest records merged entry by entry below, with generated entries winning.
_RESOURCE_PATHS: Final[tuple[tuple[str, ...], ...]] = (
    ("mcp", "servers"),
    ("skills", "entries"),
    ("plugins", "entries"),
    ("skills", "load", "extraDirs"),
)


def _drop(config: JsonObject, path: tuple[str, ...]) -> None:
    head, *rest = path
    child = config.get(head)
    if not rest:
        _ = config.pop(head, None)
    elif is_json_object(child):
        _drop(child, tuple(rest))
        if not child:
            del config[head]


def _guest_owned(guest: JsonObject) -> JsonObject:
    """Strip platform and resource paths from a parsed guest config; the remainder is guest-owned."""
    for path in (*_PLATFORM_PATHS, *_RESOURCE_PATHS):
        _drop(guest, path)
    for entry in json_object_from(json_object_from(guest.get("agents")).get("entries")).values():
        if is_json_object(entry):
            _ = entry.pop("model", None)
            _drop(entry, ("modelPolicy", "allow"))
    return guest


def _merge(guest: JsonObject, platform: JsonObject) -> JsonObject:
    merged = guest.copy()
    for key, value in platform.items():
        current = merged.get(key)
        merged[key] = _merge(current, value) if is_json_object(current) and is_json_object(value) else value
    return merged


def _normalized_skill_dir(directory: str) -> str:
    for state_root in ("/home/node/.openclaw", "/home/node/custom-state"):
        if directory != "/home/node/.openclaw/skills" and (
            directory == state_root or directory.startswith(f"{state_root}/")
        ):
            return "${OPENCLAW_STATE_DIR}" + directory[len(state_root) :]
    return directory


def has_guest_config(path: Path) -> bool:
    """Whether the guest has a config file. A link or a folder it put there is none: the next write replaces it."""
    try:
        return stat.S_ISREG(lstat_guest_path(path.parent, path.name).st_mode)
    except FileNotFoundError:
        return False


def stored_guest_config(path: Path) -> bytes | None:
    """The guest's config file as it is, None when there is none (see `has_guest_config`).

    It is never read through a link, which would copy another agent's settings and keys.
    """
    try:
        return read_guest_file(path.parent, path.name, _MAX_CONFIG_BYTES)
    except OSError:
        if has_guest_config(path):
            raise
        return None


def set_unreadable_config_aside(path: Path) -> None:
    """Move a config that the engine cannot read aside, for the next write to begin a new one. Only while no guest runs.

    Every start reads it, so one broken file would keep the guest from ever starting again. OpenClaw itself takes some
    that the engine does not, such as one with comments: what was in it waits for the guest beside the new one. A file
    the disk does not give (`OSError`) stays, for that can pass.
    """
    try:
        if (stored := stored_guest_config(path)) is None:
            return
        _ = preserve_guest_resources(path, {})
        # All of it, also what the platform replaces and an empty file: `agent_mcp_config.read_config` reads it as it is.
        _ = dumps(json_loads_object(stored), allow_nan=False)
    except ValueError:
        folder = os.open(path.parent, _DIRECTORY)
        try:
            set_aside(folder, folder, PurePosixPath(path.name))
        finally:
            os.close(folder)


def preserve_guest_resources(path: Path, generated: JsonObject) -> JsonObject:
    """Retain guest-owned config; generated platform records always win."""
    stored = stored_guest_config(path) or b"{}"
    previous = _GUEST_CONFIG.validate_json(stored, strict=True)
    result = _merge(_guest_owned(json_loads_object(stored)), generated)
    for section, key, entries in (
        ("mcp", "servers", previous.get("mcp", {}).get("servers", {})),
        ("skills", "entries", previous.get("skills", {}).get("entries", {})),
        ("plugins", "entries", previous.get("plugins", {}).get("entries", {})),
    ):
        managed_entries = json_object_from(json_object_from(generated.get(section)).get(key))
        if entries or managed_entries:
            result[section] = {**json_object_from(result.get(section)), key: {**entries, **managed_entries}}

    skill_load = previous.get("skills", {}).get("load", {})
    if "extraDirs" in skill_load:
        skills = json_object_from(result.get("skills"))
        managed_load = json_object_from(skills.get("load"))
        managed_dirs = str_list_from_row(managed_load.get("extraDirs"))
        custom_dirs = [_normalized_skill_dir(directory) for directory in skill_load["extraDirs"]]
        load: JsonObject = {**managed_load, "extraDirs": list(dict.fromkeys([*custom_dirs, *managed_dirs]))}
        result["skills"] = {**skills, "load": load}

    return result
