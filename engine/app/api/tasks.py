"""Task management API routes."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.domain.tasks import TaskStatus, TaskType
from app.core.permissions import check_agent_access
from app.core.security import get_current_user
from app.dao.task_dao import task_dao, task_log_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.task import TaskRecord
from app.records.user import UserRecord
from app.schemas.channel_response_contracts import TaskTriggerResponse
from app.schemas.schemas import (
    TaskCreate,
    TaskLogCreate,
    TaskLogOut,
    TaskLogPage,
    TaskLogPageCursor,
    TaskOut,
    TaskPage,
    TaskPageCursor,
    TaskUpdate,
)

router = APIRouter(prefix="/agents/{agent_id}/tasks", tags=["tasks"])


async def _enrich_task_out(task: TaskRecord) -> TaskOut:
    """Convert TaskRecord to TaskOut with creator_username populated."""
    out = TaskOut.model_validate(task)
    if task.created_by:
        user = await user_dao.get_with_identity(task.created_by)
        if user:
            out.creator_username = user.display_name or user.email or "User"
    return out


async def _task_outs(tasks: Sequence[TaskRecord]) -> list[TaskOut]:
    """Convert records to TaskOut with creator labels resolved in one lookup."""
    creator_ids = {t.created_by for t in tasks if t.created_by}
    creator_map = await user_dao.labels_for_ids(list(creator_ids)) if creator_ids else {}
    out_list: list[TaskOut] = []
    for t in tasks:
        t_out = TaskOut.model_validate(t)
        t_out.creator_username = creator_map.get(t.created_by)
        out_list.append(t_out)
    return out_list


@router.get("/", response_model=list[TaskOut])
async def list_tasks(
    agent_id: uuid.UUID,
    status_filter: TaskStatus | None = None,
    type_filter: TaskType | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> list[TaskOut]:
    """List tasks for an agent."""
    _ = await check_agent_access(current_user, agent_id)
    tasks_list = await task_dao.list_for_agent(agent_id, status=status_filter, task_type=type_filter)
    return await _task_outs(tasks_list)


@router.get("/page", response_model=TaskPage)
async def list_task_page(
    agent_id: uuid.UUID,
    status_filter: TaskStatus | None = None,
    type_filter: TaskType | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> TaskPage:
    """Newest-first page of an agent's tasks; the cursor is bound to the agent and the filters."""
    _ = await check_agent_access(current_user, agent_id)
    before = None
    if cursor is not None:
        try:
            position = TaskPageCursor.decode(cursor, agent_id, status_filter, type_filter)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from None
        before = (position.created_at, position.id)
    rows = await task_dao.list_page_for_agent(
        agent_id, status=status_filter, task_type=type_filter, limit=limit, before=before
    )
    items = await _task_outs(rows[:limit])
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        next_cursor = TaskPageCursor(
            version=1,
            agent_id=agent_id,
            status=status_filter,
            type=type_filter,
            created_at=last.created_at,
            id=last.id,
        ).encode()
    return TaskPage(items=items, next_cursor=next_cursor)


