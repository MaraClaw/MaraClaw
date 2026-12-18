"""System email runs its SMTP sends on its own thread lane, apart from every shared pool and from agent email.

`attempt_email` (the supervised workers), `attempt_handoff`, `send_system_email` (request handlers) and
`send_with_config` share `SYSTEM_EMAIL_LANE`. A cancelled `attempt_email` leaves at once while its thread keeps both
its lane slot and its place in the count `wait_for_abandoned_sends` waits on.

The SMTP test of an organization (`send_smtp_test`) has its own bounded `SMTP_TEST_LANE`: a slow relay can fill that
lane and its waiting places, never the system lane that carries password reset mail.
"""

import asyncio
import smtplib
import threading
from collections.abc import Awaitable, Callable

import pytest

from app.core.email import SMTPHandoff
from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError, SlotsClosedError
from app.runtime import thread_workers
from app.services import email_service, system_email_service as email
from test_email_service_lanes import CONFIG
from test_storage_thread_lanes import Probe
from thread_lane_fixtures import forbid_shared_threads, lane_gauge, turns

LANE = "system-email-lane"
TEST_LANE = "smtp-test-lane"


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> email.SystemEmailConfig:
    config = email.SystemEmailConfig(
        "from@example.com", "MaraClaw", "smtp.example.com", 465, "user", "secret", True, 42
    )

    async def resolve() -> email.SystemEmailConfig:
        return config

    monkeypatch.setattr(email, "resolve_email_config_async", resolve)
    return config


async def attempt(_config: email.SystemEmailConfig) -> None:
    outcome = await email.attempt_email("to@example.com", "subject", "body", message_id="<id@example.com>")
    assert outcome.kind == "sent"


async def send_system(_config: email.SystemEmailConfig) -> None:
    await email.send_system_email("to@example.com", "subject", "body")


async def send_configured(config: email.SystemEmailConfig) -> None:
    await email.send_with_config(config, "to@example.com", "subject", "body")


@pytest.mark.parametrize("send", [attempt, send_system, send_configured])
async def test_a_system_send_runs_on_the_system_lane_and_no_shared_pool(
    monkeypatch: pytest.MonkeyPatch,
    configured: email.SystemEmailConfig,
    send: Callable[[email.SystemEmailConfig], Awaitable[None]],
) -> None:
    # Given an SMTP send that records its thread
    names: list[str] = []
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: names.append(threading.current_thread().name))

    # When the message is sent where neither anyio's worker threads nor the default executor may be used
    with forbid_shared_threads(monkeypatch):
        await send(configured)

    # Then it was sent once, on a lane thread
    assert [name.startswith(LANE) for name in names] == [True]


async def test_a_busy_agent_lane_does_not_hold_up_system_mail_nor_the_reverse(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given each lane reduced to one thread, and the agent lane's thread occupied
    agent_lane, system_lane = ThreadLane(1, name="agent-email-lane"), ThreadLane(1, name=LANE)
    monkeypatch.setattr(email_service, "AGENT_EMAIL_LANE", agent_lane)
    monkeypatch.setattr(email, "SYSTEM_EMAIL_LANE", system_lane)
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: None)
    monkeypatch.setattr(email_service, "send_smtp_email", lambda **_kwargs: None)
    agent_busy, system_busy = Probe(), Probe()
    held = asyncio.create_task(agent_lane.run(agent_busy.work))
    try:
        await agent_busy.wait_entered(1)

        # When a system send runs, then it completes while the agent lane is occupied
        await asyncio.wait_for(attempt(configured), 5)
    finally:
        agent_busy.gate.set()
        await asyncio.wait_for(held, 5)

    # And the other way round: an agent send completes while the system lane's thread is occupied
    held = asyncio.create_task(system_lane.run(system_busy.work))
    try:
        await system_busy.wait_entered(1)
        result = await asyncio.wait_for(email_service.test_connection(CONFIG), 5)
    finally:
        system_busy.gate.set()
        await asyncio.wait_for(held, 5)
    assert result.get("smtp") == "\u2705 SMTP connected"


async def test_a_cancelled_attempt_leaves_at_once_but_keeps_its_thread_slot_and_its_place_in_the_restart_wait(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given a one-thread system lane whose only send is held inside SMTP
    monkeypatch.setattr(email, "SYSTEM_EMAIL_LANE", ThreadLane(1, name=LANE))
    probe = Probe()
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: probe.work())
    first = asyncio.create_task(email.attempt_email("to@example.com", "subject", "body", message_id="<a@example.com>"))
    await probe.wait_entered(1)

    # When the attempt is cancelled
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 5)

    # Then another send queues behind the abandoned thread, and the restart wait still waits for it
    follower = asyncio.create_task(email.send_with_config(configured, "to@example.com", "subject", "body"))
    restart_wait = asyncio.create_task(email.wait_for_abandoned_sends())
    await asyncio.sleep(0)
    assert probe.started == 1
    assert not restart_wait.done()

    # And once the abandoned thread returns, the wait ends and the queued send runs
    probe.gate.set()
    await asyncio.wait_for(restart_wait, 5)
    await asyncio.wait_for(follower, 5)
    assert (probe.started, probe.peak) == (2, 1)


