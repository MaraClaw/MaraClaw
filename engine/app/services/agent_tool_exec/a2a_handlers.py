from __future__ import annotations

from datetime import UTC, datetime

from app.core.domain.activity import ActivityAction
from app.core.logging import logger
from app.db.session import connection_ctx
from app.services import openclaw_routing
from app.services.activity_logger import log_activity
from app.services.openclaw_routing import enqueue_openclaw_message

from .a2a_context import A2AContext
from .delivery_target import delivery_target


async def _a2a_handle_openclaw(ctx: A2AContext) -> str:
    try:
        content = f"[From {ctx.source_agent.name}] {ctx.message_text}"
        target = delivery_target.get()
        if target is not None:
            prepared = await openclaw_routing.prepare_openclaw_message(agent=ctx.target_agent, content=content)
            # Model preparation may outlive the lease. Commit the transcript, queue and any reply binding together.
            async with connection_ctx():
                await target.check_lease()
                await ctx.record_message()
                message = await openclaw_routing.enqueue_prepared_openclaw_message(
                    prepared,
                    sender_agent_id=ctx.source_agent.id,
                    sender_user_id=ctx.owner_id,
                    conversation_id=str(ctx.chat_session.id),
                    deduplicate=target.deduplicate_pending and target.on_enqueued is None,
                )
                if target.on_enqueued is not None:
                    await target.on_enqueued(message)
        else:
            await ctx.record_message()
            _ = await enqueue_openclaw_message(
                agent=ctx.target_agent,
                content=content,
                sender_agent_id=ctx.source_agent.id,
                sender_user_id=ctx.owner_id,
                conversation_id=str(ctx.chat_session.id),
            )

        await log_activity(
            ctx.source_agent.id,
            ActivityAction.AGENT_MSG_SENT,
            f"Sent message to {ctx.target_agent.name} (queued)",
            detail={"partner": ctx.target_agent.name, "message": ctx.message_text[:200]},
        )

        last_seen = ctx.target_agent.openclaw_last_seen
        online = last_seen is not None and (datetime.now(UTC) - last_seen).total_seconds() < 300
        status_hint = "online" if online else "offline"
        return (
            f"✅ Message sent to {ctx.target_agent.name} (OpenClaw agent, currently {status_hint}). "
            "The message has been queued for delivery."
        )
    except Exception as error:
        logger.exception(f"[A2A] _a2a_handle_openclaw failed: from={ctx.source_agent.id}, to={ctx.target_agent.id}")
        return f"❌ OpenClaw send error ({type(error).__name__}): {str(error)[:200]}"
