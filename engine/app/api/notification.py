"""Notification API - list, archive, read state, and broadcast."""

import hashlib
import json
import uuid
from typing import Annotated, ClassVar, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.core.domain.users import UserRole
from app.core.notification_kinds import NotificationKind
from app.core.security import get_current_user
from app.dao.agent_dao import agent_dao
from app.dao.avatar_dao import avatar_dao
from app.dao.broadcast_email_dao import broadcast_email_dao
from app.dao.broadcast_history_dao import broadcast_history_dao
from app.dao.broadcast_job_dao import broadcast_job_dao
from app.dao.broadcast_submission_dao import broadcast_submission_dao
from app.dao.notification_dao import notification_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx, flush_request_transaction
from app.records.broadcast_email import BroadcastEmailStatus, NewBroadcastEmail
from app.records.broadcast_history import NewBroadcastHistory
from app.records.broadcast_job import BroadcastJobDraft
from app.records.broadcast_submission import BroadcastSubmissionRecord
from app.records.user import UserRecord
from app.schemas.notification_responses import (
    BroadcastHistoryCursor,
    NotificationBroadcastEmailCancellationResponse,
    NotificationBroadcastEmailStatusResponse,
    NotificationBroadcastHistoryPageResponse,
    NotificationBroadcastJobAcceptanceResponse,
    NotificationBroadcastJobStatusResponse,
    NotificationBroadcastResponse,
    NotificationCursor,
    NotificationPageResponse,
    NotificationReadResponse,
    NotificationResponse,
    NotificationUnreadCountResponse,
    NotificationUnreadCountsResponse,
    broadcast_history_item,
    notification_response,
)

router = APIRouter(tags=["notifications"])

# Category -> type mapping for filtering
CATEGORY_TYPE_MAP: dict[str, list[NotificationKind]] = {
    "tool": [NotificationKind.AUTONOMY_L2],
    "approval": [
        NotificationKind.APPROVAL_PENDING,
        NotificationKind.APPROVAL_RESOLVED,
        NotificationKind.COMPANY_ADMISSION_PENDING,
        NotificationKind.COMPANY_ADMISSION_RESOLVED,
        NotificationKind.ORGANIZATION_ADMISSION_PENDING,
        NotificationKind.CAPACITY_PAYMENT_SUBMITTED,
        NotificationKind.CAPACITY_PAYMENT_APPROVED,
        NotificationKind.CAPACITY_PAYMENT_REJECTED,
        NotificationKind.CAPACITY_RENEWAL_DUE,
    ],
    "social": [
        NotificationKind.CLAWBOOK_COMMENT,
        NotificationKind.CLAWBOOK_REPLY,
        NotificationKind.MENTION,
        NotificationKind.BROADCAST,
    ],
    "broadcast": [NotificationKind.BROADCAST],
}


def _types_for_category(category: str | None) -> list[NotificationKind] | None:
    if category is None or category == "all":
        return None
    if category not in CATEGORY_TYPE_MAP:
        raise HTTPException(400, "Unknown notification category")
    return CATEGORY_TYPE_MAP[category]


@router.get("/notifications/page")
async def list_notifications_page(
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None),
    unread_only: bool = Query(False),
    category: str | None = Query(None),
    view: Literal["active", "archived"] = Query("active"),
    current_user: UserRecord = Depends(get_current_user),
) -> NotificationPageResponse:
    """Traverse the live inbox; read/archive changes may alter later page membership."""
    position = NotificationCursor.decode(cursor) if cursor is not None else None
    notifications = await notification_dao.list_page_for_user(
        current_user.id,
        view=view,
        unread_only=unread_only,
        types=_types_for_category(category),
        limit=limit,
        before=(position.created_at, position.id) if position is not None else None,
    )
    items = notifications[:limit]
    next_cursor = None
    if len(notifications) > limit:
        last = items[-1]
        next_cursor = NotificationCursor.model_validate(
            {"version": 1, "created_at": last.created_at, "id": last.id}
        ).encode()
    return {"items": [notification_response(item) for item in items], "next_cursor": next_cursor}