async def test_lane_close_does_not_forget_an_abandoned_send(monkeypatch: pytest.MonkeyPatch, configured) -> None:
    lane, probe = ThreadLane(1, name=LANE), Probe()
    monkeypatch.setattr(email, "SYSTEM_EMAIL_LANE", lane)
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: probe.work())
    sending = asyncio.create_task(attempt(configured))
    try:
        await probe.wait_entered(1)
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
        lane.close()
        with pytest.raises(SlotsClosedError, match="system-email-lane is closed"):
            await email.send_with_config(configured, "to@example.com", "subject", "body")
        entered = asyncio.Event()

        async def before_restart() -> None:
            entered.set()
            await email.wait_for_abandoned_sends()

        restart = asyncio.create_task(before_restart())
        await entered.wait()
        assert not restart.done()
    finally:
        probe.gate.set()
        await email.wait_for_abandoned_sends()
    await restart
    assert probe.started == 1


async def send_test(config: email.SystemEmailConfig) -> None:
    await email.send_smtp_test(config, "admin@example.com", "subject", "body")


class Relay:
    """Stands in for `send_smtp_email`: counts each attempt and stops it where the test says."""

    def __init__(
        self, *, payload_started: bool = False, accepted: bool = False, error: Exception | None = None
    ) -> None:
        self.attempts: int = 0
        self._payload_started, self._accepted, self._error = payload_started, accepted, error

    def __call__(self, **kwargs: object) -> None:
        handoff = kwargs["handoff"]
        assert isinstance(handoff, SMTPHandoff)
        self.attempts += 1
        handoff.payload_started, handoff.accepted = self._payload_started, self._accepted
        if self._error is not None:
            raise self._error


async def test_an_smtp_test_runs_on_the_test_lane_and_no_shared_pool(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given an SMTP send that records its thread
    names: list[str] = []
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: names.append(threading.current_thread().name))

    # When the test is sent where neither anyio's worker threads nor the default executor may be used
    with forbid_shared_threads(monkeypatch):
        await send_test(configured)

    # Then it was sent once, on a test lane thread
    assert [name.startswith(TEST_LANE) for name in names] == [True]


async def test_saturated_smtp_tests_do_not_hold_up_a_password_reset_nor_the_reverse(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given each lane reduced to one thread, and the test lane's thread and only waiting place both taken
    test_lane, system_lane = ThreadLane(1, name=TEST_LANE, max_waiters=1), ThreadLane(1, name=LANE)
    monkeypatch.setattr(email, "SMTP_TEST_LANE", test_lane)
    monkeypatch.setattr(email, "SYSTEM_EMAIL_LANE", system_lane)
    tests, mails = Probe(), []

    def smtp(**kwargs: object) -> None:
        if kwargs["to_addrs"] == ["admin@example.com"]:
            _ = tests.work()
        else:
            mails.append(kwargs["to_addrs"])

    async def render(_scenario: str, _variables: dict[str, str]) -> tuple[str, str]:
        return "Reset your password", "Reset link"

    monkeypatch.setattr(email, "send_smtp_email", smtp)
    monkeypatch.setattr(email, "render_email_template", render)
    running, waiting = asyncio.create_task(send_test(configured)), asyncio.create_task(send_test(configured))
    try:
        await tests.wait_entered(1)
        await turns()

        # When a password reset is sent, then it completes while the tests hold every place of their lane
        reset = email.send_password_reset_email("member@example.com", "Member", "https://example.com/reset", 30)
        await asyncio.wait_for(reset, 5)
        assert mails == [["member@example.com"]]

        # And one more test is refused at once
        with pytest.raises(SlotsBusyError):
            await send_test(configured)
    finally:
        tests.gate.set()
        await asyncio.wait_for(asyncio.gather(running, waiting), 5)
    assert tests.started == 2

    # And the other way round: a test completes while the system lane's thread is occupied
    system_busy = Probe()
    held = asyncio.create_task(system_lane.run(system_busy.work))
    try:
        await system_busy.wait_entered(1)
        await asyncio.wait_for(send_test(configured), 5)
    finally:
        system_busy.gate.set()
        await asyncio.wait_for(held, 5)
    assert tests.started == 3


async def test_smtp_tests_are_bounded_in_threads_and_waiting_places_and_a_refusal_is_metered(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given every thread and waiting place of the test lane taken by tests held inside SMTP
    threads, places = email.SMTP_TEST_THREADS, email.SMTP_TEST_THREADS + email.SMTP_TEST_WAITERS
    probe = Probe()
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: probe.work())
    refused_before = lane_gauge(TEST_LANE, "refused_total")
    held = [asyncio.create_task(send_test(configured)) for _ in range(places)]
    try:
        await probe.wait_entered(threads)
        await turns()
        assert (lane_gauge(TEST_LANE, "running"), lane_gauge(TEST_LANE, "waiting")) == (threads, places - threads)

        # When one more test arrives, then it is refused at once, counted, and never starts
        with pytest.raises(SlotsBusyError):
            await send_test(configured)
        assert (probe.started, lane_gauge(TEST_LANE, "refused_total")) == (threads, refused_before + 1)
    finally:
        probe.gate.set()
        await asyncio.wait_for(asyncio.gather(*held), 5)

    # Then the held tests all ran, never more than the lane's threads at once
    assert (probe.started, probe.peak) == (places, threads)


async def test_a_cancelled_smtp_test_leaves_at_once_but_its_thread_keeps_the_slot(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given a one-thread test lane with one waiting place, whose only send is held inside SMTP
    monkeypatch.setattr(email, "SMTP_TEST_LANE", ThreadLane(1, name=TEST_LANE, max_waiters=1))
    probe = Probe()
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: probe.work())
    first = asyncio.create_task(send_test(configured))
    await probe.wait_entered(1)

    # When the test is cancelled
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 5)

    # Then the abandoned thread still holds the slot: the next test waits behind it and a third is refused
    follower = asyncio.create_task(send_test(configured))
    await turns()
    assert probe.started == 1
    with pytest.raises(SlotsBusyError):
        await send_test(configured)

    # And once the abandoned thread returns, the waiting test runs
    probe.gate.set()
    await asyncio.wait_for(follower, 5)
    assert (probe.started, probe.peak) == (2, 1)


