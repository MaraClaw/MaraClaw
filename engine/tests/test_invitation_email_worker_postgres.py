"""The invitation email worker against real PostgreSQL: relay verdicts, per-address backoff and interrupted handoffs.

Opt-in like the other admission modules (`BOOTSTRAP_TEST_DATABASE_URL`). Mail goes to the loopback capture server, or
to a fake `send_smtp_email` held inside its thread when the test needs an SMTP send that outlives its caller.
"""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from email import message_from_string
from pathlib import Path

import anyio
import pytest

from app.core.email import SMTPHandoff
from app.db.errors import DbError
from app.db.session import get_connection
from app.services import invitation_email_worker as worker, system_email_service
from app.services.system_email_service import EmailHandoffOutcome, OutgoingEmail, SendThreads, SystemEmailConfig
from company_admission_fixtures import AdmissionScenario, admission_scenario
from invitation_fixtures import PUBLIC_BASE, deliveries, make_due, queue_invitation, sent_link, use_relay
from smtp_capture_server import SMTPScript, serve_smtp

__all__ = ["admission_scenario"]


@pytest.mark.parametrize(
    ("script", "status", "error", "dialed_after_due"),
    [
        (SMTPScript(), "sent", None, 1),
        (SMTPScript(data_reply="554 rejected for policy"), "failed", "smtp_554", 1),
        (SMTPScript(data_reply="451 local error"), "pending", "smtp_451", 2),
        (SMTPScript(close_after_payload=True), "uncertain", "SMTPServerDisconnected", 1),
    ],
    ids=["accepted", "rejected", "deferred", "hung-up-after-payload"],
)
async def test_the_relay_verdict_decides_whether_an_invitation_is_ever_sent_again(
    admission_scenario: AdmissionScenario,
    tmp_path: Path,
    script: SMTPScript,
    status: str,
    error: str | None,
    dialed_after_due: int,
):
    # Given one queued invitation and a relay with a scripted answer to the message.
    scenario = admission_scenario
    with serve_smtp(tmp_path, script) as relay:
        await use_relay(scenario, relay.port)
        _ = await queue_invitation(scenario, "invitee@example.com")

        # When the worker runs, and runs again once any retry and lease could have come due.
        await worker.run_pass()
        settled = (await deliveries(scenario))["invitee@example.com"]
        await make_due(scenario)
        await worker.run_pass()
        dialed = len(relay.opened)

    # Then only an explicit deferral is retried: acceptance, rejection and a lost verdict are each final and distinct.
    assert (settled.status, settled.attempts, settled.last_error) == (status, 1, error)
    assert dialed == dialed_after_due
    if status == "pending":
        assert settled.available_at is not None
        assert timedelta(seconds=55) < settled.available_at - datetime.now(UTC) <= timedelta(seconds=60)
        assert settled.handed_off_at is None


async def test_a_deferred_address_backs_off_alone_and_an_accepted_one_is_never_resent(
    admission_scenario: AdmissionScenario, tmp_path: Path
):
    # Given a relay that defers one recipient and accepts the other, and an invitation queued for each.
    scenario = admission_scenario
    script = SMTPScript(refused_recipients=frozenset({"busy@example.com"}), recipient_reply="452 mailbox busy")
    with serve_smtp(tmp_path, script) as relay:
        await use_relay(scenario, relay.port)
        for email in ("busy@example.com", "ready@example.com"):
            _ = await queue_invitation(scenario, email)

        # When the worker runs three times: once, again before the retry is due, and after it is due.
        await worker.run_pass()
        first = await deliveries(scenario)
        await worker.run_pass()
        dialed_before_due = len(relay.opened)
        await make_due(scenario)
        await worker.run_pass()
        sessions = [await anyio.to_thread.run_sync(relay.sessions.get, True, 10) for _ in range(len(relay.opened))]

    # Then only the deferred address was tried again, on its own schedule.
    assert {email: (row.status, row.attempts) for email, row in first.items()} == {
        "busy@example.com": ("pending", 1),
        "ready@example.com": ("sent", 1),
    }
    assert dialed_before_due == 2
    assert sorted(email for session in sessions for email in session.accepted) == ["ready@example.com"]
    assert sorted(email for session in sessions for email in session.refused) == ["busy@example.com"] * 2
    assert (await deliveries(scenario))["busy@example.com"].attempts == 2