@router.post("/", response_model=TaskOut, status_code=status.HTTP_201_CREATED)
async def create_task(
    agent_id: uuid.UUID, data: TaskCreate, current_user: UserRecord = Depends(get_current_user)
) -> TaskOut:
    """Create a new task for an agent."""
    _ = await check_agent_access(current_user, agent_id)
    task = await task_dao.create(
        obj_in={
            "agent_id": agent_id,
            "title": data.title,
            "description": data.description,
            "type": data.type,
            "priority": data.priority,
            "due_date": data.due_date,
            "created_by": current_user.id,
            "supervision_target_name": data.supervision_target_name,
            "supervision_channel": data.supervision_channel,
            "remind_schedule": data.remind_schedule,
        }
    )

    task_out = await _enrich_task_out(task)

    # Claimed in the request transaction, so a start that never runs is recovered through the lease.
    # The goal itself starts after the request commits. An agent already at its limit of task goals leaves the new task
    # pending, with a log row saying why.
    if data.type == "todo":
        from app.api.background_tasks import schedule_background_task
        from app.services.task_executor import execute_task
        from app.services.task_lease import BUSY_AGENT_LOG, claim_task

        claim = await claim_task(task.id, agent_id)
        if claim is None:
            _ = await task_log_dao.create(obj_in={"task_id": task.id, "content": BUSY_AGENT_LOG})
        else:
            schedule_background_task(execute_task(task.id, agent_id, claim), "execute task")

    return task_out


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(
    agent_id: uuid.UUID, task_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> TaskOut:
    """Read one authorized task to reconcile a completed execution without replaying history."""
    _ = await check_agent_access(current_user, agent_id)
    task = await task_dao.get_for_agent(task_id, agent_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    return (await _task_outs([task]))[0]


@router.patch("/{task_id}", response_model=TaskOut)
async def update_task(
    agent_id: uuid.UUID, task_id: uuid.UUID, data: TaskUpdate, current_user: UserRecord = Depends(get_current_user)
) -> TaskOut:
    """Update a task."""
    _ = await check_agent_access(current_user, agent_id)
    task = await task_dao.get_for_agent(task_id, agent_id)
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    if data.status is not None and data.status != task.status:
        from app.services.task_goal_supervisor import CHANGED_PAUSE_NOTE, stop_task_goal

        await stop_task_goal(task, CHANGED_PAUSE_NOTE)
    updated = await task_dao.update(db_obj=task, obj_in=data.model_dump(exclude_unset=True))
    return await _enrich_task_out(updated)


@router.get("/{task_id}/logs", response_model=list[TaskLogOut])
async def get_task_logs(
    agent_id: uuid.UUID, task_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> list[TaskLogOut]:
    """Get progress logs for a task."""
    _ = await check_agent_access(current_user, agent_id)
    logs = await task_log_dao.list_for_task(task_id)
    return [TaskLogOut.model_validate(log) for log in logs]


@router.get("/{task_id}/logs/page", response_model=TaskLogPage)
async def get_task_log_page(
    agent_id: uuid.UUID,
    task_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
    current_user: UserRecord = Depends(get_current_user),
) -> TaskLogPage:
    """Oldest-first page of a task's progress logs; the cursor is bound to the agent and the task."""
    _ = await check_agent_access(current_user, agent_id)
    if await task_dao.get_for_agent(task_id, agent_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    after = None
    if cursor is not None:
        try:
            position = TaskLogPageCursor.decode(cursor, agent_id, task_id)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor") from None
        after = (position.created_at, position.id)
    rows = await task_log_dao.list_page_for_task(task_id, limit=limit, after=after)
    items = [TaskLogOut.model_validate(row) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        next_cursor = TaskLogPageCursor(
            version=1, agent_id=agent_id, task_id=task_id, created_at=last.created_at, id=last.id
        ).encode()
    return TaskLogPage(items=items, next_cursor=next_cursor)


@router.post("/{task_id}/logs", response_model=TaskLogOut, status_code=status.HTTP_201_CREATED)
async def add_task_log(
    agent_id: uuid.UUID, task_id: uuid.UUID, data: TaskLogCreate, current_user: UserRecord = Depends(get_current_user)
) -> TaskLogOut:
    """Add a progress log entry to a task."""
    _ = await check_agent_access(current_user, agent_id)
    # Ensure task belongs to agent
    task = await task_dao.get_for_agent(task_id, agent_id)
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    log = await task_log_dao.create(obj_in={"task_id": task_id, "content": data.content})
    return TaskLogOut.model_validate(log)


async def _claim_refusal(agent: AgentRecord, task_id: uuid.UUID) -> HTTPException:
    """Tell the two refusals of a claim apart: the task already runs, or the agent is at its limit of task goals."""
    from app.services.task_lease import task_goal_limit

    current = await task_dao.get_for_agent(task_id, agent.id)
    if current is None:
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if (
        current.status == TaskStatus.DOING
        and current.claim_token is not None
        and current.lease_expires_at is not None
        and current.lease_expires_at > datetime.now(UTC)
    ):
        return HTTPException(
            status_code=409, detail="This task is already running. Wait for it to finish before retrying."
        )
    limit = await task_goal_limit(agent)
    return HTTPException(
        status_code=409,
        detail=(
            f"This agent is already running its maximum number of task goals ({limit}). "
            "Wait for one to finish before starting another."
        ),
    )


@router.post("/{task_id}/trigger", response_model=None)
async def trigger_task(
    agent_id: uuid.UUID, task_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> TaskTriggerResponse:
    """Manually trigger a supervision task execution (for testing)."""
    from app.core.permissions import is_agent_expired

    agent, _access = await check_agent_access(current_user, agent_id)
    if is_agent_expired(agent):
        raise HTTPException(status_code=403, detail="Agent has expired")

    task = await task_dao.get_for_agent(task_id, agent_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    from app.api.background_tasks import schedule_background_task
    from app.services.task_executor import execute_task
    from app.services.task_lease import claim_task

    claim = await claim_task(task.id, agent_id)
    if claim is None:
        raise await _claim_refusal(agent, task.id)
    schedule_background_task(execute_task(task.id, agent_id, claim), "execute task")

    return {"status": "triggered", "task_id": str(task_id)}
