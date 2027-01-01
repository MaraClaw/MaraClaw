from pathlib import Path


class WorkspacePathError(ValueError):
    """Raised when a workspace-relative path escapes its allowed root."""


def resolve_path_within_root(
    root: Path,
    rel_path: str = "",
    *,
    allow_root: bool = True,
    label: str = "path",
) -> Path:
    root_resolved = root.resolve()
    normalized = (rel_path or "").strip()

    candidate = Path(normalized)
    if candidate.is_absolute():
        raise WorkspacePathError(f"Absolute {label} is not allowed")

    target = (root_resolved / candidate).resolve() if normalized else root_resolved
    try:
        _ = target.relative_to(root_resolved)
    except ValueError as exc:
        raise WorkspacePathError(f"Access denied for this {label}") from exc

    if not allow_root and target == root_resolved:
        raise WorkspacePathError(f"{label} must not resolve to the root directory")

    return target