@router.get("/notifications")
async def list_notifications(
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    unread_only: bool = Query(False),
    category: str | None = Query(None),
    view: Literal["active", "archived"] = Query("active"),
    current_user: UserRecord = Depends(get_current_user),
) -> list[NotificationResponse]:
    """List notifications for the current user, newest first."""
    notifications = await notification_dao.list_for_user(
        current_user.id,
        view=view,
        unread_only=unread_only,
        types=_types_for_category(category),
        limit=limit,
        offset=offset,
    )
    return [notification_response(item) for item in notifications]


@router.get("/notifications/unread-count")
async def get_unread_count(
    category: str | None = Query(None), current_user: UserRecord = Depends(get_current_user)
) -> NotificationUnreadCountResponse:
    """Get the number of unread notifications for the current user."""
    count = await notification_dao.count_unread_for_user(
        current_user.id,
        types=_types_for_category(category),
    )
    return {"unread_count": count}


@router.get("/notifications/unread-counts")
async def get_unread_counts(current_user: UserRecord = Depends(get_current_user)) -> NotificationUnreadCountsResponse:
    """Count the current user's active unread notifications for every category at once, as the scalar count does."""
    counts = await notification_dao.count_unread_snapshot_for_user(current_user.id, {"all": None, **CATEGORY_TYPE_MAP})
    return {
        "all": counts["all"],
        "tool": counts["tool"],
        "approval": counts["approval"],
        "social": counts["social"],
        "broadcast": counts["broadcast"],
    }


class SelectedNotificationsRequest(BaseModel):
    """Submitted identifiers; the 200-item bound applies before deduplication."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class ReadSelectedRequest(SelectedNotificationsRequest):
    pass


class ArchiveSelectedRequest(SelectedNotificationsRequest):
    pass


class RestoreSelectedRequest(SelectedNotificationsRequest):
    pass


@router.post("/notifications/read-selected")
async def mark_selected_read(
    req: ReadSelectedRequest, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    if not await notification_dao.mark_selected_read_for_user(req.ids, current_user.id):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.post("/notifications/unread-selected")
async def mark_selected_unread(
    req: SelectedNotificationsRequest, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    """Mark every selected visible notification unread without changing archive state."""
    if not await notification_dao.mark_selected_unread_for_user(req.ids, current_user.id):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.post("/notifications/archive")
async def archive_selected_notifications(
    req: ArchiveSelectedRequest, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    """Archive every selected notification, or none if any is missing, foreign or hidden."""
    if not await notification_dao.archive_selected_for_user(req.ids, current_user.id):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.post("/notifications/restore")
async def restore_selected_notifications(
    req: RestoreSelectedRequest, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    """Restore every selected notification, or none if any is missing, foreign or hidden."""
    if not await notification_dao.restore_selected_for_user(req.ids, current_user.id):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.post("/notifications/{notification_id}/read")
async def mark_read(
    notification_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    """Mark a single notification as read."""
    await notification_dao.mark_read_for_user(notification_id, current_user.id)
    return {"ok": True}


@router.post("/notifications/{notification_id}/archive")
async def archive_notification(
    notification_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    """Archive a notification belonging to the authenticated membership."""
    if not await notification_dao.archive_for_user(notification_id, current_user.id):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.post("/notifications/{notification_id}/restore")
async def restore_notification(
    notification_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> NotificationReadResponse:
    """Restore a notification without changing whether it has been read."""
    if not await notification_dao.restore_for_user(notification_id, current_user.id):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@router.post("/notifications/read-all")
async def mark_all_read(
    current_user: UserRecord = Depends(get_current_user),
    category: Annotated[str | None, Query()] = None,
) -> NotificationReadResponse:
    """Mark matching notifications as read for the current user."""
    await notification_dao.mark_all_read_for_user(current_user.id, types=_types_for_category(category))
    return {"ok": True}


# ── Broadcast ──────────────────────────────────────────


class BroadcastRequest(BaseModel):
    title: str = Field(..., max_length=200)
    body: str = Field("", max_length=1000)
    send_email: bool = False


def _broadcast_tenant(current_user: UserRecord) -> uuid.UUID:
    if current_user.role not in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN):
        raise HTTPException(403, "Only org admins can send broadcasts")
    if not current_user.tenant_id:
        raise HTTPException(400, "No tenant associated with your account")
    return current_user.tenant_id


@router.post("/notifications/broadcast/jobs", status_code=202)
async def create_broadcast_job(
    req: BroadcastRequest,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
    current_user: UserRecord = Depends(get_current_user),
) -> NotificationBroadcastJobAcceptanceResponse:
    from app.services.broadcast_jobs import accept_broadcast_job

    tenant_id = _broadcast_tenant(current_user)
    return await accept_broadcast_job(
        BroadcastJobDraft(
            tenant_id=tenant_id,
            sender_id=current_user.id,
            sender_name=current_user.display_name or current_user.email or "Admin",
            idempotency_key=idempotency_key,
            title=req.title,
            body=req.body,
            send_email=req.send_email,
        )
    )


@router.get("/notifications/broadcast/jobs/{broadcast_id}")
async def broadcast_job_status(
    broadcast_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> NotificationBroadcastJobStatusResponse:
    job = await broadcast_job_dao.get(_broadcast_tenant(current_user), broadcast_id)
    if job is None:
        raise HTTPException(404, "Broadcast job not found")
    return {
        "broadcast_id": job.broadcast_id,
        "status": job.status,
        "accepted_at": job.accepted_at,
        "completed_at": job.completed_at,
        "users_total": job.users_total,
        "agents_total": job.agents_total,
        "processed": job.cursor,
        "users_notified": job.users_notified,
        "agents_notified": job.agents_notified,
        "skipped": job.skipped,
        "emails_queued": job.emails_queued,
    }


def _email_status_response(status: BroadcastEmailStatus) -> NotificationBroadcastEmailStatusResponse:
    return {
        "broadcast_id": status.broadcast_id,
        "available": status.available,
        "queued": status.queued,
        "claimed": status.claimed,
        "smtp_accepted": status.smtp_accepted,
        "failed": status.failed,
        "cancelled": status.cancelled,
    }


@router.get("/notifications/broadcast/history")
async def list_broadcast_history(
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None),
    current_user: UserRecord = Depends(get_current_user),
) -> NotificationBroadcastHistoryPageResponse:
    """Latest-first history of the caller's own tenant; the tenant never comes from the request."""
    tenant_id = _broadcast_tenant(current_user)
    position = BroadcastHistoryCursor.decode(cursor) if cursor is not None else None
    records = await broadcast_history_dao.list_page(
        tenant_id,
        limit=limit,
        before=(position.published_at, position.broadcast_id) if position is not None else None,
    )
    items = records[:limit]
    next_cursor = None
    if len(records) > limit:
        last = items[-1]
        next_cursor = BroadcastHistoryCursor.model_validate(
            {"version": 1, "published_at": last.published_at, "broadcast_id": last.broadcast_id}
        ).encode()
    avatars = await avatar_dao.urls_for(tenant_id, user_ids=[item.sender_id for item in items])
    return {
        "items": [
            {**broadcast_history_item(item), "sender_avatar_url": avatars.of_user(item.sender_id)} for item in items
        ],
        "next_cursor": next_cursor,
    }


