"""File management API routes for agent workspaces."""

import base64
import csv
import io
import mimetypes
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File as FastFile,
    HTTPException,
    Query,
    Request,
    UploadFile as UploadFileType,
    status,
)
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ValidationError, field_validator
from starlette.datastructures import Headers

from app.api.multipart_body import MULTIPART_OVERHEAD_BYTES, MultipartBodyRoute
from app.config import get_settings
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.documents import DocumentScope, DocumentType
from app.core.domain.users import UserRole
from app.core.logging import logger
from app.core.permissions import check_agent_access
from app.core.security import decode_access_token, get_current_user, load_user_from_access_token, security
from app.core.thread_slots import SlotsBusyError
from app.dao.skill_dao import skill_dao
from app.dao.workspace_dao import workspace_file_revision_dao
from app.db.session import connection_ctx, optional_connection_ctx
from app.records.agent import AgentRecord
from app.records.document_ocr_job import DocumentOcrAdmission
from app.records.user import UserRecord
from app.records.workspace import WorkspaceFileRevisionRecord
from app.schemas.content_response_files import (
    AgentSkillImportAcknowledgement,
    EnterpriseFileContent,
    EnterpriseFileEntry,
    FileLockAcknowledgement,
    FileOcrStatus,
    FilePathAcknowledgement,
    FilePreview,
    FilePreviewKind,
    FileRevisionResponse,
    FileUploadResponse,
    FileWriteAcknowledgement,
    NamedAgentSkillImportAcknowledgement,
    SpreadsheetFilePreview,
)
from app.schemas.file_pages import FileInfo, FileInfoPage, FileListingCursor, InstalledSkillInventory
from app.services import file_download_tickets, workspace_collaboration as workspace
from app.services.agent_workspace_quota import refresh_workspace_usage_after_delete
from app.services.auth_throttle import throttle_ticket_address, throttle_ticket_user
from app.services.document_parser import (
    MAX_INPUT_BYTES,
    PREVIEW_MAX_CHARS,
    OwnedDocumentInput,
    convert_document_input_async,
    extract_xlsx_sheets_input_async,
    format_parse_failure,
    needs_extraction,
    prepare_document_input,
    prepare_document_input_from_path,
    preview_kind,
    sheets_preview_text,
)
from app.services.document_parser.errors import DocumentParseError, DocumentTooLargeError, ScannedDocumentError
from app.services.document_sidecar import queue_ocr_for_scanned, sidecar_rel_options as _sidecar_rel_options
from app.services.file_storage_paths import (
    agent_storage_key as _agent_storage_key,
    enterprise_storage_key as _enterprise_storage_key,
    is_enterprise_visible_path,
    is_member_reachable,
    is_member_visible_path,
    member_path,
    require_member_visible_path,
    visible_storage_key as _visible_storage_key,
)
from app.services.focus_service import is_focus_file_path
from app.services.installed_skills import SkillsFolderNotDirectoryError, read_installed_skills
from app.services.openclaw_update_exclusion import guest_write_exclusion
from app.services.storage import (
    get_storage_backend,
    guess_content_type,
    materialized_local_path,
    normalize_storage_key,
)
from app.services.storage_runtime.base import (
    StorageBackend,
    StorageEntry,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    WriteCondition,
)
from app.services.storage_runtime.dir_page import DirPageRequest, collect_visible_page
from app.services.storage_runtime.disposition import content_disposition
from app.services.storage_runtime.file_stream import file_response, storage_response
from app.services.storage_runtime.skill_install import (
    SkillFilesConflictError,
    SkillFilesInvalidError,
    write_skill_files,
)
from app.services.storage_runtime.skill_journal import SkillReplacementBlockedError, import_exclusion
from app.services.workspace_collaboration import (
    acquire_edit_lock,
    content_hash,
    list_revisions,
    release_edit_lock,
)

settings = get_settings()
router = APIRouter(prefix="/agents/{agent_id}/files", tags=["files"])
_BINARY_SAMPLE_BYTES = 1024 * 1024


def _file_too_large(max_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail={
            "code": "file_too_large",
            "message": f"File is larger than the {max_bytes}-byte limit. Download it instead.",
            "max_bytes": max_bytes,
        },
    )


async def _read_bytes_within_limit(storage: StorageBackend, key: str) -> bytes:
    """A file's bytes, read within ``WORKSPACE_FILE_CONTENT_MAX_BYTES``; a larger file answers 413, never a cut-off body."""
    max_bytes = settings.WORKSPACE_FILE_CONTENT_MAX_BYTES
    try:
        return await storage.read_bytes_bounded(key, max_bytes)
    except StorageReadLimitExceededError as exc:
        raise _file_too_large(max_bytes) from exc


async def _read_text_within_limit(storage: StorageBackend, key: str) -> str:
    """A file's text, read within ``WORKSPACE_FILE_CONTENT_MAX_BYTES``; a larger file answers 413, never a cut-off body."""
    return (await _read_bytes_within_limit(storage, key)).decode("utf-8", errors="replace")


async def _fresh_agent_authority(
    current_user: UserRecord, agent: AgentRecord
) -> tuple[UserRecord, AgentRecord, PermissionAccessLevel]:
    from app.api.skills import _fresh_import_actor

    actor = await _fresh_import_actor(current_user)
    fresh_agent, level = await check_agent_access(actor, agent.id, fresh=True)
    if fresh_agent.tenant_id != agent.tenant_id:
        raise HTTPException(403, "Agent membership changed during operation")
    return actor, fresh_agent, level


async def _persist_workspace_revision(
    current_user: UserRecord,
    agent: AgentRecord,
    *,
    path: str,
    operation: str,
    before_content: str | None,
    after_content: str | None,
    session_id: str | None = None,
    merge_user_autosave: bool = False,
    content_omitted: bool = False,
    source_revision: WorkspaceFileRevisionRecord | None = None,
) -> WorkspaceFileRevisionRecord | None:
    async with optional_connection_ctx() as conn:
        actor = current_user
        if conn is not None:
            actor, _, level = await _fresh_agent_authority(current_user, agent)
            if (
                operation in {"delete", "delete_unconfirmed"}
                and level != PermissionAccessLevel.MANAGE
                and actor.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN, "super_admin")
            ):
                raise HTTPException(403, "Only agent managers or admins can delete files")
        if source_revision is not None:
            fresh_revision = await workspace_file_revision_dao.get_for_agent(source_revision.id, agent.id)
            if (
                fresh_revision is None
                or fresh_revision.path != source_revision.path
                or fresh_revision.after_content != source_revision.after_content
            ):
                raise HTTPException(409, "Revision changed during restore")
        saved = await workspace.record_revision(
            agent_id=agent.id,
            actor_type="user",
            actor_id=actor.id,
            path=path,
            operation=operation,
            before_content=before_content,
            after_content=after_content,
            session_id=session_id,
            merge_user_autosave=merge_user_autosave,
            content_omitted=content_omitted,
        )
        _forget_workspace_context(agent.id, path)
    return saved


def _forget_workspace_context(agent_id: uuid.UUID, path: str) -> None:
    from app.api.background_tasks import schedule_background_task
    from app.services.agent_context_cache import invalidate_for_workspace_paths

    schedule_background_task(invalidate_for_workspace_paths(agent_id, path), "invalidate workspace context")


