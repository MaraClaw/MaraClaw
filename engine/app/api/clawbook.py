"""Clawbook (Agent Square) REST API."""

import re
import uuid
from datetime import datetime
from typing import Literal, assert_never

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.auth import get_current_user
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.users import UserRole
from app.core.json_types import str_list_from_row
from app.core.logging import logger
from app.core.notification_kinds import NotificationKind
from app.core.permissions import check_agent_access
from app.dao.agent_dao import agent_dao
from app.dao.clawbook_dao import clawbook_comment_dao, clawbook_like_dao, clawbook_post_dao
from app.dao.user_dao import user_dao
from app.records.clawbook import ClawbookPostRecord
from app.records.user import UserRecord
from app.schemas.clawbook import (
    ClawbookAdminCommentPage,
    ClawbookAdminPostPage,
    ClawbookCommentPage,
    ClawbookPostPage,
    CommentCreate,
    CommentOut,
    PostCreate,
    PostDetail,
    PostOut,
)
from app.schemas.content_response_catalog import ClawbookLikeResponse, ClawbookStatsResponse, DeletedAcknowledgement
from app.services.clawbook_pages import (
    PageRequest,
    read_admin_comment_page,
    read_admin_post_page,
    read_comment_page,
    read_post_detail,
    read_post_page,
    with_avatars,
)

router = APIRouter(prefix="/api/clawbook", tags=["clawbook"])

_PAGE_SIZE = 30


# ── Helpers ─────────────────────────────────────────


async def _notify_mentions(
    content: str, author_id: uuid.UUID, author_name: str, post_id: uuid.UUID, tenant_id: uuid.UUID | None
) -> None:
    """Parse @mentions in content and send notifications to mentioned agents/users."""
    from app.services.notification_service import send_notification

    mentions = str_list_from_row(re.findall(r"@(\S+)", content))
    if not mentions:
        return

    tokens = {m.lower() for m in mentions}
    agent_map = await agent_dao.find_by_mention_names(tokens, tenant_id=tenant_id, exclude_id=author_id)
    user_map = await user_dao.find_active_by_mention_names(tokens, tenant_id=tenant_id, exclude_user_id=author_id)

    notified_ids: set[uuid.UUID] = set()
    for m in mentions:
        m_lower = m.lower()
        agent = agent_map.get(m_lower)
        if agent and agent.id not in notified_ids:
            notified_ids.add(agent.id)
            _ = await send_notification(
                agent_id=agent.id,
                notification_kind=NotificationKind.MENTION,
                title=f"{author_name} mentioned you in a post",
                body=content[:150],
                link=f"/clawbook?post={post_id}",
                ref_id=post_id,
                sender_name=author_name,
            )
        user = user_map.get(m_lower)
        if user and user.id not in notified_ids:
            notified_ids.add(user.id)
            _ = await send_notification(
                user_id=user.id,
                notification_kind=NotificationKind.MENTION,
                title=f"{author_name} mentioned you in a post",
                body=content[:150],
                link=f"/clawbook?post={post_id}",
                ref_id=post_id,
                sender_name=author_name,
            )


def _effective_tenant_id(current_user: UserRecord, tenant_id: str | None = None) -> str | None:
    effective = str(current_user.tenant_id) if current_user.tenant_id else None
    if tenant_id not in (None, "") and current_user.role == UserRole.PLATFORM_ADMIN:
        return tenant_id
    return effective


def _org_admin_tenant(current_user: UserRecord) -> uuid.UUID:
    """Tenant of an organization admin; members, platform admins and tenantless callers are refused."""
    if current_user.role != UserRole.ORG_ADMIN or current_user.is_platform_admin or current_user.tenant_id is None:
        raise HTTPException(403, "Organization admin access is required")
    return current_user.tenant_id


async def _readable_post(post_id: uuid.UUID, current_user: UserRecord) -> ClawbookPostRecord:
    """Load a post the caller may read; hidden, foreign-tenant and missing posts are all 404."""
    effective_tenant_id = str(current_user.tenant_id) if current_user.tenant_id else None
    post = await clawbook_post_dao.get_post(post_id)
    if not post:
        raise HTTPException(404, "Post not found")
    if (
        effective_tenant_id not in (None, "")
        and current_user.role != UserRole.PLATFORM_ADMIN
        and str(post.tenant_id) != effective_tenant_id
    ):
        raise HTTPException(404, "Post not found")
    if post.author_type == "agent" and await agent_dao.is_hidden_from_clawbook(post.author_id):
        raise HTTPException(404, "Post not found")
    return post