class HeldSender:
    """A fake `send_smtp_email` that holds the first message inside its SMTP thread until the test releases it."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop: asyncio.AbstractEventLoop = loop
        self.entered: asyncio.Event = asyncio.Event()
        self.release: threading.Event = threading.Event()
        self.texts: list[str] = []

    def __call__(self, **kwargs: object) -> None:
        handoff = kwargs["handoff"]
        assert isinstance(handoff, SMTPHandoff)
        message = kwargs["msg_string"]
        assert isinstance(message, str)
        parts = [part.get_payload(decode=True) for part in message_from_string(message).walk()]
        self.texts.append("".join(part.decode() for part in parts if isinstance(part, bytes)))
        handoff.payload_started = True
        if len(self.texts) == 1:
            _ = self.loop.call_soon_threadsafe(self.entered.set)
            assert self.release.wait(timeout=10)
        handoff.accepted = True


async def test_a_cancelled_handoff_keeps_its_capacity_until_its_thread_returns_and_then_settles_uncertain(
    admission_scenario: AdmissionScenario, monkeypatch: pytest.MonkeyPatch
):
    # Given company SMTP whose first message is held inside its thread, room for one send, and two invitations of
    # which only the first is due yet.
    scenario = admission_scenario
    await use_relay(scenario, 9)
    sender = HeldSender(asyncio.get_running_loop())
    monkeypatch.setattr(system_email_service, "send_smtp_email", sender)
    monkeypatch.setattr(worker, "BATCH_SIZE", 1)
    bound_at_handoff: list[object] = []
    real_handoff = worker.attempt_handoff

    async def observed_handoff(
        config: SystemEmailConfig, email: OutgoingEmail, threads: SendThreads
    ) -> EmailHandoffOutcome:
        bound_at_handoff.append(get_connection())
        return await real_handoff(config, email, threads)

    monkeypatch.setattr(worker, "attempt_handoff", observed_handoff)
    first_code = await queue_invitation(scenario, "first@example.com")
    second_code = await queue_invitation(scenario, "second@example.com")
    await scenario.db.execute(
        "UPDATE invitation_email_deliveries SET available_at = now() + interval '1 hour' WHERE invitation_id = "
        "(SELECT id FROM invitation_codes WHERE invited_email = 'second@example.com')"
    )

    # When the pass is cancelled while the first message is with SMTP, the second comes due, and a pass runs.
    running = asyncio.create_task(worker.run_pass())
    await asyncio.wait_for(sender.entered.wait(), 10)
    _ = running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await scenario.db.execute("UPDATE invitation_email_deliveries SET available_at = now() - interval '1 second'")
    await worker.run_pass()
    while_held = await deliveries(scenario)

    # And then the thread returns, the first lease lapses and the worker, with room for both, runs once more.
    sender.release.set()
    await asyncio.wait_for(system_email_service.wait_for_abandoned_sends(), 10)
    await make_due(scenario)
    monkeypatch.setattr(worker, "BATCH_SIZE", 2)
    await worker.run_pass()
    final = await deliveries(scenario)

    # Then the worker held no connection when it handed either message to SMTP, and the abandoned send kept its
    # slot: the second invitation waited unclaimed.
    assert bound_at_handoff == [None, None]
    assert (while_held["first@example.com"].status, while_held["first@example.com"].handed_off_at is not None) == (
        "pending",
        True,
    )
    assert (while_held["second@example.com"].status, while_held["second@example.com"].attempts) == ("pending", 0)
    # And the interrupted handoff was settled uncertain, never sent again, while the second went out.
    assert (final["first@example.com"].status, final["first@example.com"].last_error) == (
        "uncertain",
        "handoff_interrupted",
    )
    assert (final["second@example.com"].status, final["second@example.com"].attempts) == ("sent", 1)
    assert len(sender.texts) == 2
    assert f"{PUBLIC_BASE}/transfer#code={first_code}\n" in sender.texts[0]
    assert f"{PUBLIC_BASE}/transfer#code={second_code}\n" in sender.texts[1]


async def test_a_failed_transport_lookup_hands_nothing_off_and_the_original_message_goes_out_once_later(
    admission_scenario: AdmissionScenario, tmp_path: Path
):
    # Given one queued invitation and company SMTP whose stored settings cannot be read for a moment.
    scenario = admission_scenario
    with serve_smtp(tmp_path) as relay:
        await use_relay(scenario, relay.port)
        code = await queue_invitation(scenario, "invitee@example.com")
        await scenario.db.execute("ALTER TABLE tenant_settings RENAME TO tenant_settings_offline")

        # When a pass fails on that lookup, the settings come back, the claim lapses and the worker runs again.
        with pytest.raises(ExceptionGroup) as failed:
            await worker.run_pass()
        after_failure = (await deliveries(scenario))["invitee@example.com"]
        dialed_by_failed_pass = len(relay.opened)
        await scenario.db.execute("ALTER TABLE tenant_settings_offline RENAME TO tenant_settings")
        await make_due(scenario)
        await worker.run_pass()
        sessions = [await anyio.to_thread.run_sync(relay.sessions.get, True, 10) for _ in range(len(relay.opened))]

    # Then the failed pass reported the database error and marked no handoff, so the retry was not taken for an
    # uncertain send: the original message went out exactly once.
    assert failed.group_contains(DbError)
    assert (dialed_by_failed_pass, after_failure.status, after_failure.handed_off_at) == (0, "pending", None)
    final = (await deliveries(scenario))["invitee@example.com"]
    assert (final.status, final.attempts) == ("sent", 2)
    assert [sent_link(session) for session in sessions] == [
        ("invitee@example.com", f"{PUBLIC_BASE}/transfer#code={code}")
    ]