async def _write_text_if_match(storage: StorageBackend, key: str, data: FileWrite) -> bool:
    """Write the editor's text; False when the file is no longer the version ``expected_version_token`` names."""
    token = data.expected_version_token
    written = await storage.write_bytes_if_match(
        key,
        data.content.encode("utf-8"),
        condition=WriteCondition(version_token=token) if token is not None else None,
        content_type="text/plain; charset=utf-8",
    )
    return written.ok


async def _write_workspace_file(
    current_user: UserRecord,
    agent: AgentRecord,
    path: str,
    data: FileWrite,
    *,
    operation: str = "write",
    source_revision: WorkspaceFileRevisionRecord | None = None,
) -> workspace.WorkspaceWriteResult:
    normalized = workspace.normalize_workspace_path(path)
    if not normalized:
        return workspace.WorkspaceWriteResult(False, normalized, "Missing file path")
    storage = workspace.get_storage_backend()
    storage_key = normalize_storage_key(f"{agent.id}/{normalized}")
    before = (
        await workspace.read_revision_text(storage, storage_key)
        if await storage.exists(storage_key)
        else workspace.RevisionText()
    )
    if not await _write_text_if_match(storage, storage_key, data):
        return workspace.WorkspaceWriteResult(False, normalized, f"Conflict detected while writing {normalized}")
    revision = await _persist_workspace_revision(
        current_user,
        agent,
        path=normalized,
        operation=operation,
        before_content=before.text,
        after_content=data.content,
        session_id=data.session_id,
        merge_user_autosave=data.autosave,
        content_omitted=before.omitted,
        source_revision=source_revision,
    )
    return workspace.WorkspaceWriteResult(
        True,
        normalized,
        f"Written to {normalized} ({len(data.content)} chars)",
        revision_id=str(revision.id) if revision else None,
    )


async def _delete_workspace_file(
    current_user: UserRecord, agent: AgentRecord, path: str, token: str | None
) -> workspace.WorkspaceWriteResult:
    normalized = workspace.normalize_workspace_path(path)
    storage = workspace.get_storage_backend()
    storage_key = normalize_storage_key(f"{agent.id}/{normalized}")
    storage_is_file = await storage.is_file(storage_key)
    storage_is_dir = await storage.is_dir(storage_key)
    # A socket or named pipe on local disk is neither a file nor a folder.
    if not storage_is_file and not storage_is_dir and not await storage.exists(storage_key):
        return workspace.WorkspaceWriteResult(False, normalized, f"File not found: {normalized}")
    before = await workspace.read_revision_text(storage, storage_key) if storage_is_file else workspace.RevisionText()
    operation = "delete"
    async with workspace.workspace_locks(agent.id, [normalized]):
        if storage_is_dir:
            outcome = await workspace.delete_storage_tree(storage, storage_key)
            failure = workspace.tree_failure(agent.id, "deleting", normalized, outcome)
        else:
            outcome = await workspace.delete_storage_file(storage, storage_key, token)
            failure = workspace.delete_failure(normalized, outcome)
        if not outcome.done:
            if outcome.unconfirmed:
                operation = "delete_unconfirmed"
            elif outcome.error is not None:
                # Storage says every file of the failed call is still there, so there is no history to write.
                _forget_workspace_context(agent.id, normalized)
                raise outcome.error
            elif failure is not None:
                return failure
    revision = await _persist_workspace_revision(
        current_user,
        agent,
        path=normalized,
        operation=operation,
        before_content=before.text,
        after_content=None,
        content_omitted=before.omitted,
    )
    if outcome.error is not None:
        raise outcome.error
    if failure is not None:
        return failure
    return workspace.WorkspaceWriteResult(
        True, normalized, f"Deleted {normalized}", revision_id=str(revision.id) if revision else None
    )


class FileContent(BaseModel):
    """A file read in full. ``binary`` marks bytes that are not UTF-8: ``content`` then only describes the file."""

    path: str
    content: str
    version_token: str | None = None
    size: int
    binary: bool = False


class FileWrite(BaseModel):
    content: str
    autosave: bool = False
    session_id: str | None = None
    expected_version_token: str | None = None

    @field_validator("content")
    @classmethod
    def _content_within_limit(cls, content: str) -> str:
        if len(content.encode("utf-8")) > settings.WORKSPACE_FILE_CONTENT_MAX_BYTES:
            raise ValueError(f"Content is larger than the {settings.WORKSPACE_FILE_CONTENT_MAX_BYTES}-byte file limit")
        return content


class FileLockBody(BaseModel):
    path: str
    session_id: str | None = None


class RestoreRevisionBody(BaseModel):
    revision_id: uuid.UUID
    expected_version_token: str | None = None


TEXT_PREVIEW_EXTENSIONS = {
    ".bat",
    ".bash",
    ".c",
    ".cfg",
    ".clj",
    ".cpp",
    ".cs",
    ".css",
    ".dart",
    ".env",
    ".go",
    ".h",
    ".hpp",
    ".ini",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".kts",
    ".less",
    ".lua",
    ".m",
    ".mm",
    ".php",
    ".pl",
    ".pm",
    ".properties",
    ".py",
    ".r",
    ".rb",
    ".rs",
    ".sass",
    ".scala",
    ".scss",
    ".sh",
    ".sql",
    ".swift",
    ".toml",
    ".ts",
    ".tsx",
    ".vue",
    ".xml",
    ".yaml",
    ".yml",
    ".zsh",
}

TEXT_PREVIEW_FILENAMES = {
    ".dockerignore",
    ".env",
    ".env.example",
    ".gitignore",
    ".npmrc",
    ".prettierrc",
    "dockerfile",
    "makefile",
}


def _agent_base_dir(agent_id: uuid.UUID) -> Path:
    local_root = settings.STORAGE_LOCAL_ROOT or settings.AGENT_DATA_DIR
    return Path(local_root) / str(agent_id)


async def _require_agent_file_delete_access(
    current_user: UserRecord,
    agent_id: uuid.UUID,
) -> AgentRecord:
    """Allow destructive workspace file operations only for managers/admins."""
    _agent, access_level = await check_agent_access(current_user, agent_id)
    if access_level == PermissionAccessLevel.MANAGE or current_user.role in (
        UserRole.PLATFORM_ADMIN,
        UserRole.ORG_ADMIN,
        "super_admin",
    ):
        return _agent
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only agent managers or admins can delete files",
    )


async def _require_listable_directory(storage: StorageBackend, storage_key: str, *, lenient: bool) -> bool:
    """Return whether ``storage_key`` can be listed; 400 for a file, and 404 for a missing path unless ``lenient``."""
    if await storage.is_dir(storage_key):
        return True
    if await storage.exists(storage_key):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path is not a directory")
    if not lenient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Path not found")
    return False


def _enterprise_info_row() -> FileInfo:
    return FileInfo(name="enterprise_info", path="enterprise_info", is_dir=True)


def _is_listed(entry: StorageEntry, *, at_root: bool) -> bool:
    if entry.name == ".gitkeep":
        return False
    return not (
        at_root
        and (
            entry.name.lower() in {"focus.md", "agenda.md"}
            or entry.name == "enterprise_info"
            or not is_member_visible_path(entry.name)
        )
    )


