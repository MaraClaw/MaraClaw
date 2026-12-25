"""Storage path helpers."""

_WAYS_UP = (".", "..")


def normalize_storage_key(key: str) -> str:
    """Normalize a storage key: ``.`` and ``..`` segments are resolved and never climb above the start of the key.

    Callers normalize the path they were given, put an agent's or a company's prefix in front and normalize again, so
    the answer must mean the same behind a prefix. Whitespace is therefore trimmed after the segments are resolved,
    and never off a padded ``.. ``: that is a name, and trimming it would make it climb out of the prefix.
    """
    parts: list[str] = []
    for part in (key or "").replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                _ = parts.pop()
            continue
        parts.append(part)
    first, last = 0, len(parts)
    while first < last and parts[last - 1].isspace():
        last -= 1
    while first < last and parts[first].isspace():
        first += 1
    kept = parts[first:last]
    for end, trim in ((-1, str.rstrip), (0, str.lstrip)):
        if kept and (name := trim(kept[end])) not in _WAYS_UP:
            kept[end] = name
    return "/".join(kept)


def agent_storage_prefix(agent_id: str) -> str:
    return normalize_storage_key(agent_id)


def tenant_storage_prefix(tenant_id: str) -> str:
    return normalize_storage_key(f"enterprise_info_{tenant_id}")
