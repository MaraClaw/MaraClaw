"""File upload API for chat - saves files to agent workspace and extracts text."""

import base64
import uuid
from pathlib import Path
from typing import ClassVar

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict

from app.api.multipart_body import MULTIPART_OVERHEAD_BYTES, MultipartBodyRoute
from app.core.domain.documents import DocumentScope, DocumentType
from app.core.permissions import check_agent_access
from app.core.security import get_current_user
from app.db.session import optional_connection_ctx
from app.records.user import UserRecord
from app.schemas.content_response_files import ChatUploadResponse
from app.services.document_parser import (
    IMAGE_EXTENSIONS,
    IMAGE_UPLOAD_MAX_BYTES,
    MAX_INPUT_BYTES,
    OFFICE_EXTENSIONS,
    TEXT_EXTENSIONS,
    OwnedDocumentInput,
    convert_document_input_async,
    decode_text_bytes,
    document_type,
    format_parse_failure,
    needs_extraction,
    prepare_document_input,
)
from app.services.document_parser.errors import DocumentParseError, DocumentTooLargeError, ScannedDocumentError
from app.services.document_sidecar import queue_ocr_for_scanned, sidecar_destination, sidecar_rel_options
from app.services.openclaw_update_exclusion import guest_write_section
from app.services.storage import get_storage_backend, guess_content_type, normalize_storage_key
from app.services.storage_runtime.base import WriteCondition

router = APIRouter(prefix="/chat", tags=["chat"], route_class=MultipartBodyRoute)

EXTRACTABLE = TEXT_EXTENSIONS | OFFICE_EXTENSIONS

MIME_MAP = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