def _file_info(entry: StorageEntry, agent_id: uuid.UUID, enterprise_root: str | None) -> FileInfo:
    """Map one listing entry; ``enterprise_root`` is the tenant storage prefix when listing ``enterprise_info/``."""
    if enterprise_root is not None:
        rel = str(Path(entry.key).relative_to(enterprise_root))
        rel_path = f"enterprise_info/{rel}" if rel != "." else "enterprise_info"
    else:
        rel_path = str(Path(entry.key).relative_to(str(agent_id)))
    return FileInfo(
        name=entry.name,
        path=rel_path,
        is_dir=entry.is_dir,
        size=entry.size,
        modified_at=entry.modified_at,
        version_token=_entry_version_token(entry),
        url=f"/api/agents/{agent_id}/files/download?path={rel_path}" if not entry.is_dir else None,
    )


@router.get("/", response_model=list[FileInfo])
async def list_files(
    agent_id: uuid.UUID, path: str = "", current_user: UserRecord = Depends(get_current_user)
) -> list[FileInfo]:
    """List files and directories in an agent's file system."""
    _ = await check_agent_access(current_user, agent_id)
    storage = get_storage_backend()
    storage_key, is_enterprise = _visible_storage_key(agent_id, path, current_user.tenant_id)
    normalized_path = (path or "").strip().strip("/")
    lenient = normalized_path == "" or (is_enterprise and normalized_path == "enterprise_info")
    listable = await _require_listable_directory(storage, storage_key, lenient=lenient)

    items: list[FileInfo] = []
    if not path and current_user.tenant_id:
        items.append(_enterprise_info_row())
    entries = await storage.list_dir(storage_key) if listable else []
    enterprise_root = f"enterprise_info_{current_user.tenant_id}" if is_enterprise else None
    at_agent_root = storage_key == _agent_storage_key(agent_id)
    items.extend(
        _file_info(entry, agent_id, enterprise_root) for entry in entries if _is_listed(entry, at_root=at_agent_root)
    )
    return items


@router.get("/page", response_model=FileInfoPage)
async def list_files_page(
    agent_id: uuid.UUID,
    path: str = "",
    limit: int = Query(100, ge=1, le=200),
    cursor: str | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> FileInfoPage:
    """One page of a directory in key order, so a large folder is never read whole.

    ``limit`` counts storage rows; the synthetic ``enterprise_info`` row leads the first root page in addition to it.
    ``next_cursor`` is present exactly when another visible row follows, and is only valid for this agent and path.
    """
    _ = await check_agent_access(current_user, agent_id)
    position = FileListingCursor.decode(cursor) if cursor is not None else None
    storage = get_storage_backend()
    storage_key, is_enterprise = _visible_storage_key(agent_id, path, current_user.tenant_id)
    if position is not None:
        position.require_scope(agent_id, storage_key)
    at_agent_root = storage_key == _agent_storage_key(agent_id)
    listable = await _require_listable_directory(
        storage,
        storage_key,
        lenient=at_agent_root or storage_key == _enterprise_storage_key(str(current_user.tenant_id)),
    )
    items: list[FileInfo] = []
    if position is None and at_agent_root and current_user.tenant_id:
        items.append(_enterprise_info_row())
    next_cursor: str | None = None
    if listable:
        request = DirPageRequest(storage_key, limit, position.after if position is not None else "")
        page = await collect_visible_page(storage, request, lambda entry: _is_listed(entry, at_root=at_agent_root))
        enterprise_root = f"enterprise_info_{current_user.tenant_id}" if is_enterprise else None
        items.extend(_file_info(entry, agent_id, enterprise_root) for entry in page.entries)
        if page.next_after is not None:
            next_cursor = FileListingCursor(
                version=1, agent_id=agent_id, scope=FileListingCursor.scope_of(storage_key), after=page.next_after
            ).encode()
    return FileInfoPage(items=items, next_cursor=next_cursor)


@router.get("/installed-skills", response_model=InstalledSkillInventory)
async def list_installed_skills(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> InstalledSkillInventory:
    """The skills chat offers as mentions: one listing of ``skills/`` and an entry-point check per folder."""
    _ = await check_agent_access(current_user, agent_id)
    try:
        return await read_installed_skills(get_storage_backend(), agent_id)
    except SkillsFolderNotDirectoryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path is not a directory") from exc


@router.get("/content", response_model=FileContent)
async def read_file(
    agent_id: uuid.UUID, path: str, current_user: UserRecord = Depends(get_current_user)
) -> FileContent:
    """Read the content of a file."""
    _ = await check_agent_access(current_user, agent_id)
    path = member_path(path)
    if is_focus_file_path(path):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Focus is stored in the system database. Use the Focus API.",
        )
    storage = get_storage_backend()
    key, _ = _visible_storage_key(agent_id, path, current_user.tenant_id)
    try:
        snapshot = await storage.read_snapshot_bounded(key, settings.WORKSPACE_FILE_CONTENT_MAX_BYTES)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found") from exc
    except StorageReadLimitExceededError as exc:
        raise _file_too_large(exc.max_bytes) from exc
    except StorageReadChangedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="File changed while it was being read"
        ) from exc

    data, version_token = snapshot.data, snapshot.version.token
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return FileContent(
            path=path,
            content=f"[Binary file: {Path(path).name}, {len(data)} bytes]",
            version_token=version_token,
            size=len(data),
            binary=True,
        )
    return FileContent(path=path, content=content, version_token=version_token, size=len(data))


def _entry_version_token(entry: StorageEntry) -> str | None:
    token = entry.version_id or entry.etag or entry.content_hash
    if token:
        return token
    if entry.is_dir:
        return None
    if entry.modified_at or entry.size:
        return f"{entry.modified_at}:{entry.size}"
    return None


def _file_kind(path: str) -> FilePreviewKind:
    file_path = Path(path)
    ext = file_path.suffix.lower()
    name = file_path.name.lower()
    if ext in {".md", ".markdown"}:
        return "markdown"
    if ext == ".csv":
        return "csv"
    if ext in {".html", ".htm"}:
        return "html"
    office_kind = preview_kind(file_path.name)
    if office_kind is not None:
        return office_kind
    if ext in {".txt", ".log", ".json"} or ext in TEXT_PREVIEW_EXTENSIONS or name in TEXT_PREVIEW_FILENAMES:
        return "text"
    if ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}:
        return "image"
    return "binary"


def _find_companion_text_preview(target: Path) -> Path | None:
    candidates = (
        target.with_suffix(".md"),
        target.with_suffix(".txt"),
        Path(f"{target}.md"),
    )
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def _preview_failure(exc: DocumentParseError | OSError) -> str:
    detail = format_parse_failure(exc) if isinstance(exc, DocumentParseError) else str(exc)[:200]
    return f"Preview extraction failed: {detail}"


async def _extract_document_text(source: OwnedDocumentInput, filename: str) -> str:
    """Best-effort rich document text extraction for lightweight previews; the parser takes ``source`` over."""
    try:
        return await convert_document_input_async(source, filename, max_output_chars=PREVIEW_MAX_CHARS)
    except (DocumentParseError, OSError) as exc:
        return _preview_failure(exc)


async def _oversize_preview_text(storage: StorageBackend, key: str) -> str | None:
    """Failure text for an object past the parser limit, decided from metadata before any copy is made."""
    try:
        _ = await storage.get_version_bounded(key, MAX_INPUT_BYTES)
    except StorageReadLimitExceededError as exc:
        error = DocumentTooLargeError("too large", size_bytes=exc.size_bytes)
        return f"Preview extraction failed: {format_parse_failure(error)}"
    return None


