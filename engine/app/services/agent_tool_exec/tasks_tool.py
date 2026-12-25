import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.api.background_tasks import schedule_background_task
from app.core.domain.tasks import TaskPriority, TaskStatus, TaskType
from app.core.logging import logger
from app.dao.task_dao import task_dao, task_log_dao
from app.db.session import connection_ctx
from app.services.agent_tool_exec.registry import ToolArguments, tool_arg_str
from app.services.storage_runtime.local_create import write_contained_file


async def _sync_tasks_to_file(agent_id: uuid.UUID, ws: Path):
    """Sync tasks from DB to legacy tasks.json, if the file already exists."""
    tasks_path = ws / "tasks.json"
    if not tasks_path.exists():
        return
    try:
        tasks = await task_dao.list_for_agent(agent_id)

        task_list = [
            {
                "title": t.title,
                "status": t.status,
                "priority": t.priority,
                "description": t.description or "",
                "created_at": t.created_at.isoformat() if t.created_at else "",
                "completed_at": t.completed_at.isoformat() if t.completed_at else "",
            }
            for t in tasks
        ]

        # In place, and through no link: the guest can point this name at another agent's file.
        _ = write_contained_file(ws, tasks_path.name, json.dumps(task_list, ensure_ascii=False, indent=2).encode())
    except Exception as e:
        logger.error(f"[AgentTools] Failed to sync tasks: {e}")


async def _manage_tasks(
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    ws: Path,
    args: ToolArguments,
) -> str:
    """Create / update / delete tasks in DB and sync to workspace."""
    action = args["action"]
    title = tool_arg_str(args["title"])
    if title is None:
        return "Missing required argument 'title'"

    if action == "create":
        try:
            task_type = TaskType(args.get("task_type", "todo"))
            priority = TaskPriority(args.get("priority", "medium"))
        except ValueError:
            return "Invalid task type or priority"
        from app.services.task_lease import BUSY_AGENT_LOG, claim_task

        # Claimed with the row in one transaction, so a start that never runs is recovered through the lease. An agent
        # already at its limit of task goals leaves the new task pending, with a log row saying why.
        async with connection_ctx():
            task = await task_dao.create(
                obj_in={
                    "agent_id": agent_id,
                    "title": title,
                    "description": args.get("description"),
                    "type": task_type,
                    "priority": priority,
                    "created_by": user_id,
                    "status": TaskStatus.PENDING,
                    "supervision_target_name": args.get("supervision_target_name"),
                    "supervision_channel": args.get("supervision_channel", "feishu"),
                    "remind_schedule": args.get("remind_schedule"),
                }
            )
            claim = await claim_task(task.id, agent_id) if task_type == "todo" else None
            if task_type == "todo" and claim is None:
                _ = await task_log_dao.create(obj_in={"task_id": task.id, "content": BUSY_AGENT_LOG})

        if task_type == "todo":
            if claim is not None:
                from app.services.task_executor import execute_task

                schedule_background_task(execute_task(task.id, agent_id, claim), f"execute task {task.id}")
            await _sync_tasks_to_file(agent_id, ws)
            if claim is None:
                return f"✅ Task created: {title} - {BUSY_AGENT_LOG}"
            return f"✅ Task created: {title} - auto-execution started"
        # Supervision task - reminder engine will pick it up
        target = args.get("supervision_target_name", "someone")
        schedule = args.get("remind_schedule", "not set")
        await _sync_tasks_to_file(agent_id, ws)
        return f"✅ Supervision task created: '{title}' - will remind {target} on schedule ({schedule})"

    if action == "update_status":
        try:
            task_status = TaskStatus(args["status"])
        except ValueError:
            return "Invalid task status"
        task = await task_dao.find_first_by_title_ilike(agent_id, title)
        if not task:
            return f"No task found matching '{title}'"
        old = task.status
        if task_status != old:
            from app.services.task_goal_supervisor import CHANGED_PAUSE_NOTE, stop_task_goal

            await stop_task_goal(task, CHANGED_PAUSE_NOTE)
        updates: dict[str, object] = {"status": task_status}
        if args["status"] == "done":
            updates["completed_at"] = datetime.now(UTC)
        _ = await task_dao.update(db_obj=task, obj_in=updates)
        await _sync_tasks_to_file(agent_id, ws)
        return f"✅ Updated '{task.title}' from {old} to {args['status']}"

    if action == "delete":
        task = await task_dao.find_first_by_title_ilike(agent_id, title)
        if not task:
            return f"No task found matching '{title}'"
        task_title = task.title
        from app.services.task_goal_supervisor import DELETED_PAUSE_NOTE, stop_task_goal

        await stop_task_goal(task, DELETED_PAUSE_NOTE, log_failure=False)
        _ = await task_dao.delete_with_logs(task.id)
        await _sync_tasks_to_file(agent_id, ws)
        return f"✅ Task deleted: {task_title}"

    return f"Unknown action: {action}"
