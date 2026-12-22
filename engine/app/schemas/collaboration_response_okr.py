"""Dictionary contracts for OKR coordination responses."""

from typing import Annotated, Final, Literal, NotRequired, TypedDict

from pydantic import Field


class MemberWithoutOkr(TypedDict):
    id: str
    type: str
    display_name: str
    avatar_url: str
    channel: str | None
    channel_user_id: str | None
    source_label: NotRequired[str | None]


class ChannelWarning(TypedDict):
    channel_type: str
    channel_display: str
    affected_members: list[str]
    count: int


class OutreachError(TypedDict):
    message: str
    timestamp: str
    is_read: bool


class MembersWithoutOkrResponse(TypedDict):
    period_start: str
    period_end: str
    company_okr_exists: bool
    okr_agent_id: str | None
    members_without_okr: list[MemberWithoutOkr]
    tracked_user_ids: list[str]
    tracked_agent_ids: list[str]
    total: int
    last_outreach_error: OutreachError | None
    channel_warnings: list[ChannelWarning]


GAP_PREVIEW_LIMIT: Final = 20


class GapPreviewMember(TypedDict):
    id: str
    type: Literal["user", "agent"]
    display_name: str
    avatar_url: NotRequired[str | None]


class OkrGapPreviewOut(TypedDict):
    """How many tracked people and agents have no objective this period, and the first few of them.

    ``total`` is the whole audience, never the length of ``members_without_okr``, which holds at most
    ``GAP_PREVIEW_LIMIT`` entries. Unlike ``MembersWithoutOkrResponse`` it carries no tracked ids and no channel
    warnings.
    """

    total: int
    members_without_okr: Annotated[list[GapPreviewMember], Field(max_length=GAP_PREVIEW_LIMIT)]
    last_outreach_error: OutreachError | None


class OutreachNoActionResponse(TypedDict):
    status: Literal["no_action"]
    message: str
    okr_agent_id: str


class OutreachAcceptedResponse(TypedDict):
    status: Literal["accepted"]
    message: str
    okr_agent_id: str
    members_count: int


type MemberOutreachResponse = OutreachNoActionResponse | OutreachAcceptedResponse


class DailyCollectionResponse(TypedDict):
    """``member_count`` is every target of the collection. A request with an Idempotency-Key also reports the frozen day
    and puts each target in exactly one count: ``sent_count`` were acknowledged, ``uncertain_count`` have an unknown
    outcome and are never sent again, ``pending_count`` are not sent yet or await a retry, ``failed_count`` were
    refused on every attempt and ``skipped_count`` can no longer be reached."""

    status: Literal["no_action", "accepted"]
    message: str
    okr_agent_id: str
    member_count: int
    report_date: NotRequired[str]
    sent_count: NotRequired[int]
    uncertain_count: NotRequired[int]
    pending_count: NotRequired[int]
    failed_count: NotRequired[int]
    skipped_count: NotRequired[int]


class OkrSyncResponse(TypedDict):
    status: Literal["ok"]
    okr_agent_id: str


class OkrDeleteResponse(TypedDict):
    status: Literal["success"]