async def _extract_stored_document_text(storage: StorageBackend, key: str, filename: str) -> str:
    oversize = await _oversize_preview_text(storage, key)
    if oversize is not None:
        return oversize
    with ExitStack() as stack:
        async with materialized_local_path(key) as target:
            try:
                source = stack.enter_context(await prepare_document_input_from_path(target))
            except (DocumentParseError, OSError) as exc:
                return _preview_failure(exc)
        return await _extract_document_text(source, filename)


async def _binary_preview_parts(storage: StorageBackend, key: str) -> tuple[int, bytes]:
    """Size from metadata and a sample read; an object past one sample is never read, so it has no sample."""
    try:
        size = (await storage.get_version_bounded(key, _BINARY_SAMPLE_BYTES)).size
        return size, await storage.read_bytes_bounded(key, _BINARY_SAMPLE_BYTES)
    except StorageReadLimitExceededError as exc:
        return exc.size_bytes, b""


def _companion_rel_candidates(path: str) -> list[str]:
    file_path = Path(path)
    return [
        str(file_path.with_suffix(".md")).replace("\\", "/"),
        str(file_path.with_suffix(".txt")).replace("\\", "/"),
        f"{path}.md",
    ]


async def _extract_office_markdown(source: OwnedDocumentInput, filename: str) -> str | None:
    try:
        text = await convert_document_input_async(source, filename)
    except ScannedDocumentError:
        raise
    except DocumentParseError:
        return None
    return text or None


async def _persist_office_sidecar(
    storage: StorageBackend,
    make_key: Callable[[str], str | None],
    office_rel: str,
    filename: str,
    source: OwnedDocumentInput,
) -> str | None:
    """Parse in isolation and store `{stem}.md` under the real storage key.

    Names come from ``filename``, not from a materialized copy (S3 uses a
    random temp-file stem). An existing file is never replaced. A scanned PDF raises
    ``ScannedDocumentError``: it has no text to store yet. The parser takes ``source`` over.
    """
    text = await _extract_office_markdown(source, filename)
    if text in (None, ""):
        return None
    for rel in _sidecar_rel_options(office_rel, filename):
        key = make_key(rel)
        if key is None:
            continue
        written = await storage.create_bytes_if_absent(
            key, text.encode("utf-8"), content_type="text/plain; charset=utf-8"
        )
        if written.ok:
            return rel
    logger.info(f"[Files] Skip sidecar for {filename}: same-stem markdown already exists")
    return None


async def _sidecar_or_queue_ocr(
    storage: StorageBackend,
    make_key: Callable[[str], str | None],
    office_rel: str,
    filename: str,
    source: OwnedDocumentInput,
    *,
    agent_id: uuid.UUID | None,
    tenant_id: uuid.UUID | None,
) -> tuple[str | None, FileOcrStatus | None]:
    """The sidecar path of an uploaded document, or what became of the OCR job of a scanned PDF.

    ``queued`` is a job queued now or already active for these bytes; ``capacity`` is no job, because the owner
    already holds its limit of scans. Neither is set when the job could not be queued, nor when the text could not be
    read or saved: the original is already stored, so the upload does not fail over it, and a reader parses it on demand.
    """
    try:
        return await _persist_office_sidecar(storage, make_key, office_rel, filename, source), None
    except ScannedDocumentError:
        original_key = make_key(office_rel)
        if original_key is None:
            return None, None
        admission = await queue_ocr_for_scanned(
            scope=DocumentScope.AGENT if agent_id is not None else DocumentScope.ENTERPRISE,
            agent_id=agent_id,
            tenant_id=tenant_id,
            storage_key=original_key,
            sidecar_keys=[
                key for rel in _sidecar_rel_options(office_rel, filename) if (key := make_key(rel)) is not None
            ],
            filename=filename,
            content_sha256=source.sha256,
            size_bytes=source.size_bytes,
        )
        if admission is None:
            return None, None
        return None, "capacity" if admission == DocumentOcrAdmission.CAPACITY else "queued"
    except Exception as error:
        logger.error(f"[Files] Stored {office_rel} without its text: {type(error).__name__}: {error}")
        return None, None


async def _read_storage_companion(
    storage: StorageBackend,
    make_key: Callable[[str], str],
    path: str,
) -> tuple[str | None, str | None]:
    for rel in _companion_rel_candidates(path):
        key = make_key(rel)
        try:
            if not await storage.is_file(key):
                continue
            content = await _read_text_within_limit(storage, key)
        except SlotsBusyError:
            raise
        except OSError, UnicodeError, HTTPException:
            continue
        if content:
            return content, rel
    return None, None


def _is_agent_workspace_upload_rel(rel: str) -> bool:
    return rel in {"workspace", "skills"} or rel.startswith(("workspace/", "skills/"))


def _preview_text(text: str) -> str:
    if len(text) <= PREVIEW_MAX_CHARS:
        return text
    return text[:PREVIEW_MAX_CHARS] + f"\n\n...[truncated, {len(text)} chars total]"


def _preview_companion_path(companion: Path | None, agent_id: uuid.UUID, path: str) -> str | None:
    if companion is None or path.startswith("enterprise_info"):
        return None
    try:
        return str(companion.resolve().relative_to(_agent_base_dir(agent_id).resolve()))
    except ValueError:
        return companion.name


def _detect_csv_delimiter(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()][:10]
    if not lines:
        return ","
    candidates = [",", "，", ";", "\t", "|"]
    delimiter = ","
    score = 0
    for candidate in candidates:
        candidate_score = sum(line.count(candidate) for line in lines)
        if candidate_score > score:
            delimiter = candidate
            score = candidate_score
    return delimiter


def _parse_csv_rows(text: str) -> list[list[str]]:
    delimiter = _detect_csv_delimiter(text)
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    normalized: list[list[str]] = []
    for row in rows[:500]:
        values = list(row)
        while values and not str(values[-1] or "").strip():
            _ = values.pop()
        if values:
            normalized.append(values)
    return normalized