class UploadPolicy(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    chat_image_max_bytes: int
    chat_file_max_bytes: int
    workspace_file_max_bytes: int
    image_extensions: list[str]


@router.get("/upload-policy", dependencies=[Depends(get_current_user)])
async def get_upload_policy() -> UploadPolicy:
    return UploadPolicy(
        chat_image_max_bytes=IMAGE_UPLOAD_MAX_BYTES,
        chat_file_max_bytes=MAX_INPUT_BYTES,
        workspace_file_max_bytes=MAX_INPUT_BYTES,
        image_extensions=sorted(IMAGE_EXTENSIONS),
    )


def validate_upload_filename(filename: str) -> str:
    """Accept a single filename, never a client-provided storage path."""
    if filename in {"", ".", ".."} or "/" in filename or "\\" in filename:
        raise ValueError("filename must not contain path components")
    return filename


async def extract_text_async(
    source: OwnedDocumentInput,
    filename: str,
    extension: str,
    *,
    agent_id: uuid.UUID | None = None,
    workspace_path: str = "",
) -> str:
    """Extract text from an upload; ``workspace_path`` is where the original was stored for ``agent_id``.

    An office document goes to the parser, which takes ``source`` over and deletes it.
    """
    if extension in TEXT_EXTENSIONS:
        return decode_text_bytes(await source.read_bytes())
    if not needs_extraction(filename):
        return f"[Unsupported file format: {extension}]"
    try:
        extracted = await convert_document_input_async(source, filename)
    except ScannedDocumentError:
        return await _scanned_pdf_message(source, filename, agent_id, workspace_path)
    except DocumentParseError as exc:
        return _upload_extract_failure(filename, exc)
    return extracted or _upload_extract_failure(filename, None)


async def _scanned_pdf_message(
    source: OwnedDocumentInput, filename: str, agent_id: uuid.UUID | None, workspace_path: str
) -> str:
    """Queue the OCR of a stored scanned PDF and tell the model where its text will appear."""
    if agent_id is None:
        return (
            "[PDF text extraction failed] This PDF has no text layer (scanned); "
            "OCR is only available for files attached to an agent."
        )
    sidecar_rels = sidecar_rel_options(workspace_path, filename)
    queued = await queue_ocr_for_scanned(
        scope=DocumentScope.AGENT,
        agent_id=agent_id,
        tenant_id=None,
        storage_key=normalize_storage_key(f"{agent_id}/{workspace_path}"),
        sidecar_keys=[normalize_storage_key(f"{agent_id}/{rel}") for rel in sidecar_rels],
        filename=filename,
        content_sha256=source.sha256,
        size_bytes=source.size_bytes,
    )
    if not queued:
        return (
            "[PDF text extraction failed] This PDF has no text layer (scanned) "
            "and its background OCR could not be queued. Try uploading it again later."
        )
    return (
        "[Scanned PDF: it has no text layer, so no text is attached. OCR is running in the background and may take a "
        f"while. The text will be saved as {sidecar_destination(sidecar_rels)}; read_document on the PDF returns it "
        "once it exists.]"
    )


def _upload_extract_failure(filename: str, exc: DocumentParseError | None) -> str:
    extension = Path(filename).suffix.lower()
    detail = format_parse_failure(exc) if exc is not None else f"Unsupported file format: {extension}"
    doc_type = document_type(filename)
    if doc_type == DocumentType.PDF:
        return f"[PDF text extraction failed] {detail}" if exc is not None else "[PDF text extraction failed]"
    if doc_type == DocumentType.DOCX:
        return f"[DOCX text extraction failed] {detail}" if exc is not None else "[DOCX text extraction failed]"
    if doc_type == DocumentType.XLSX:
        return f"[Excel text extraction failed] {detail}" if exc is not None else "[Excel text extraction failed]"
    if exc is not None:
        return f"[{detail}]"
    return f"[Unsupported file format: {extension}]"


@router.post("/upload", response_model=dict[str, object], max_body_size=MAX_INPUT_BYTES + MULTIPART_OVERHEAD_BYTES)
async def upload_file(
    file: UploadFile = File(...),
    agent_id: str = Form(""),
    current_user: UserRecord = Depends(get_current_user),
) -> ChatUploadResponse:
    """Upload a file for chat context. Saves to agent workspace/uploads/ and returns extracted text."""
    if file.filename in (None, ""):
        raise HTTPException(status_code=400, detail="No filename")

    try:
        filename = validate_upload_filename(file.filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    suffix = Path(filename.lstrip(".")).suffix
    ext = suffix.lower()
    is_image = ext in IMAGE_EXTENSIONS
    max_bytes = IMAGE_UPLOAD_MAX_BYTES if is_image else MAX_INPUT_BYTES
    try:
        source = await prepare_document_input(file.read, max_bytes)
    except DocumentTooLargeError as exc:
        raise HTTPException(status_code=400, detail=format_parse_failure(exc)) from exc

    with source:
        # Determine save directory
        workspace_path = ""
        agent_uuid: uuid.UUID | None = None
        if agent_id:
            try:
                agent_uuid = uuid.UUID(agent_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid agent_id") from exc
            async with optional_connection_ctx():
                _ = await check_agent_access(current_user, agent_uuid)
            async with guest_write_section(agent_uuid):
                storage = get_storage_backend()
                stem = filename.removesuffix(suffix)
                with await source.upload_source() as upload:
                    for counter in range(100):
                        candidate = filename if counter == 0 else f"{stem}_{counter}{suffix}"
                        candidate_path = f"workspace/uploads/{candidate}"
                        key = normalize_storage_key(f"{agent_id}/{candidate_path}")
                        result = await storage.write_source_if_match(
                            key,
                            upload,
                            condition=WriteCondition(require_absent=True),
                            content_type=guess_content_type(candidate),
                        )
                        if result.ok:
                            filename = candidate
                            workspace_path = candidate_path
                            break
                        if not result.conflict:
                            raise HTTPException(status_code=503, detail="Storage did not accept the upload")
                    else:
                        raise HTTPException(
                            status_code=409, detail="Too many attachments share this filename; rename the file"
                        )
            saved_filename = filename
        else:
            # No agent workspace exists to retain this upload. Keep it request-scoped.
            file_id = str(uuid.uuid4())[:8]
            saved_filename = f"{file_id}_{filename}"

        image_data_url = ""
        if is_image:
            mime = MIME_MAP.get(ext, "image/png")
            b64 = base64.b64encode(await source.read_bytes()).decode("ascii")
            image_data_url = f"data:{mime};base64,{b64}"
            extracted = f"[Image file: {filename}; visual model analysis required]"
        elif ext in EXTRACTABLE:
            extracted = await extract_text_async(
                source, filename, ext, agent_id=agent_uuid, workspace_path=workspace_path
            )
        else:
            extracted = f"[File saved. Text extraction is not supported for {ext}.]"

        # Truncate if too long
        if len(extracted) > 6000:
            extracted = extracted[:6000] + "\n\n...[content truncated; " + str(len(extracted)) + " characters total]"

        return {
            "filename": filename,
            "saved_filename": saved_filename,
            "size": source.size_bytes,
            "extracted_text": extracted,
            "workspace_path": workspace_path,
            "is_image": is_image,
            "image_data_url": image_data_url,
        }