@pytest.mark.parametrize(
    "relay",
    [Relay(), Relay(payload_started=True, accepted=True, error=smtplib.SMTPServerDisconnected("QUIT"))],
    ids=["delivered", "accepted_then_quit_failed"],
)
async def test_a_message_the_relay_accepted_is_sent_once(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig, relay: Relay
) -> None:
    # Given a relay that accepts the message, whatever happens to the session afterwards
    monkeypatch.setattr(email, "send_smtp_email", relay)

    # When the test is sent, then it counts as sent
    await send_test(configured)
    assert relay.attempts == 1


@pytest.mark.parametrize(
    "relay",
    [
        Relay(payload_started=True, error=TimeoutError("no verdict")),
        Relay(payload_started=True, error=ConnectionResetError()),
        Relay(payload_started=True, error=smtplib.SMTPServerDisconnected("connection closed")),
    ],
    ids=["timeout", "reset", "disconnected"],
)
async def test_a_message_that_left_without_a_verdict_is_unknown_and_handed_over_once(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig, relay: Relay
) -> None:
    # Given a relay that went silent after the message began to leave
    monkeypatch.setattr(email, "send_smtp_email", relay)

    # When the test is sent, then the outcome is unknown, distinct from busy, and nothing is handed over again
    with pytest.raises(email.SMTPHandoffUnknownError):
        await send_test(configured)
    assert relay.attempts == 1


@pytest.mark.parametrize(
    ("relay", "error"),
    [
        (Relay(payload_started=True, error=smtplib.SMTPDataError(554, b"refused")), smtplib.SMTPDataError),
        (Relay(error=smtplib.SMTPAuthenticationError(535, b"bad credentials")), smtplib.SMTPAuthenticationError),
        (Relay(error=ConnectionRefusedError("refused")), ConnectionRefusedError),
    ],
    ids=["data_refused", "credentials_refused", "relay_unreachable"],
)
async def test_a_refused_or_failed_smtp_test_raises_its_own_error_once(
    monkeypatch: pytest.MonkeyPatch,
    configured: email.SystemEmailConfig,
    relay: Relay,
    error: type[Exception],
) -> None:
    # Given a relay that refuses the message or fails before it has it
    monkeypatch.setattr(email, "send_smtp_email", relay)

    # When the test is sent, then the relay's own error surfaces, and nothing is handed over again
    with pytest.raises(error):
        await send_test(configured)
    assert relay.attempts == 1


async def test_the_smtp_test_lane_closes_and_reopens_with_the_thread_workers(
    monkeypatch: pytest.MonkeyPatch, configured: email.SystemEmailConfig
) -> None:
    # Given a runtime shutdown that closed the thread lanes
    monkeypatch.setattr(email, "send_smtp_email", lambda **_kwargs: None)
    await thread_workers.close_thread_lanes()
    try:
        # When a test arrives, then it is refused before anything starts
        with pytest.raises(SlotsClosedError, match="smtp-test-lane is closed"):
            await send_test(configured)
    finally:
        thread_workers.reopen_thread_workers()

    # And the next lifespan reopens the lane
    await send_test(configured)