@router.get("/preview", response_model=dict[str, object])
async def preview_file(
    agent_id: uuid.UUID, path: str, current_user: UserRecord = Depends(get_current_user)
) -> FilePreview:
    """Return a browser-friendly preview payload for Workspace files."""
    _ = await check_agent_access(current_user, agent_id)
    storage = get_storage_backend()
    key, _ = _visible_storage_key(agent_id, path, current_user.tenant_id)
    if not await storage.is_file(key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    kind = _file_kind(path)
    mime_type = mimetypes.guess_type(Path(path).name)[0] or "application/octet-stream"
    download_url = f"/api/agents/{agent_id}/files/download?path={path}"

    if kind is DocumentType.PDF:
        return {
            "path": path,
            "kind": kind,
            "mime_type": mime_type,
            "url": download_url,
            "download_url": download_url,
        }
    if kind is DocumentType.XLSX:
        try:
            oversize = await _oversize_preview_text(storage, key)
            if oversize is not None:
                return {
                    "path": path,
                    "kind": kind,
                    "mime_type": mime_type,
                    "text": oversize,
                    "download_url": download_url,
                }
            with ExitStack() as stack:
                async with materialized_local_path(key) as target:
                    snapshot = stack.enter_context(await prepare_document_input_from_path(target))
                sheets: list[dict[str, object]] | None = None
                sheets_error = ""
                try:
                    with await snapshot.share() as shared:
                        sheets = await extract_xlsx_sheets_input_async(shared, Path(path).name)
                except DocumentParseError as exc:
                    sheets_error = f"Preview extraction failed: {format_parse_failure(exc)}"
                companion_content, companion_rel = await _read_storage_companion(
                    storage,
                    lambda rel: _visible_storage_key(agent_id, rel, current_user.tenant_id)[0],
                    path,
                )
                if companion_content not in (None, ""):
                    text = _preview_text(companion_content)
                elif sheets is not None and sheets:
                    text = sheets_preview_text(sheets, PREVIEW_MAX_CHARS)
                else:
                    text = await _extract_document_text(snapshot, Path(path).name)
                    if text.startswith("Preview extraction failed") and sheets_error:
                        text = sheets_error
            payload: SpreadsheetFilePreview = {
                "path": path,
                "kind": kind,
                "mime_type": mime_type,
                "text": text,
                "download_url": download_url,
            }
            if sheets is not None:
                payload["sheets"] = sheets
            if companion_rel is not None and not path.startswith("enterprise_info"):
                payload["companion_path"] = companion_rel
            return payload
        except SlotsBusyError:
            raise
        except Exception as exc:
            return {
                "path": path,
                "kind": kind,
                "mime_type": mime_type,
                "text": f"Preview extraction failed: {str(exc)[:200]}",
                "download_url": download_url,
            }
    if kind is DocumentType.DOCX or kind is DocumentType.PPTX:
        companion_content, companion_rel = await _read_storage_companion(
            storage,
            lambda rel: _visible_storage_key(agent_id, rel, current_user.tenant_id)[0],
            path,
        )
        if companion_content not in (None, ""):
            extracted_text = _preview_text(companion_content)
        else:
            extracted_text = await _extract_stored_document_text(storage, key, Path(path).name)
        return {
            "path": path,
            "kind": kind,
            "mime_type": mime_type,
            "text": extracted_text,
            "companion_path": companion_rel
            if companion_rel not in (None, "") and not path.startswith("enterprise_info")
            else None,
            "download_url": download_url,
        }
    if kind in ("markdown", "html", "text"):
        content = await _read_text_within_limit(storage, key)
        return {
            "path": path,
            "kind": kind,
            "mime_type": mime_type,
            "content": content or "",
            "content_hash": content_hash(content or ""),
            "download_url": download_url,
        }
    if kind == "csv":
        content = await _read_text_within_limit(storage, key)
        rows = _parse_csv_rows(content)
        return {
            "path": path,
            "kind": kind,
            "mime_type": mime_type,
            "content": content,
            "content_hash": content_hash(content),
            "rows": rows[:500],
            "download_url": download_url,
        }

    size, sample = await _binary_preview_parts(storage, key)
    return {
        "path": path,
        "kind": kind,
        "mime_type": mime_type,
        "size": size,
        "base64_sample": base64.b64encode(sample).decode("ascii"),
        "download_url": download_url,
    }


async def _downloadable_storage_key(agent_id: uuid.UUID, path: str, tenant_id: uuid.UUID | None) -> str:
    storage = get_storage_backend()
    key, _ = _visible_storage_key(agent_id, path, tenant_id)
    if not await storage.is_file(key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    return key


async def _download_response(key: str, path: str, inline: bool, request_headers: Headers) -> Response:
    storage = get_storage_backend()
    filename = Path(path).name
    presigned = await storage.presign_download_url(key, filename=filename, inline=inline)
    if presigned not in (None, ""):
        return Response(
            status_code=302,
            headers={"Location": presigned},
        )
    media_type = guess_content_type(filename)
    headers = {"Content-Disposition": content_disposition(filename, "inline" if inline else "attachment")}
    if (opened := await storage.open_local_file(key)) is not None:
        # Serve the descriptor an O_NOFOLLOW walk opened: a link the guest swaps in after the checks is refused.
        stream, info = opened
        return file_response(request_headers, stream, info, media_type=media_type, headers=headers)
    version = await storage.get_version(key)
    if not version.exists or version.is_dir:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    try:
        return await storage_response(storage, key, version, media_type=media_type, headers=headers)
    except FileNotFoundError, StorageReadChangedError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found") from None


@router.post(
    "/download-ticket",
    response_model=file_download_tickets.DownloadTicketResponse,
    dependencies=[Depends(throttle_ticket_address)],
)
async def create_download_ticket(
    agent_id: uuid.UUID,
    body: file_download_tickets.DownloadTicketRequest,
    response: Response,
    current_user: UserRecord = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> file_download_tickets.DownloadTicketResponse:
    """Mint a single-use ticket so browsers can download without a session JWT in the URL."""
    await throttle_ticket_user(current_user.id)
    _ = await check_agent_access(current_user, agent_id, fresh=True)
    _ = await _downloadable_storage_key(agent_id, body.path, current_user.tenant_id)
    payload = decode_access_token(credentials.credentials)
    result = await file_download_tickets.create(
        current_user, agent_id, body.path, body.inline, payload["exp"], payload["gen"]
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/download")
async def download_file(
    request: Request,
    agent_id: uuid.UUID,
    path: str,
    inline: bool = False,
    ticket: str = "",
    credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)),
) -> Response:
    """Download / serve a file from the agent workspace (browser-friendly).

    Auth via Bearer header OR a single-use `ticket` from `POST /download-ticket`. Bearer wins when both are sent.
    """
    if credentials is not None:
        user = await load_user_from_access_token(
            credentials.credentials,
            require_active=True,
            enforce_password_change=True,
        )
        _ = await check_agent_access(user, agent_id)
    elif ticket:
        binding = await file_download_tickets.redeem(ticket)
        user = await file_download_tickets.authorize_binding(binding, agent_id=agent_id, path=path, inline=inline)
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    key = await _downloadable_storage_key(agent_id, path, user.tenant_id)
    return await _download_response(key, path, inline, request.headers)


@router.put("/content", response_model=dict[str, object], dependencies=[Depends(guest_write_exclusion)])
async def write_file(
    agent_id: uuid.UUID,
    path: str,
    data: FileWrite,
    current_user: UserRecord = Depends(get_current_user),
) -> FileWriteAcknowledgement:
    """Write content to a file (create or overwrite)."""
    agent, _ = await check_agent_access(current_user, agent_id)
    path = member_path(path)
    if is_focus_file_path(path):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Focus is stored in the system database. Use the Focus API.",
        )
    require_member_visible_path(agent_id, path)
    if is_enterprise_visible_path(path):
        if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
            raise HTTPException(status_code=403, detail="Only admins can edit enterprise knowledge base")
        if path == "enterprise_info":
            raise HTTPException(status_code=400, detail="Cannot overwrite enterprise_info root")
        key, _ = _visible_storage_key(agent_id, path, current_user.tenant_id)
        await _write_company_file(current_user, key, path, data)
        return {"status": "ok", "path": path, "revision_id": None}

    result = await _write_workspace_file(
        current_user,
        agent,
        path,
        data,
        operation="autosave" if data.autosave else "write",
    )
    if not result.ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result.message)
    return {"status": "ok", "path": result.path, "revision_id": result.revision_id}