@router.get("/notifications/broadcast/{broadcast_id}/email-status")
async def broadcast_email_status(
    broadcast_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> NotificationBroadcastEmailStatusResponse:
    status = await broadcast_email_dao.email_status(_broadcast_tenant(current_user), broadcast_id)
    return _email_status_response(status)


@router.post("/notifications/broadcast/{broadcast_id}/cancel-email")
async def cancel_broadcast_email(
    broadcast_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> NotificationBroadcastEmailCancellationResponse:
    result = await broadcast_email_dao.cancel_email(_broadcast_tenant(current_user), broadcast_id)
    return {**_email_status_response(result.status), "cancelled_now": result.cancelled_now}


_SMTP_UNCONFIGURED = (
    "Organization SMTP is not configured. Ask your genesis administrator to configure SMTP in Settings."
)


async def _email_configured(tenant_id: uuid.UUID) -> bool:
    from app.services.system_email_service import resolve_email_config_async

    return bool(await resolve_email_config_async(tenant_id))


def _broadcast_fingerprint(req: BroadcastRequest) -> str:
    payload = json.dumps(
        {"title": req.title, "body": req.body, "send_email": req.send_email},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _replayed_broadcast(submission: BroadcastSubmissionRecord, fingerprint: str) -> NotificationBroadcastResponse:
    if submission.fingerprint != fingerprint:
        raise HTTPException(409, "Idempotency-Key was already used for a different broadcast")
    return {
        "ok": True,
        "broadcast_id": submission.broadcast_id,
        "users_notified": submission.users_notified,
        "agents_notified": submission.agents_notified,
        "emails_sent": submission.emails_sent,
    }


@router.post("/notifications/broadcast")
async def broadcast_notification(
    req: BroadcastRequest,
    current_user: UserRecord = Depends(get_current_user),
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=200)] = None,
) -> NotificationBroadcastResponse:
    """Send a notification to all users and agents in the current tenant.
    Requires org_admin or platform_admin role.

    With an ``Idempotency-Key``, a retry by the same sender and tenant replays the committed result
    without sending anything; the same key with a different payload is a 409.
    """
    tenant_id = _broadcast_tenant(current_user)
    if idempotency_key is not None and not idempotency_key.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key must be nonempty")

    from app.services.notification_service import send_notification

    sender_name = current_user.display_name or current_user.email or "Admin"
    count_users = 0
    count_agents = 0
    count_emails = 0
    broadcast_id = uuid.uuid4()
    fingerprint = _broadcast_fingerprint(req)

    if idempotency_key is not None:
        # Replay precedes every other read so later membership or SMTP changes cannot alter the answer.
        prior = await broadcast_submission_dao.get_for_key(tenant_id, current_user.id, idempotency_key)
        if prior is not None:
            return _replayed_broadcast(prior, fingerprint)
    elif req.send_email and not await _email_configured(tenant_id):
        raise HTTPException(400, _SMTP_UNCONFIGURED)

    async with connection_ctx():
        submission_id: uuid.UUID | None = None
        if idempotency_key is not None:
            # Claim inside the fan-out transaction: a concurrent claim blocks on the unique key until this
            # one commits (then replays) or rolls back (then proceeds).
            claim = await broadcast_submission_dao.claim(
                tenant_id=tenant_id,
                sender_id=current_user.id,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
                broadcast_id=broadcast_id,
            )
            if not claim.created:
                return _replayed_broadcast(claim.submission, fingerprint)
            submission_id = claim.submission.id
            if req.send_email and not await _email_configured(tenant_id):
                await broadcast_submission_dao.release(submission_id)
                raise HTTPException(400, _SMTP_UNCONFIGURED)

        users = await user_dao.list_active_for_tenant(
            tenant_id,
            exclude_user_id=current_user.id,
            include_identity=req.send_email,
        )
        for user in users:
            _ = await send_notification(
                user_id=user.id,
                notification_kind=NotificationKind.BROADCAST,
                title=req.title,
                body=req.body,
                sender_name=sender_name,
            )
            count_users += 1

        agents = await agent_dao.list_for_tenant(tenant_id)
        for agent in agents:
            _ = await send_notification(
                agent_id=agent.id,
                notification_kind=NotificationKind.BROADCAST,
                title=req.title,
                body=req.body,
                sender_name=sender_name,
            )
            count_agents += 1

        if req.send_email:
            count_emails = await broadcast_email_dao.enqueue_many(
                [
                    NewBroadcastEmail(
                        broadcast_id=broadcast_id,
                        tenant_id=tenant_id,
                        user_id=user.id,
                        to_email=user.email,
                        subject=req.title,
                        body=(
                            f"{req.body}\n\nSent by: {sender_name}" if req.body.strip() else f"Sent by: {sender_name}"
                        ),
                    )
                    for user in users
                    if user.email not in (None, "")
                ]
            )
        await broadcast_history_dao.publish(
            NewBroadcastHistory(
                broadcast_id=broadcast_id,
                tenant_id=tenant_id,
                sender_id=current_user.id,
                sender_name=sender_name,
                title=req.title,
                body=req.body,
                send_email=req.send_email,
                users_notified=count_users,
                agents_notified=count_agents,
                emails_sent=count_emails,
            )
        )
        if submission_id is not None:
            await broadcast_submission_dao.record_counts(
                submission_id, users=count_users, agents=count_agents, emails=count_emails
            )
        await flush_request_transaction()

    return {
        "ok": True,
        "broadcast_id": broadcast_id,
        "users_notified": count_users,
        "agents_notified": count_agents,
        "emails_sent": count_emails,
    }
