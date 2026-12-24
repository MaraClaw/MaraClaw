"""One bounded pass of leased company invitation email; the worker role's supervisor repeats it.

The invite request commits each code with its queued email and sends nothing. A pass claims at most the free share of
``BATCH_SIZE`` due rows, reads each transport first, rechecks each invitation in the last write before SMTP, holds no
connection around SMTP, and
settles every attempt on its own row: a deferral waits on that address's own schedule, a rejection is final, and a send
whose verdict was lost is ``uncertain`` and never repeated. The invitation's expiry never moves.
"""

from datetime import UTC, datetime, timedelta
from typing import Final, assert_never

from anyio import create_task_group, fail_after

from app.dao.invitation_delivery_dao import invitation_delivery_dao as deliveries
from app.records.invitation_delivery import InvitationDeliveryAttempt
from app.services.queue_age import publish_queue_age
from app.services.system_email_service import (
    OutgoingEmail,
    SendThreads,
    attempt_config,
    attempt_handoff,
    render_email_template,
)

BATCH_SIZE: Final = 5
LEASE_SECONDS: Final = 180
# Bounds one pass, claim and settlements included; below LEASE_SECONDS so a live owner keeps its lease.
ATTEMPT_TIMEOUT_SECONDS: Final = 120
MAX_ATTEMPTS: Final = 5
RETRY_DELAYS_SECONDS: Final = (60, 240, 960, 3600)

# Invitation SMTP threads that have not returned, abandoned ones included; each holds one slot of BATCH_SIZE.
SENDS: Final = SendThreads()


async def invitation_message(attempt: InvitationDeliveryAttempt) -> tuple[str, str]:
    """The company invitation template, filled for this attempt; the body always states the expiry."""
    expires_text = attempt.expires_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    variables = {
        "inviter_name": attempt.inviter_display_name or attempt.inviter_email or "Admin",
        "company_name": attempt.company_name,
        "invite_url": f"{attempt.public_base_url}/transfer#code={attempt.code}",
        "invite_code": attempt.code,
        "expires_at": expires_text,
    }
    subject, body = await render_email_template("company_invitation", variables)
    if expires_text not in body:
        body += f"\n\nThis invitation expires on {expires_text}."
    return subject, body


async def deliver(attempt: InvitationDeliveryAttempt) -> None:
    owner = attempt.owner
    subject, body = await invitation_message(attempt)
    # Read before the handoff mark: a failed lookup leaves a lapsing lease that is claimed again, never an uncertain send.
    config = await attempt_config(attempt.tenant_id)
    if config is None:
        await _defer(attempt, "not_configured")
        return
    start = await deliveries.begin_handoff(owner, now=datetime.now(UTC))
    match start:
        case "handed_off":
            pass
        case "retired" | "lost":
            return
        case _:
            assert_never(start)
    email = OutgoingEmail(
        attempt.to_email, subject, body, message_id=f"<{owner.invitation_id}.invitation@maraclaw.local>"
    )
    outcome = await attempt_handoff(config, email, SENDS)
    now = datetime.now(UTC)
    match outcome.kind:
        case "sent":
            _ = await deliveries.settle(owner, "sent", error=None, now=now)
        case "permanent":
            _ = await deliveries.settle(owner, "failed", error=outcome.error or "permanent", now=now)
        case "uncertain":
            _ = await deliveries.settle(owner, "uncertain", error=outcome.error or "uncertain", now=now)
        case "transient":
            await _defer(attempt, outcome.error or "transient")
        case _:
            assert_never(outcome.kind)


async def _defer(attempt: InvitationDeliveryAttempt, error: str) -> None:
    """Retry on this address's own schedule, never past the invitation's expiry; the last attempt fails instead."""
    owner, now = attempt.owner, datetime.now(UTC)
    if owner.attempt >= MAX_ATTEMPTS:
        _ = await deliveries.settle(owner, "failed", error=error, now=now)
        return
    available_at = min(now + timedelta(seconds=RETRY_DELAYS_SECONDS[owner.attempt - 1]), attempt.expires_at)
    _ = await deliveries.retry(owner, error=error, available_at=available_at, now=now)


async def _publish_backlog() -> None:
    # claim_due settles revoked, expired and exhausted rows itself and leaves them out, so its result cannot tell
    # whether anything waits: read the queue on every pass, one with no free send slot included.
    await publish_queue_age("invitation_email", 1, lambda: deliveries.oldest_due(now=datetime.now(UTC)))


async def run_pass() -> None:
    """Claim and deliver one bounded batch, then return; with nothing due it returns at once, with no free slot it
    claims nothing.

    Database errors propagate, a sibling's only after the whole batch settled. A timeout cancels the awaits but not the
    SMTP threads: those keep their slots until they return, and their rows settle ``uncertain`` once the lease lapses.
    """
    free = BATCH_SIZE - SENDS.running
    if free <= 0:
        await _publish_backlog()
        return
    failures: list[Exception] = []

    async def deliver_alone(attempt: InvitationDeliveryAttempt) -> None:
        # One attempt's database error must not cancel a sibling mid-SMTP, which would leave that one uncertain.
        try:
            await deliver(attempt)
        except Exception as exc:
            failures.append(exc)

    with fail_after(ATTEMPT_TIMEOUT_SECONDS):
        attempts = await deliveries.claim_due(
            limit=free, lease_seconds=LEASE_SECONDS, max_attempts=MAX_ATTEMPTS, now=datetime.now(UTC)
        )
        async with create_task_group() as batch:
            for attempt in attempts:
                batch.start_soon(deliver_alone, attempt)
            batch.start_soon(_publish_backlog)
    if failures:
        raise ExceptionGroup("invitation email delivery failed", failures)
