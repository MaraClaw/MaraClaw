"""The administrator's failure notice for an OKR agent: exactly the outreach failures nothing has resolved yet."""

from collections.abc import Sequence
from typing import Final
from uuid import UUID

from app.core.notification_kinds import NotificationKind
from app.dao.agent_dao import agent_dao
from app.dao.notification_dao import notification_dao
from app.dao.okr_outreach_dao import okr_outreach_dao
from app.db.session import optional_connection_ctx
from app.records.okr_outreach import OutreachFailure, OutreachTargetRecord

BODY_CHARS: Final = 480


def _body(failures: Sequence[OutreachFailure]) -> str:
    parts: list[str] = []
    for index, failure in enumerate(failures):
        line = f"{failure.subject_name}: {failure.detail}"[: BODY_CHARS // 2]
        if len(" | ".join([*parts, line])) > BODY_CHARS:
            parts.append(f"+{len(failures) - index} more")
            break
        parts.append(line)
    return " | ".join(parts)


async def sync_failure_notice(initiated_by: UUID, agent_id: UUID, agent_name: str) -> None:
    """Make the administrator's notice list the failures still open: none removes it, a change replaces it.

    A notice that already says the same stays as it is, read or unread, and an unrelated success never clears it.
    """
    failures = await okr_outreach_dao.open_failures(initiated_by, agent_id)
    body = _body(failures)
    async with optional_connection_ctx():
        existing = await notification_dao.latest_system_task_failed(user_id=initiated_by, ref_id=agent_id)
        if existing is not None and existing.body == body:
            return
        await notification_dao.delete_system_task_failed(user_id=initiated_by, agent_id=agent_id)
        if failures:
            _ = await notification_dao.create(
                obj_in={
                    "user_id": initiated_by,
                    "type": NotificationKind.SYSTEM.value,
                    "title": f"{agent_name} task failed",
                    "body": body,
                    "link": f"/agents/{agent_id}#chat",
                    "ref_id": agent_id,
                    "sender_name": agent_name,
                    "is_read": False,
                }
            )


async def sync_for_targets(targets: Sequence[OutreachTargetRecord]) -> None:
    """Sync the notice of every administrator and OKR agent these targets belong to."""
    pairs = sorted({(target.initiated_by, target.agent_id) for target in targets})
    names = {agent.id: agent.name for agent in await agent_dao.get_many(sorted({agent_id for _, agent_id in pairs}))}
    for initiated_by, agent_id in pairs:
        if agent_id in names:
            await sync_failure_notice(initiated_by, agent_id, names[agent_id])
