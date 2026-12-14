from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from typing import ClassVar, Literal, NotRequired
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict
from typing_extensions import TypedDict

from app.dao.analytics_projection_contracts import ClawbookContributorProjection, ClawbookStatsProjection
from app.dao.published_page_dao import PublishedPagePosition
from app.records.skill import SkillSource
from app.services.skill_provider import SkillFilePayload

MAX_PUBLISHED_PAGE_CURSOR_LENGTH = 1024


class OkAcknowledgement(TypedDict):
    ok: Literal[True]


class DeletedAcknowledgement(TypedDict):
    deleted: Literal[True]


class SkillIdentityResponse(TypedDict):
    id: str
    name: str


class SavedSkillResult(SkillIdentityResponse):
    folder_name: str
    source_metadata: NotRequired[SkillSource | None]
    imported_fingerprint: NotRequired[str | None]


class UrlSkillInstallResponse(SavedSkillResult):
    tier: int
    file_count: int
    source: Literal["url"]


class ClawhubSkillInstallResponse(SavedSkillResult):
    tier: int
    file_count: int
    source: Literal["clawhub"]
    is_suspicious: bool
    moderation_summary: str
    has_scripts: bool
    archive_source: str


class ClawhubSearchProjection(TypedDict):
    slug: str | None
    displayName: str | None
    summary: str | None
    score: int | float | None
    version: str | None
    updatedAt: int | float | None


class SkillPreviewFile(TypedDict):
    path: str
    size: int


class SkillImportPreview(TypedDict):
    name: str
    description: str
    tier: int
    files: list[SkillPreviewFile]
    total_size: int
    has_scripts: bool


class SkillMetadataResponse(SavedSkillResult):
    description: str
    category: str
    icon: str
    is_builtin: bool


class SkillCatalogEntry(SkillMetadataResponse):
    is_default: bool
    created_at: str | None


class SkillDetailResponse(SkillMetadataResponse):
    files: list[SkillFilePayload]


class SkillTokenStatus(TypedDict):
    configured: bool
    source: Literal["tenant", "env"]
    masked: str
    clawhub_configured: bool
    clawhub_masked: str


class SkillBrowserEntry(TypedDict):
    name: str
    path: str
    is_dir: bool
    size: int


class SkillBrowserContent(TypedDict):
    content: str


class PublishedPageResponse(TypedDict):
    id: str
    short_id: str
    source_path: str
    title: str
    view_count: int
    created_at: str | None
    url: str


class PublishedPageCursorPage(TypedDict):
    """One newest-first page of an agent's published shelf; ``next_cursor`` is null on the last page."""

    items: list[PublishedPageResponse]
    next_cursor: str | None


class PublishedPageCursor(BaseModel):
    """Opaque shelf position bound to one agent; it carries the anchor's values, never an offset."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    agent_id: UUID
    created_at: AwareDatetime
    id: UUID

    def encode(self) -> str:
        return urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str, agent_id: UUID) -> PublishedPagePosition:
        """The position after the anchor; malformed, non-canonical, oversized or another agent's cursors are a 400."""
        if not value or len(value) > MAX_PUBLISHED_PAGE_CURSOR_LENGTH:
            raise HTTPException(400, "Invalid cursor")
        try:
            payload = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            position = cls.model_validate_json(payload, strict=True)
        except (Base64Error, ValueError) as exc:
            raise HTTPException(400, "Invalid cursor") from exc
        if urlsafe_b64encode(payload).decode().rstrip("=") != value or position.agent_id != agent_id:
            raise HTTPException(400, "Invalid cursor")
        return PublishedPagePosition(created_at=position.created_at, id=position.id)


type ClawbookContributor = ClawbookContributorProjection


class ClawbookStatsResponse(ClawbookStatsProjection):
    pass


class ClawbookLikeResponse(TypedDict):
    liked: bool
