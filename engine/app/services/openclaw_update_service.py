"""OpenClaw upgrade notices, per-agent update state and upgrade requests."""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar
from uuid import UUID

from fastapi import HTTPException, status
from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.core.domain.agents import PermissionAccessLevel
from app.core.permissions import compute_agent_access_decisions, compute_agent_access_level, list_visible_agents
from app.dao.openclaw_update_dao import openclaw_update_notice_dao, openclaw_update_run_dao
from app.records.agent import AgentRecord
from app.records.openclaw_update import OpenClawUpdateNoticeRecord, OpenClawUpdateRunRecord
from app.records.user import UserRecord
from app.schemas.agent_directory import AgentDirectoryPosition
from app.schemas.openclaw_updates import (
    AgentUpdateOut,
    NoticeAgentOut,
    NoticeDetailOut,
    NoticeDetailPageOut,
    OpenClawNoticeOut,
    OpenClawRunOut,
    PublishNoticeIn,
)
from app.services.page_cursor import decode_cursor, encode_cursor

NOT_RUNNING_CODE = "openclaw_update_not_running"
_SENDER_LIMIT = 100


class NoticeAgentPosition(BaseModel):
    """Where a notice page stopped in the caller's agent directory (``created_at DESC NULLS LAST, id DESC``)."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    created_at: AwareDatetime | None
    id: UUID


def notice_out(notice: OpenClawUpdateNoticeRecord) -> OpenClawNoticeOut:
    return OpenClawNoticeOut(
        id=notice.id, title=notice.title, body=notice.body, mandatory=notice.mandatory, created_at=notice.created_at
    )


def run_out(run: OpenClawUpdateRunRecord) -> OpenClawRunOut:
    return OpenClawRunOut(id=run.id, state=run.state, failure_code=run.failure_code)


async def publish_notice(actor: UserRecord, request: PublishNoticeIn) -> tuple[OpenClawUpdateNoticeRecord, bool]:
    sender = (actor.display_name or actor.email or "Platform admin")[:_SENDER_LIMIT]
    return await openclaw_update_notice_dao.publish(
        request_id=request.request_id,
        title=request.title,
        body=request.body,
        mandatory=request.mandatory,
        actor_id=actor.id,
        sender_name=sender,
    )


def _update_out(
    notice: OpenClawUpdateNoticeRecord | None,
    run: OpenClawUpdateRunRecord | None,
    access_level: PermissionAccessLevel | None,
) -> AgentUpdateOut:
    return AgentUpdateOut(
        notice=notice_out(notice) if notice is not None else None,
        run=run_out(run) if run is not None else None,
        required=notice is not None and notice.mandatory,
        can_upgrade=access_level == PermissionAccessLevel.MANAGE,
    )


async def agent_update(agent: AgentRecord, access_level: PermissionAccessLevel | None) -> AgentUpdateOut:
    """Default gate view: newest outstanding mandatory notice, else the latest optional one."""
    notice = await openclaw_update_notice_dao.selected_for_agent(agent.id)
    run = await openclaw_update_run_dao.active_for_agent(agent.id)
    if run is None and notice is not None:
        run = await openclaw_update_run_dao.latest_for_notice(agent.id, notice.id)
    return _update_out(notice, run, access_level)


async def _notice_or_404(notice_id: UUID) -> OpenClawUpdateNoticeRecord:
    notice = await openclaw_update_notice_dao.get(notice_id)
    if notice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Update notice not found")
    return notice


async def notice_detail(user: UserRecord, notice_id: UUID) -> NoticeDetailOut:
    notice = await _notice_or_404(notice_id)
    agents: list[NoticeAgentOut] = []
    for agent in await list_visible_agents(user):
        level = await compute_agent_access_level(user, agent)
        if level in (PermissionAccessLevel.MANAGE, PermissionAccessLevel.USE):
            agents.append(
                NoticeAgentOut(
                    agent_id=agent.id,
                    name=agent.name,
                    avatar_url=agent.avatar_url or None,
                    status=agent.status,
                    update=await agent_update(agent, level),
                )
            )
    return NoticeDetailOut(notice=notice_out(notice), agents=agents)


type _Accessible = tuple[AgentRecord, PermissionAccessLevel]


async def _accessible_after(user: UserRecord, limit: int, after: NoticeAgentPosition | None) -> list[_Accessible]:
    """Up to ``limit + 1`` agents the caller may use or manage after ``after``, in directory order.

    Visibility comes from SQL and access from the caller's own record, so a visible agent can still be refused:
    the scan steps past those in chunks of ``limit + 1`` and stops as soon as one more than a page is found.
    """
    found: list[_Accessible] = []
    position = None if after is None else AgentDirectoryPosition(after.created_at, after.id)
    while True:
        chunk = await list_visible_agents(user, limit=limit + 1, after=position)
        decisions = await compute_agent_access_decisions(user, chunk)
        for agent in chunk:
            decision = decisions[agent.id]
            if decision is not None:
                found.append((agent, decision.level))
                if len(found) > limit:
                    return found
        if len(chunk) <= limit:
            return found
        position = AgentDirectoryPosition(chunk[-1].created_at, chunk[-1].id)


async def _page_rows(page: Sequence[_Accessible]) -> list[NoticeAgentOut]:
    """Project the visible page in directory order, without reading state for the lookahead."""
    if not page:
        return []
    updates = await openclaw_update_notice_dao.updates_for_agents([agent.id for agent, _ in page])
    return [
        NoticeAgentOut(
            agent_id=agent.id,
            name=agent.name,
            avatar_url=agent.avatar_url or None,
            status=agent.status,
            update=_update_out(*updates[agent.id], level),
        )
        for agent, level in page
    ]


async def notice_detail_page(
    user: UserRecord, notice_id: UUID, *, limit: int, cursor: str | None
) -> NoticeDetailPageOut:
    """One page of ``notice_detail``; the notice is checked first, so only then is a cursor read."""
    notice = await _notice_or_404(notice_id)
    scope = f"notice:{notice_id}:{user.id}:{user.tenant_id}"
    after = decode_cursor(cursor, scope, NoticeAgentPosition)
    found = await _accessible_after(user, limit, after)
    page = found[:limit]
    next_cursor = None
    if len(found) > limit:
        last = page[-1][0]
        next_cursor = encode_cursor(scope, NoticeAgentPosition(created_at=last.created_at, id=last.id))
    return NoticeDetailPageOut(notice=notice_out(notice), agents=await _page_rows(page), next_cursor=next_cursor)


async def request_upgrade(
    agent: AgentRecord, notice_id: UUID, actor: UserRecord
) -> tuple[OpenClawUpdateRunRecord, bool]:
    """Return ``(run, created)``; an existing active or succeeded run replays."""
    if await openclaw_update_notice_dao.get(notice_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Update notice not found")
    for existing in (
        await openclaw_update_run_dao.succeeded_for(agent.id, notice_id),
        await openclaw_update_run_dao.active_for_agent(agent.id),
    ):
        if existing is not None:
            return existing, False
    if agent.status not in ("running", "idle", "stopped") or agent.container_id in (None, "") or agent.setup_pending:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": NOT_RUNNING_CODE})
    created = await openclaw_update_run_dao.create_pending(
        notice_id=notice_id, agent_id=agent.id, requested_by=actor.id
    )
    if created is not None:
        return created, True
    raced = await openclaw_update_run_dao.active_for_agent(agent.id)
    if raced is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Upgrade state changed; retry")
    return raced, False
