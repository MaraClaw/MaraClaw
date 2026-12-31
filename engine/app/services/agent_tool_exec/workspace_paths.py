from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Callable
from pathlib import Path

type NormalizeRelPathFn = Callable[[str], str]
type AllowedRootFn = Callable[..., tuple[Path, str]]
type CollapseFilenameFn = Callable[[str], str]
type NormalizeStorageKeyFn = Callable[[str], str]
type EnterpriseInfoPathCheck = Callable[[str], bool]


async def _get_agent_tenant_id(agent_id: uuid.UUID) -> str | None:
    """Resolve agent tenant id via DAO."""
    try:
        from app.dao.agent_dao import agent_dao

        agent = await agent_dao.get(agent_id)
        if agent and agent.tenant_id:
            return str(agent.tenant_id)
    except Exception:
        return None
    return None


def _agent_workspace_root(agent_id: uuid.UUID, *, workspace_root: Path) -> Path:
    return workspace_root / str(agent_id)


def _resolves_within_root(path: Path, root: Path) -> bool:
    """True when ``path`` resolves (following symlinks) to a location inside the resolved ``root``."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError, RuntimeError:
        return False


def _normalize_tool_rel_path(rel_path: str) -> str:
    normalized = unicodedata.normalize("NFC", (rel_path or "").strip()).replace("\\", "/")
    return re.sub(r"/+", "/", normalized).lstrip("./")


def _collapse_filename_for_match(name: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", name or "")).casefold()


def _allowed_root_for_tool_path(
    ws: Path,
    rel_path: str,
    tenant_id: str | None = None,
    *,
    workspace_root: Path,
    normalize_tool_rel_path: NormalizeRelPathFn,
    is_enterprise_info_path: EnterpriseInfoPathCheck,
) -> tuple[Path, str]:
    """The folder a tool path must stay in and the path below it; without a tenant id that is always the workspace."""
    normalized = normalize_tool_rel_path(rel_path)
    if tenant_id not in (None, "") and is_enterprise_info_path(normalized):
        sub = normalized[len("enterprise_info") :].lstrip("/")
        return (workspace_root / f"enterprise_info_{tenant_id}").resolve(), sub
    return ws.resolve(), normalized


def _resolve_tool_source_path(
    ws: Path,
    rel_path: str,
    tenant_id: str | None = None,
    *,
    allowed_root_for_tool_path: AllowedRootFn,
    collapse_filename_for_match: CollapseFilenameFn,
) -> Path:
    root, normalized = allowed_root_for_tool_path(ws, rel_path, tenant_id=tenant_id)
    candidate = (root / normalized).resolve() if normalized else root
    if not candidate.is_relative_to(root):
        raise ValueError("Access denied for this path")
    if candidate.exists():
        return candidate

    parent = candidate.parent
    if parent.exists():
        wanted = collapse_filename_for_match(candidate.name)
        escaped = False
        for sibling in parent.iterdir():
            if collapse_filename_for_match(sibling.name) != wanted:
                continue
            if _resolves_within_root(sibling, root):
                return sibling.resolve()
            escaped = True
        if escaped:
            raise ValueError("Access denied for this path")
    return candidate


def _resolve_tool_target_path(
    ws: Path,
    rel_path: str,
    tenant_id: str | None = None,
    *,
    allowed_root_for_tool_path: AllowedRootFn,
) -> Path:
    root, normalized = allowed_root_for_tool_path(ws, rel_path, tenant_id=tenant_id)
    candidate = (root / normalized).resolve() if normalized else root
    if not candidate.is_relative_to(root):
        raise ValueError("❌ Access denied.")
    return candidate


def _tool_storage_key(
    agent_id: uuid.UUID,
    rel_path: str,
    tenant_id: str | None = None,
    *,
    normalize_workspace_path_fn: NormalizeRelPathFn,
    normalize_tool_rel_path: NormalizeRelPathFn,
    is_enterprise_info_path: EnterpriseInfoPathCheck,
    normalize_storage_key_fn: NormalizeStorageKeyFn,
) -> tuple[str, str, bool]:
    """The storage key of a path, the path normalized, and whether it is a company path, which tools only read.

    Without a tenant id a company path lies in the agent's own folder, never in one that other companies reach.
    """
    normalized = normalize_workspace_path_fn(normalize_tool_rel_path(rel_path))
    is_enterprise = is_enterprise_info_path(normalized)
    if is_enterprise and tenant_id not in (None, ""):
        sub = normalized[len("enterprise_info") :].lstrip("/")
        key = f"enterprise_info_{tenant_id}/{sub}" if sub else f"enterprise_info_{tenant_id}"
        return normalize_storage_key_fn(key), normalized, True
    key = f"{agent_id}/{normalized}" if normalized else str(agent_id)
    return normalize_storage_key_fn(key), normalized, is_enterprise
