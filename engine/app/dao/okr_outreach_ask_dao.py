"""Correlation between one manual OKR request and its asynchronous gateway reply."""

from datetime import datetime
from uuid import UUID

from app.db.session import connection_ctx
from app.records.gateway_message import GatewayMessageRecord
from app.records.okr_outreach import OutreachTargetRecord


class OutreachClaimLostError(RuntimeError):
    """The handoff and any deferred wake must roll back."""


async def check_delivery(claim: OutreachTargetRecord) -> None:
    async with connection_ctx() as db:
        if not await db.fetchval(
            """SELECT 1 FROM okr_outreach_targets WHERE id = %s AND claim_token = %s
               AND state = 'running' AND lease_expires_at > clock_timestamp()""",
            (claim.id, claim.claim_token),
        ):
            raise OutreachClaimLostError("Outreach claim expired")


async def bind_ask(claim: OutreachTargetRecord, message: GatewayMessageRecord) -> None:
    """Join the enqueue transaction. Waiting for a reply spends no model-retry attempt."""
    async with connection_ctx() as db:
        bound = await db.fetchval(
            """WITH waiting AS (
                 UPDATE okr_outreach_targets t SET state = 'pending', claim_token = NULL, lease_expires_at = NULL,
                    available_at = clock_timestamp() + interval '30 minutes', updated_at = clock_timestamp(),
                    attempts = attempts - 1, effects = '{"messaged":true}', detail = 'Awaiting employee reply'
                 WHERE t.id = %(target)s AND t.claim_token = %(token)s AND t.state = 'running'
                   AND t.lease_expires_at > clock_timestamp() AND t.effects->'inflight'->>'step' = 'message'
                   AND t.subject_agent_id = %(employee)s AND t.initiated_by = %(initiator)s
                   AND t.agent_id = %(sender)s AND t.tenant_id = %(tenant)s
                 RETURNING id
               ) INSERT INTO okr_outreach_asks (message_id, target_id, conversation_id)
                 SELECT %(message)s, id, %(conversation)s FROM waiting RETURNING target_id""",
            {
                "target": claim.id,
                "token": claim.claim_token,
                "employee": message.agent_id,
                "initiator": message.sender_user_id,
                "sender": message.sender_agent_id,
                "tenant": claim.tenant_id,
                "message": message.id,
                "conversation": message.conversation_id,
            },
        )
        if bound is None:
            raise OutreachClaimLostError("Outreach no longer owns this request")


async def capture_reply(message: GatewayMessageRecord, tenant_id: UUID | None, answer: str, at: datetime) -> bool:
    """Consume even late, empty or revoked asks. Only the first matching report can wake the target."""
    async with connection_ctx() as db:
        return bool(
            await db.fetchval(
                """WITH ask AS (
                 SELECT target_id, conversation_id FROM okr_outreach_asks WHERE message_id = %(message)s
               ), resumed AS (
                 UPDATE okr_outreach_targets t
                 SET effects = jsonb_set(t.effects, '{reply}', to_jsonb(%(answer)s::text)),
                     available_at = %(now)s, updated_at = %(now)s, detail = ''
                 FROM ask WHERE t.id = ask.target_id AND t.state = 'pending' AND t.available_at > %(now)s
                   AND t.tenant_id = %(tenant)s AND t.subject_agent_id = %(employee)s
                   AND t.agent_id = %(sender)s AND t.initiated_by = %(initiator)s
                   AND ask.conversation_id = %(conversation)s
               ) SELECT EXISTS (SELECT 1 FROM ask)""",
                {
                    "message": message.id,
                    "conversation": message.conversation_id,
                    "tenant": tenant_id,
                    "employee": message.agent_id,
                    "sender": message.sender_agent_id,
                    "initiator": message.sender_user_id,
                    "answer": answer.strip()[:2000],
                    "now": at,
                },
            )
        )