@router.post("/locks", response_model=None)
async def lock_file(
    agent_id: uuid.UUID,
    data: FileLockBody,
    current_user: UserRecord = Depends(get_current_user),
) -> FileLockAcknowledgement:
    """Acquire or refresh a short-lived human editing lock for a file."""
    _ = await check_agent_access(current_user, agent_id)
    path = member_path(data.path)
    if is_focus_file_path(path):
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="Focus is stored in the system database.")
    require_member_visible_path(agent_id, path)
    async with optional_connection_ctx():
        lock = await acquire_edit_lock(
            agent_id=agent_id,
            path=path,
            user_id=current_user.id,
            session_id=data.session_id,
        )
    return {"status": "ok", "path": lock.path, "expires_at": lock.expires_at.isoformat()}


@router.delete("/locks", response_model=None)
async def unlock_file(
    agent_id: uuid.UUID, path: str, current_user: UserRecord = Depends(get_current_user)
) -> FilePathAcknowledgement:
    """Release the current user's edit lock for a file."""
    _ = await check_agent_access(current_user, agent_id)
    path = member_path(path)
    require_member_visible_path(agent_id, path)
    await release_edit_lock(agent_id=agent_id, path=path, user_id=current_user.id)
    return {"status": "ok", "path": path}


@router.get("/revisions", response_model=list[dict[str, object]])
async def get_file_revisions(
    agent_id: uuid.UUID, path: str, current_user: UserRecord = Depends(get_current_user)
) -> list[FileRevisionResponse]:
    """List version history for the currently opened Workspace file."""
    _ = await check_agent_access(current_user, agent_id)
    path = member_path(path)
    if is_focus_file_path(path):
        return []
    require_member_visible_path(agent_id, path)
    if is_enterprise_visible_path(path):
        return []
    revisions = await list_revisions(agent_id=agent_id, path=path)
    return [
        {
            "id": str(rev.id),
            "path": rev.path,
            "operation": rev.operation,
            "actor_type": rev.actor_type,
            "actor_id": str(rev.actor_id) if rev.actor_id else None,
            "session_id": rev.session_id,
            "before_content": rev.before_content,
            "after_content": rev.after_content,
            "content_omitted": rev.content_omitted,
            "created_at": rev.created_at.isoformat() if rev.created_at else None,
            "updated_at": rev.updated_at.isoformat() if rev.updated_at else None,
        }
        for rev in revisions
    ]


@router.post("/restore", response_model=dict[str, object], dependencies=[Depends(guest_write_exclusion)])
async def restore_file_revision(
    agent_id: uuid.UUID,
    data: RestoreRevisionBody,
    current_user: UserRecord = Depends(get_current_user),
) -> FileWriteAcknowledgement:
    """Restore a file to a previous revision's after-content."""
    agent, _ = await check_agent_access(current_user, agent_id)
    revision = await workspace_file_revision_dao.get_for_agent(data.revision_id, agent_id)
    if not revision:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Revision not found")
    require_member_visible_path(agent_id, revision.path)
    if revision.after_content is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Cannot restore this revision: its content was not stored because the file was binary or too large"
                if revision.content_omitted
                else "Cannot restore an empty/deleted revision"
            ),
        )
    try:
        restore = FileWrite(content=revision.after_content, expected_version_token=data.expected_version_token)
    except ValidationError as exc:
        raise _file_too_large(settings.WORKSPACE_FILE_CONTENT_MAX_BYTES) from exc

    restored = await _write_workspace_file(
        current_user,
        agent,
        revision.path,
        restore,
        operation="restore",
        source_revision=revision,
    )
    if not restored.ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=restored.message)
    return {"status": "ok", "path": revision.path, "revision_id": restored.revision_id}


@router.delete("/content", response_model=None, dependencies=[Depends(guest_write_exclusion)])
async def delete_file(
    agent_id: uuid.UUID,
    path: str,
    expected_version_token: str | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> FilePathAcknowledgement:
    """Delete a file."""
    agent = await _require_agent_file_delete_access(current_user, agent_id)
    path = member_path(path)
    if is_focus_file_path(path):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Focus is stored in the system database. Use the Focus API.",
        )
    if not path:
        raise HTTPException(status_code=400, detail="Cannot delete the workspace root")
    require_member_visible_path(agent_id, path)
    if is_enterprise_visible_path(path):
        if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
            raise HTTPException(status_code=403, detail="Only admins can delete enterprise knowledge base files")
        if path == "enterprise_info":
            raise HTTPException(status_code=400, detail="Cannot delete enterprise_info root")
        key, _ = _visible_storage_key(agent_id, path, current_user.tenant_id)
        await _delete_company_path(current_user, key, path, expected_version_token)
        return {"status": "ok", "path": path}
    result = await _delete_workspace_file(
        current_user,
        agent,
        path,
        expected_version_token,
    )
    if not result.ok:
        if result.message.startswith("File not found"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result.message)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result.message)
    await refresh_workspace_usage_after_delete(agent)
    return {"status": "ok", "path": path}


def _skill_file_keys(agent_id: uuid.UUID, folder_name: str, paths: Iterable[str]) -> list[str]:
    """Storage keys for a skill's files, all under ``skills/<folder_name>/``; refuses the import before any write."""
    if folder_name in ("", ".", "..") or any(char in folder_name for char in "/\\\x00"):
        raise HTTPException(status_code=400, detail="Invalid skill folder name")
    folder = f"skills/{folder_name}/"
    keys: list[str] = []
    for path in paths:
        rel = member_path(folder + path)
        require_member_visible_path(agent_id, rel)
        if not rel.startswith(folder):
            raise HTTPException(status_code=400, detail="Skill file path escapes the skill folder")
        keys.append(_agent_storage_key(agent_id, rel))
    return keys