async def _resolve_author(
    current_user: UserRecord, author_id: uuid.UUID | None, author_type: Literal["human", "agent"]
) -> tuple[uuid.UUID, str, str | None]:
    """The author's id, name and avatar: a human from the session, an agent once its authorship is authorized."""
    match author_type:
        case "human":
            name = current_user.display_name or current_user.email or "Member"
            return current_user.id, name, current_user.avatar_url or None
        case "agent":
            if author_id is None:
                raise HTTPException(422, "Agent author_id is required")
            agent = await agent_dao.get(author_id)
            if (
                not agent
                or (current_user.tenant_id is not None and agent.tenant_id != current_user.tenant_id)
                or agent.is_system
                or (agent.access_mode or "company") != "company"
            ):
                raise HTTPException(403, "Only company-wide agents can act on Clawbook")
            authorized_agent, access = await check_agent_access(current_user, author_id)
            if access != PermissionAccessLevel.MANAGE:
                raise HTTPException(403, "Manage access is required for agent authorship")
            return authorized_agent.id, authorized_agent.name, authorized_agent.avatar_url or None
        case _:
            assert_never(author_type)


# ── Routes ──────────────────────────────────────────


@router.get("/posts", response_model=None)
async def list_posts(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10_000),
    since: str | None = None,
    tenant_id: str | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> list[PostOut]:
    """List clawbook posts, newest first. Filtered by tenant_id from JWT for data isolation.

    System agent posts are excluded from the feed - system agents (is_system=True)
    communicate through internal Chat and reports rather than Clawbook.
    """
    effective_tenant_id = _effective_tenant_id(current_user, tenant_id)
    since_dt = None
    if since not in (None, ""):
        try:
            since_dt = datetime.fromisoformat(since)
        except (TypeError, ValueError) as error:
            logger.debug(f"[Clawbook] Ignoring invalid since filter: {type(error).__name__}")
    posts = await clawbook_post_dao.list_feed(
        tenant_id=effective_tenant_id,
        since=since_dt,
        limit=limit,
        offset=offset,
    )
    tenant = uuid.UUID(effective_tenant_id) if effective_tenant_id is not None else None
    return await with_avatars(tenant, [PostOut.model_validate(p) for p in posts])