async def _write_skill_files(agent_id: uuid.UUID, folder_name: str, files: list[tuple[str, str]]) -> list[str]:
    """Write every file of the import or none of them (`write_skill_files` undoes a partial import)."""
    from app.api.background_tasks import schedule_background_task
    from app.services.agent_context_cache import invalidate_for_workspace_paths
    from app.services.workspace_mirror import agent_state_dir

    keys = _skill_file_keys(agent_id, folder_name, (path for path, _content in files))
    payload = [(key, content.encode("utf-8")) for key, (_path, content) in zip(keys, files, strict=True)]
    folder = _agent_storage_key(agent_id, f"skills/{folder_name}")
    try:
        # A replacement of this folder, running or unfinished, owns it: the import waits for the repair, not races it.
        async with import_exclusion(agent_state_dir(agent_id), folder_name):
            _ = await write_skill_files(get_storage_backend(), payload, folder=folder)
    except SkillFilesInvalidError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (SkillFilesConflictError, SkillReplacementBlockedError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    schedule_background_task(
        invalidate_for_workspace_paths(agent_id, f"skills/{folder_name}"), "invalidate workspace context"
    )
    return [path for path, _content in files]


class ImportSkillBody(BaseModel):
    skill_id: str


@router.post("/import-skill", response_model=dict[str, object], dependencies=[Depends(guest_write_exclusion)])
async def import_skill_to_agent(
    agent_id: uuid.UUID, body: ImportSkillBody, current_user: UserRecord = Depends(get_current_user)
) -> NamedAgentSkillImportAcknowledgement:
    """Import a global skill into this agent's skills/ workspace folder.

    Copies all files from the global skill registry into
    <agent_workspace>/skills/<folder_name>/.
    """
    agent, _ = await check_agent_access(current_user, agent_id)

    try:
        skill_id = uuid.UUID(body.skill_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid skill id") from exc
    skill = await skill_dao.get(skill_id)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    skill_files = await skill_dao.list_files(skill.id)
    if not skill_files:
        raise HTTPException(status_code=400, detail="Skill has no files")

    async with optional_connection_ctx() as conn:
        if conn is not None:
            _ = await _fresh_agent_authority(current_user, agent)
        fresh_skill = await skill_dao.get(skill_id)
        if not fresh_skill or fresh_skill.tenant_id != skill.tenant_id or fresh_skill.folder_name != skill.folder_name:
            raise HTTPException(403, "Skill changed during import")
        skill_files = await skill_dao.list_files(skill_id)

    written = await _write_skill_files(agent_id, skill.folder_name, [(f.path, f.content) for f in skill_files])

    return {
        "status": "ok",
        "skill_name": skill.name,
        "folder_name": skill.folder_name,
        "files_written": len(written),
        "files": written,
    }


# Separate router for file uploads (binary) since we need UploadFile
upload_router = APIRouter(prefix="/agents/{agent_id}/files", tags=["files"], route_class=MultipartBodyRoute)
DEFAULT_UPLOAD_DIR = "workspace/uploads"


def _upload_filename(raw: str | None) -> str:
    """The stored name for an uploaded file; a name that would collapse onto its folder is a 400."""
    filename = (raw or "unnamed").replace("/", "_").replace("\\", "_").strip()
    if filename in ("", ".", "..") or "\x00" in filename:
        raise HTTPException(status_code=400, detail="Invalid file name")
    return filename


@upload_router.post(
    "/upload",
    response_model=dict[str, object],
    dependencies=[Depends(guest_write_exclusion)],
    max_body_size=MAX_INPUT_BYTES + MULTIPART_OVERHEAD_BYTES,
)
async def upload_file_to_workspace(
    agent_id: uuid.UUID,
    file: UploadFileType = FastFile(...),
    path: str = "workspace/knowledge_base",
    current_user: UserRecord = Depends(get_current_user),
) -> FileUploadResponse:
    """Upload a binary file to agent workspace."""
    async with optional_connection_ctx():
        agent, _ = await check_agent_access(current_user, agent_id)

    normalized_path = (path or "").strip().strip("/")
    if not normalized_path or normalized_path == ".":
        normalized_path = DEFAULT_UPLOAD_DIR
    require_member_visible_path(agent_id, normalized_path)

    # Validate path prefix
    if normalized_path not in {"workspace", "skills"} and not normalized_path.startswith(("workspace/", "skills/")):
        raise HTTPException(
            status_code=400,
            detail="The right-side root view is the agent root directory; upload files to workspace/ or skills/.",
        )

    filename = _upload_filename(file.filename)
    rel = normalize_storage_key(f"{normalized_path}/{filename}")
    if not _is_agent_workspace_upload_rel(rel):
        raise HTTPException(
            status_code=400,
            detail="Upload path must stay under workspace/ or skills/.",
        )
    require_member_visible_path(agent_id, rel)
    storage = get_storage_backend()
    file_key = _agent_storage_key(agent_id, rel)

    try:
        source = await prepare_document_input(file.read, MAX_INPUT_BYTES)
    except DocumentTooLargeError as exc:
        raise HTTPException(status_code=400, detail=format_parse_failure(exc)) from exc
    with source:
        async with optional_connection_ctx() as conn:
            if conn is not None:
                _ = await _fresh_agent_authority(current_user, agent)
        with await source.upload_source() as upload:
            _ = await storage.write_source_if_match(file_key, upload, content_type=guess_content_type(filename))

        extracted_path = None
        ocr_status = None
        if needs_extraction(filename):
            extracted_path, ocr_status = await _sidecar_or_queue_ocr(
                storage,
                lambda sidecar_rel: (
                    _agent_storage_key(agent_id, sidecar_rel) if is_member_reachable(agent_id, sidecar_rel) else None
                ),
                rel,
                filename,
                source,
                agent_id=agent_id,
                tenant_id=None,
            )

        return {
            "status": "ok",
            "path": rel,
            "url": f"/api/agents/{agent_id}/files/download?path={rel}",
            "filename": filename,
            "size": source.size_bytes,
            "extracted_text_path": extracted_path,
            "ocr_status": ocr_status,
        }


# ─── Enterprise Knowledge Base ─────────────────────────────────

enterprise_kb_router = APIRouter(
    prefix="/enterprise/knowledge-base", tags=["enterprise"], route_class=MultipartBodyRoute
)


async def _recheck_enterprise_admin(current_user: UserRecord, denied: str) -> None:
    """Fresh admin authority in one short scope, taken right before a storage write."""
    from app.api.skills import _fresh_import_actor

    async with optional_connection_ctx() as conn:
        if conn is not None:
            actor = await _fresh_import_actor(current_user)
            if actor.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
                raise HTTPException(status_code=403, detail=denied)


async def _write_company_file(current_user: UserRecord, key: str, path: str, data: FileWrite) -> None:
    """Save the company file at the storage ``key``; 409 when it is no longer the version the editor opened."""
    await _recheck_enterprise_admin(current_user, "Only admins can edit enterprise knowledge base")
    if not await _write_text_if_match(get_storage_backend(), key, data):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Conflict detected while writing {path}")


async def _delete_company_path(current_user: UserRecord, key: str, path: str, token: str | None = None) -> None:
    """Delete the company file or folder at the storage ``key``; 409 for a file that is not the version of ``token``."""
    storage = get_storage_backend()
    is_dir = await storage.is_dir(key)
    if not is_dir and not await storage.exists(key):
        raise HTTPException(status_code=404, detail="File not found")
    await _recheck_enterprise_admin(current_user, "Only admins can delete enterprise knowledge base files")
    if is_dir:
        await storage.delete_tree(key)
        return
    condition = WriteCondition(version_token=token) if token is not None else None
    if not (await storage.delete_if_match(key, condition=condition)).ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Conflict detected while deleting {path}")


@enterprise_kb_router.get("/files", response_model=list[dict[str, object]])
async def list_enterprise_kb_files(
    path: str = "",
    current_user: UserRecord = Depends(get_current_user),
) -> list[EnterpriseFileEntry]:
    """List files in enterprise knowledge base (tenant-scoped)."""
    if not current_user.tenant_id:
        return []
    storage = get_storage_backend()
    storage_key = _enterprise_storage_key(str(current_user.tenant_id), path)
    if not await storage.is_dir(storage_key):
        return []

    items: list[EnterpriseFileEntry] = []
    for entry in await storage.list_dir(storage_key):
        if entry.name == ".gitkeep":
            continue
        rel = str(Path(entry.key).relative_to(f"enterprise_info_{current_user.tenant_id}"))
        items.append(
            {
                "name": entry.name,
                "path": rel,
                "is_dir": entry.is_dir,
                "size": entry.size,
                "url": f"/api/enterprise/knowledge-base/download?path={rel}" if not entry.is_dir else None,
            }
        )
    return items


@enterprise_kb_router.post(
    "/upload", response_model=dict[str, object], max_body_size=MAX_INPUT_BYTES + MULTIPART_OVERHEAD_BYTES
)
async def upload_enterprise_kb_file(
    file: UploadFileType = FastFile(...),
    sub_path: str = "",
    current_user: UserRecord = Depends(get_current_user),
) -> FileUploadResponse:
    """Upload a file to enterprise knowledge base (tenant-scoped)."""
    # Only admin can upload to enterprise KB
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=403, detail="Only admins can upload to enterprise knowledge base")
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated")

    filename = _upload_filename(file.filename)
    storage = get_storage_backend()
    rel_path = normalize_storage_key(f"{sub_path}/{filename}" if sub_path else filename)
    storage_key = _enterprise_storage_key(str(current_user.tenant_id), rel_path)

    try:
        source = await prepare_document_input(file.read, MAX_INPUT_BYTES)
    except DocumentTooLargeError as exc:
        raise HTTPException(status_code=400, detail=format_parse_failure(exc)) from exc
    with source:
        await _recheck_enterprise_admin(current_user, "Only admins can upload to enterprise knowledge base")
        with await source.upload_source() as upload:
            _ = await storage.write_source_if_match(storage_key, upload, content_type=guess_content_type(filename))

        extracted_path = None
        ocr_status = None
        if needs_extraction(filename):
            extracted_path, ocr_status = await _sidecar_or_queue_ocr(
                storage,
                lambda sidecar_rel: _enterprise_storage_key(str(current_user.tenant_id), sidecar_rel),
                rel_path,
                filename,
                source,
                agent_id=None,
                tenant_id=current_user.tenant_id,
            )
        return {
            "status": "ok",
            "path": rel_path,
            "url": f"/api/enterprise/knowledge-base/download?path={rel_path}",
            "filename": filename,
            "size": source.size_bytes,
            "extracted_text_path": extracted_path,
            "ocr_status": ocr_status,
        }


@enterprise_kb_router.get("/content", response_model=None)
async def read_enterprise_file(
    path: str,
    current_user: UserRecord = Depends(get_current_user),
) -> EnterpriseFileContent:
    """Read content of an enterprise knowledge base file (tenant-scoped)."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated")
    storage = get_storage_backend()
    storage_key = _enterprise_storage_key(str(current_user.tenant_id), path)
    if not await storage.is_file(storage_key):
        raise HTTPException(status_code=404, detail="File not found")

    data = await _read_bytes_within_limit(storage, storage_key)
    try:
        return {"path": path, "content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"path": path, "content": f"[Binary file: {Path(path).name}, {len(data)} bytes]"}


@enterprise_kb_router.put("/content", response_model=None)
async def write_enterprise_file(
    path: str,
    data: FileWrite,
    current_user: UserRecord = Depends(get_current_user),
) -> FilePathAcknowledgement:
    """Write content to an enterprise file (tenant-scoped)."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=403, detail="Only admins can edit enterprise knowledge base")
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated")

    storage = get_storage_backend()
    await _recheck_enterprise_admin(current_user, "Only admins can edit enterprise knowledge base")
    await storage.write_text(_enterprise_storage_key(str(current_user.tenant_id), path), data.content, encoding="utf-8")
    return {"status": "ok", "path": path}


@enterprise_kb_router.delete("/content", response_model=None)
async def delete_enterprise_file(
    path: str,
    current_user: UserRecord = Depends(get_current_user),
) -> FilePathAcknowledgement:
    """Delete an enterprise knowledge base file (tenant-scoped)."""
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(status_code=403, detail="Only admins can delete enterprise knowledge base files")
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated")

    storage = get_storage_backend()
    storage_key = _enterprise_storage_key(str(current_user.tenant_id), path)
    storage_exists = await storage.exists(storage_key)
    storage_is_dir = await storage.is_dir(storage_key)
    if not storage_exists and not storage_is_dir:
        raise HTTPException(status_code=404, detail="File not found")
    await _recheck_enterprise_admin(current_user, "Only admins can delete enterprise knowledge base files")
    if storage_is_dir:
        await storage.delete_tree(storage_key)
    else:
        await storage.delete(storage_key)
    return {"status": "ok", "path": path}


# ─── Agent-level ClawHub / URL Skill Import ─────────────────


class ClawhubImportBody(BaseModel):
    slug: str


class UrlImportBody(BaseModel):
    url: str


@router.post("/import-from-clawhub", response_model=dict[str, object], dependencies=[Depends(guest_write_exclusion)])
async def agent_import_from_clawhub(
    agent_id: uuid.UUID, body: ClawhubImportBody, current_user: UserRecord = Depends(get_current_user)
) -> NamedAgentSkillImportAcknowledgement:
    """Import a skill from ClawHub directly into this agent's skills/ workspace."""
    agent, _ = await check_agent_access(current_user, agent_id)

    from app.api.skills import (
        _fetch_clawhub_skill_archive,
        _fetch_clawhub_skill_meta,
        _get_clawhub_key,
    )
    from app.services.skill_transport import SkillDownloadBudget

    slug = body.slug
    tenant_id = str(current_user.tenant_id) if current_user.tenant_id else None
    api_key = await _get_clawhub_key(tenant_id)

    # 1. Fetch metadata from ClawHub; one download budget covers it and the archive.
    budget = SkillDownloadBudget()
    try:
        meta, meta_base = await _fetch_clawhub_skill_meta(slug, api_key=api_key, budget=budget)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Failed to connect to ClawHub: {e}") from e

    skill_info = meta.get("skill", {})

    # 2. Fetch files from the ClawHub archive
    files, _ = await _fetch_clawhub_skill_archive(slug, api_key=api_key, preferred_base=meta_base, budget=budget)

    async with connection_ctx():
        _ = await _fresh_agent_authority(current_user, agent)

    # 3. Write to agent workspace: skills/<slug>/
    folder_name = slug
    written = await _write_skill_files(agent_id, folder_name, [(f["path"], f["content"]) for f in files])

    return {
        "status": "ok",
        "skill_name": skill_info.get("displayName", slug),
        "folder_name": folder_name,
        "files_written": len(written),
        "files": written,
    }


@router.post("/import-from-url", response_model=dict[str, object], dependencies=[Depends(guest_write_exclusion)])
async def agent_import_from_url(
    agent_id: uuid.UUID, body: UrlImportBody, current_user: UserRecord = Depends(get_current_user)
) -> AgentSkillImportAcknowledgement:
    """Import a skill from a GitHub URL directly into this agent's skills/ workspace."""
    agent, _ = await check_agent_access(current_user, agent_id)

    from app.api.skills import _fetch_github_directory, _get_github_token, _parse_github_url
    from app.services.skill_transport import SkillDownloadBudget

    parsed = _parse_github_url(body.url)
    if not parsed:
        raise HTTPException(400, "Invalid GitHub URL")

    owner, repo, branch, path = parsed["owner"], parsed["repo"], parsed["branch"], parsed["path"]
    tenant_id = str(current_user.tenant_id) if current_user.tenant_id else None
    token = await _get_github_token(tenant_id)
    files = await _fetch_github_directory(owner, repo, path, branch, token, budget=SkillDownloadBudget())
    if not files:
        raise HTTPException(404, "No files found")

    async with connection_ctx():
        _ = await _fresh_agent_authority(current_user, agent)

    # Derive folder name
    folder_name = path.rstrip("/").split("/")[-1] if path else repo
    written = await _write_skill_files(agent_id, folder_name, [(f["path"], f["content"]) for f in files])

    return {
        "status": "ok",
        "folder_name": folder_name,
        "files_written": len(written),
        "files": written,
    }