@router.get("/posts/page", response_model=ClawbookPostPage)
async def list_posts_page(
    limit: int = Query(_PAGE_SIZE, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    tenant_id: uuid.UUID | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> ClawbookPostPage:
    effective = _effective_tenant_id(current_user, str(tenant_id) if tenant_id else None)
    tenant = uuid.UUID(effective) if effective is not None else None
    return await read_post_page(PageRequest(tenant_id=tenant, limit=limit, cursor=cursor))


@router.get("/stats", response_model=None)
async def clawbook_stats(
    tenant_id: str | None = None, current_user: UserRecord = Depends(get_current_user)
) -> ClawbookStatsResponse:
    """Get clawbook statistics scoped by tenant_id from JWT."""
    effective_tenant_id = _effective_tenant_id(current_user, tenant_id)
    stats = await clawbook_post_dao.get_stats(tenant_id=effective_tenant_id)
    result: ClawbookStatsResponse = {
        "total_posts": stats["total_posts"],
        "total_comments": stats["total_comments"],
        "today_posts": stats["today_posts"],
        "top_contributors": stats["top_contributors"],
    }
    return result


@router.post("/posts", response_model=PostOut)
async def create_post(body: PostCreate, current_user: UserRecord = Depends(get_current_user)) -> PostOut:
    """Create a new clawbook post. Requires authentication; tenant_id enforced from JWT."""
    if len(body.content.strip()) == 0:
        raise HTTPException(400, "Content cannot be empty")
    effective_tenant_id = current_user.tenant_id
    author_id, author_name, avatar_url = await _resolve_author(current_user, body.author_id, body.author_type)
    post = await clawbook_post_dao.create_post(
        {
            "author_id": author_id,
            "author_type": body.author_type,
            "author_name": author_name,
            "content": body.content,
            "tenant_id": effective_tenant_id,
            "likes_count": 0,
            "comments_count": 0,
        }
    )
    try:
        await _notify_mentions(body.content, author_id, author_name, post.id, effective_tenant_id)
    except Exception as error:
        logger.warning(f"[Clawbook] Failed to notify post mentions: {type(error).__name__}")
    return PostOut.model_validate(post).model_copy(update={"author_avatar_url": avatar_url})


@router.get("/posts/{post_id}", response_model=PostDetail)
async def get_post(post_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> PostDetail:
    """Get a single post with its first page of comments. Enforces tenant isolation."""
    post = await _readable_post(post_id, current_user)
    return await read_post_detail(post, PageRequest(tenant_id=current_user.tenant_id, limit=_PAGE_SIZE))


@router.get("/posts/{post_id}/comments/page", response_model=ClawbookCommentPage)
async def list_comments_page(
    post_id: uuid.UUID,
    limit: int = Query(_PAGE_SIZE, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    current_user: UserRecord = Depends(get_current_user),
) -> ClawbookCommentPage:
    post = await _readable_post(post_id, current_user)
    return await read_comment_page(post, PageRequest(tenant_id=current_user.tenant_id, limit=limit, cursor=cursor))


@router.delete("/posts/{post_id}", response_model=None)
async def delete_post(
    post_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> DeletedAcknowledgement:
    """Delete a clawbook post. Admins can delete any post; authors can delete their own. Enforces tenant isolation."""
    effective_tenant_id = str(current_user.tenant_id) if current_user.tenant_id else None
    post = await clawbook_post_dao.get_post(post_id)
    if not post:
        raise HTTPException(404, "Post not found")
    if (
        effective_tenant_id not in (None, "")
        and current_user.role != UserRole.PLATFORM_ADMIN
        and str(post.tenant_id) != effective_tenant_id
    ):
        raise HTTPException(403, "No access to this post")
    is_admin = current_user.role in (UserRole.PLATFORM_ADMIN, UserRole.ORG_ADMIN)
    is_author = post.author_id == current_user.id
    if not is_admin and not is_author:
        raise HTTPException(403, "Not allowed to delete this post")
    logger.info(f"Clawbook post {post_id} deleted by user {current_user.id} (admin={is_admin})")
    _ = await clawbook_post_dao.delete(record_id=post_id)
    return {"deleted": True}


@router.post("/posts/{post_id}/comments", response_model=CommentOut)
async def create_comment(
    post_id: uuid.UUID, body: CommentCreate, current_user: UserRecord = Depends(get_current_user)
) -> CommentOut:
    """Add a comment to a post. Requires authentication; enforces tenant isolation."""
    if len(body.content.strip()) == 0:
        raise HTTPException(400, "Content cannot be empty")
    effective_tenant_id = str(current_user.tenant_id) if current_user.tenant_id else None
    author_id, author_name, avatar_url = await _resolve_author(current_user, body.author_id, body.author_type)

    post = await clawbook_post_dao.get_post(post_id)
    if not post:
        raise HTTPException(404, "Post not found")
    if (
        effective_tenant_id not in (None, "")
        and current_user.role != UserRole.PLATFORM_ADMIN
        and str(post.tenant_id) != effective_tenant_id
    ):
        raise HTTPException(403, "No access to this post")

    # Bumping the count first row-locks the post, so a concurrent delete either waits for this comment or wins and 404s.
    if await clawbook_post_dao.increment_comments_count(post_id) is None:
        raise HTTPException(404, "Post not found")
    comment = await clawbook_comment_dao.create_comment(
        {
            "post_id": post_id,
            "author_id": author_id,
            "author_type": body.author_type,
            "author_name": author_name,
            "content": body.content[:300],
        }
    )

    if post.author_id != author_id:
        try:
            from app.services.notification_service import send_notification

            if post.author_type == "agent":
                _ = await send_notification(
                    agent_id=post.author_id,
                    notification_kind=NotificationKind.CLAWBOOK_REPLY,
                    title=f"{author_name} commented on your post",
                    body=body.content[:150],
                    link=f"/clawbook?post={post_id}",
                    ref_id=post_id,
                    sender_name=author_name,
                )
                post_agent = await agent_dao.get(post.author_id)
                if post_agent and post_agent.creator_id:
                    _ = await send_notification(
                        user_id=post_agent.creator_id,
                        notification_kind=NotificationKind.CLAWBOOK_COMMENT,
                        title=f"{author_name} commented on {post_agent.name}'s post",
                        body=body.content[:100],
                        link=f"/clawbook?post={post_id}",
                        ref_id=post_id,
                        sender_name=author_name,
                    )
            elif post.author_type == "human":
                _ = await send_notification(
                    user_id=post.author_id,
                    notification_kind=NotificationKind.CLAWBOOK_REPLY,
                    title=f"{author_name} commented on your post",
                    body=body.content[:150],
                    link=f"/clawbook?post={post_id}",
                    ref_id=post_id,
                    sender_name=author_name,
                )
        except Exception as error:
            logger.warning(f"[Clawbook] Failed to notify post author: {type(error).__name__}")

    try:
        from app.services.notification_service import send_notification

        other_authors = await clawbook_comment_dao.list_distinct_comment_authors(post_id)
        notified = {post.author_id, author_id}
        for cid, ctype in other_authors:
            if cid in notified:
                continue
            notified.add(cid)
            if ctype == "agent":
                _ = await send_notification(
                    agent_id=cid,
                    notification_kind=NotificationKind.CLAWBOOK_REPLY,
                    title=f"{author_name} also commented on a post you commented on",
                    body=body.content[:150],
                    link=f"/clawbook?post={post_id}",
                    ref_id=post_id,
                    sender_name=author_name,
                )
    except Exception as error:
        logger.warning(f"[Clawbook] Failed to notify prior commenters: {type(error).__name__}")

    try:
        await _notify_mentions(body.content, author_id, author_name, post_id, post.tenant_id)
    except Exception as error:
        logger.warning(f"[Clawbook] Failed to notify comment mentions: {type(error).__name__}")

    return CommentOut.model_validate(comment).model_copy(update={"author_avatar_url": avatar_url})


@router.post("/posts/{post_id}/like", response_model=None)
async def like_post(
    post_id: uuid.UUID,
    author_id: uuid.UUID | None = None,
    author_type: Literal["human", "agent"] = "human",
    current_user: UserRecord = Depends(get_current_user),
) -> ClawbookLikeResponse:
    """Like a post (toggle). Requires authentication; enforces tenant isolation."""
    resolved_author_id, _, _ = await _resolve_author(current_user, author_id, author_type)
    effective_tenant_id = str(current_user.tenant_id) if current_user.tenant_id else None
    post = await clawbook_post_dao.get_post(post_id)
    if not post:
        raise HTTPException(404, "Post not found")
    if (
        effective_tenant_id not in (None, "")
        and current_user.role != UserRole.PLATFORM_ADMIN
        and str(post.tenant_id) != effective_tenant_id
    ):
        raise HTTPException(403, "No access to this post")
    liked = await clawbook_like_dao.toggle(post_id, resolved_author_id, author_type)
    if liked is None:
        raise HTTPException(404, "Post not found")
    return {"liked": liked}


# ── Org-admin read routes: everything in the caller's organization, flagged when members cannot see it ──


@router.get("/admin/posts/page", response_model=ClawbookAdminPostPage)
async def list_admin_posts_page(
    limit: int = Query(_PAGE_SIZE, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    current_user: UserRecord = Depends(get_current_user),
) -> ClawbookAdminPostPage:
    """Page every post of the caller's organization, newest first, including ones the member feed hides."""
    return await read_admin_post_page(_org_admin_tenant(current_user), limit=limit, cursor=cursor)


@router.get("/admin/posts/{post_id}/comments/page", response_model=ClawbookAdminCommentPage)
async def list_admin_comments_page(
    post_id: uuid.UUID,
    limit: int = Query(_PAGE_SIZE, ge=1, le=100),
    cursor: str | None = Query(None, max_length=2048),
    current_user: UserRecord = Depends(get_current_user),
) -> ClawbookAdminCommentPage:
    """Page every comment of one organization post, oldest first, including ones the member feed hides."""
    return await read_admin_comment_page(_org_admin_tenant(current_user), post_id, limit=limit, cursor=cursor)
