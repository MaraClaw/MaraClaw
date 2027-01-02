"""System email delivery; identity mail is platform-only, organization mail is scoped."""

from __future__ import annotations

import asyncio
import smtplib
import threading
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
from functools import partial
from typing import Final, Literal, TypedDict
from uuid import UUID

from app.config import get_settings
from app.core.email import SMTPHandoff, send_smtp_email
from app.core.json_types import json_as_str, json_object_from
from app.core.logging import get_logger
from app.core.outbound_policy import OutboundPolicyError
from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError
from app.services.email_config import (
    SystemEmailConfig,
    resolve_email_config_async,
)

__all__ = [
    "DEFAULT_EMAIL_TEMPLATES",
    "EMAIL_TEMPLATE_VARIABLES",
    "SMTP_TEST_LANE",
    "SMTP_TEST_THREADS",
    "SMTP_TEST_WAITERS",
    "EmailAttemptOutcome",
    "EmailHandoffOutcome",
    "EmailTemplate",
    "EmailTemplates",
    "OutgoingEmail",
    "SMTPHandoffUnknownError",
    "SendThreads",
    "SystemEmailConfig",
    "attempt_config",
    "attempt_email",
    "attempt_handoff",
    "get_email_templates",
    "render_email_template",
    "resolve_email_config_async",
    "send_password_reset_email",
    "send_smtp_test",
    "send_system_email",
    "send_with_config",
    "wait_for_abandoned_sends",
]

logger = get_logger(__name__)

SYSTEM_EMAIL_LANE = ThreadLane(get_settings().SYSTEM_EMAIL_LANE_THREADS, name="system-email-lane")

# The organization SMTP test has a small lane of its own: a slow relay can fill these threads and waiting places,
# never the system lane that carries password reset and verification mail.
SMTP_TEST_THREADS: Final = 4
SMTP_TEST_WAITERS: Final = 4
SMTP_TEST_LANE = ThreadLane(SMTP_TEST_THREADS, name="smtp-test-lane", max_waiters=SMTP_TEST_WAITERS)


class EmailTemplate(TypedDict):
    subject: str
    body: str


type EmailTemplates = dict[str, EmailTemplate]


type SMTPRefusal = Literal["permanent", "transient"]


@dataclass(frozen=True, slots=True)
class EmailAttemptOutcome:
    """Broadcast SMTP result; error codes never include message content or credentials."""

    kind: Literal["sent", "not_configured"] | SMTPRefusal
    error: str | None = None


@dataclass(frozen=True, slots=True)
class EmailHandoffOutcome:
    """One handoff: ``transient`` left the relay without the message (safe to retry), ``permanent`` is final, and
    ``uncertain`` means the payload left and no verdict came back, so the message must never be sent again.
    """

    kind: Literal["sent", "uncertain"] | SMTPRefusal
    error: str | None = None


class SMTPHandoffUnknownError(Exception):
    """The test message began to leave and the relay gave no verdict, so it may have been delivered: never send it again."""


@dataclass(frozen=True, slots=True)
class OutgoingEmail:
    """One plain-text message and the stable Message-ID every attempt of it carries."""

    to: str
    subject: str
    body: str
    message_id: str


class SendThreads:
    """SMTP sends running on threads, including ones whose cancelled caller abandoned them."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._running: int = 0
        self._idle: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    @property
    def running(self) -> int:
        """Sends whose thread has not returned yet, whether or not anyone still awaits them."""
        with self._lock:
            return self._running

    def run(self, send: Callable[[], None]) -> None:
        """Run ``send`` on the current worker thread, counted until it returns."""
        with self._lock:
            self._running += 1
        try:
            send()
        finally:
            with self._lock:
                self._running -= 1
                waiters = [] if self._running else self._idle
                self._idle = [] if waiters else self._idle
            for loop, idle in waiters:
                _ = loop.call_soon_threadsafe(_resolve, idle)

    async def wait_idle(self) -> None:
        loop = asyncio.get_running_loop()
        idle = loop.create_future()
        entry = (loop, idle)
        with self._lock:
            if not self._running:
                return
            self._idle.append(entry)
        try:
            await idle
        finally:
            with self._lock:
                if entry in self._idle:
                    self._idle.remove(entry)


def _resolve(idle: asyncio.Future[None]) -> None:
    if not idle.done():
        idle.set_result(None)


_SENDS = SendThreads()


_SEND_FAILURES = (smtplib.SMTPException, OSError, ValueError, OutboundPolicyError)


async def wait_for_abandoned_sends() -> None:
    """Return once no ``attempt_email`` or ``attempt_handoff`` SMTP thread is running; each ends within its timeout."""
    await _SENDS.wait_idle()


async def attempt_config(tenant_id: UUID | None) -> SystemEmailConfig | None:
    """The transport for one attempt, read outside any caller transaction, with every SMTP wait capped at 15 seconds.

    ``None`` means no enabled SMTP; a database error propagates.
    """
    resolution = resolve_email_config_async() if tenant_id is None else resolve_email_config_async(tenant_id)
    config = await asyncio.create_task(resolution, context=Context())
    return None if config is None else replace(config, smtp_timeout_seconds=min(config.smtp_timeout_seconds, 15))


def _refusal(exc: smtplib.SMTPException | OSError | ValueError | OutboundPolicyError) -> tuple[SMTPRefusal, str]:
    match exc:
        case smtplib.SMTPRecipientsRefused():
            codes = [code for code, _message in exc.recipients.values()]
            permanent = bool(codes) and all(500 <= code < 600 for code in codes)
            return ("permanent" if permanent else "transient"), "recipient_refused"
        case smtplib.SMTPResponseException():
            return ("permanent" if 500 <= exc.smtp_code < 600 else "transient"), f"smtp_{exc.smtp_code}"
        case smtplib.SMTPNotSupportedError() | ValueError() | OutboundPolicyError():
            return "permanent", type(exc).__name__
        case _:
            return "transient", type(exc).__name__


async def attempt_email(
    to: str, subject: str, body: str, *, message_id: str, tenant_id: UUID | None = None
) -> EmailAttemptOutcome:
    """Attempt one broadcast message without inheriting a caller's DB transaction.

    Cancellation propagates, even while the native SMTP thread is still running.
    The worker must then exit without settling or starting another batch.
    """
    config = await attempt_config(tenant_id)
    if config is None:
        return EmailAttemptOutcome("not_configured", "not_configured")
    send = partial(_send_email_with_config_sync, config, to, subject, body, message_id=message_id)
    try:
        await SYSTEM_EMAIL_LANE.run(partial(Context().run, partial(_SENDS.run, send)), abandon_on_cancel=True)
    except _SEND_FAILURES as exc:
        return EmailAttemptOutcome(*_refusal(exc))
    return EmailAttemptOutcome("sent")


async def attempt_handoff(config: SystemEmailConfig, email: OutgoingEmail, threads: SendThreads) -> EmailHandoffOutcome:
    """Hand one message to the relay of ``config`` (from ``attempt_config``) and report how far it got; no DB I/O.

    A failure once the payload began to leave is ``uncertain`` unless the relay answered it (a 4xx or 5xx DATA reply
    is a refusal), and a failure after the relay accepted the message (a refused QUIT) is ``sent``. Cancellation
    propagates at once; the thread goes on and counts in ``threads`` and ``wait_for_abandoned_sends`` until it returns.
    """
    handoff = SMTPHandoff()
    send = partial(
        _send_email_with_config_sync,
        config,
        email.to,
        email.subject,
        email.body,
        message_id=email.message_id,
        handoff=handoff,
    )
    counted = partial(Context().run, partial(_SENDS.run, partial(threads.run, send)))
    try:
        await SYSTEM_EMAIL_LANE.run(counted, abandon_on_cancel=True)
    except _SEND_FAILURES as exc:
        return _handoff_failure(handoff, exc)
    return EmailHandoffOutcome("sent")


def _handoff_failure(
    handoff: SMTPHandoff, exc: smtplib.SMTPException | OSError | ValueError | OutboundPolicyError
) -> EmailHandoffOutcome:
    """How far a failed send got: ``sent`` once the relay accepted the message, ``uncertain`` once the payload began to
    leave without a DATA reply, else the relay's own refusal.
    """
    if handoff.accepted:
        return EmailHandoffOutcome("sent")
    if handoff.payload_started and not isinstance(exc, smtplib.SMTPDataError):
        return EmailHandoffOutcome("uncertain", type(exc).__name__)
    return EmailHandoffOutcome(*_refusal(exc))


async def send_smtp_test(config: SystemEmailConfig, to: str, subject: str, body: str) -> None:
    """Send one organization SMTP test on ``SMTP_TEST_LANE``, bounded in running tests and in waiting ones.

    ``SlotsBusyError`` means every thread and waiting place is taken (or the lane is closed) and nothing started.
    ``SMTPHandoffUnknownError`` means the message began to leave without a verdict; a relay that accepted it counts as
    sent whatever happens to the session after. Any other failure is the relay's own ``smtplib`` or ``OSError``.
    Nothing is ever retried. A cancelled caller leaves at once and the send finishes on its thread, which keeps its
    lane slot until it returns.
    """
    handoff = SMTPHandoff()
    send = partial(_send_email_with_config_sync, config, to, subject, body, handoff=handoff)
    try:
        await SMTP_TEST_LANE.run(send, abandon_on_cancel=True)
    except SlotsBusyError:
        raise
    except _SEND_FAILURES as exc:
        outcome = _handoff_failure(handoff, exc)
        if outcome.kind == "uncertain":
            raise SMTPHandoffUnknownError from exc
        if outcome.kind != "sent":
            raise


async def send_system_email(to: str, subject: str, body: str, *, tenant_id: UUID | None = None) -> None:
    """Send a plain-text system email without blocking the event loop.

    Args:
        to: Recipient email address
        subject: Email subject
        body: Email body text
    """
    config = await resolve_email_config_async() if tenant_id is None else await resolve_email_config_async(tenant_id)

    if not config:
        logger.warning("System email not configured, skipped sending one, tenant_id={tenant_id}", tenant_id=tenant_id)
        return

    await send_with_config(config, to, subject, body)


async def send_with_config(config: SystemEmailConfig, to: str, subject: str, body: str) -> None:
    """Send one plain-text message with `config` on the system email lane, never on a shared thread pool.

    A cancelled caller leaves at once and the send finishes on its thread, which keeps its lane slot until it ends.
    """
    await SYSTEM_EMAIL_LANE.run(
        partial(_send_email_with_config_sync, config, to, subject, body), abandon_on_cancel=True
    )


def _send_email_with_config_sync(
    config: SystemEmailConfig,
    to: str,
    subject: str,
    body: str,
    *,
    message_id: str | None = None,
    handoff: SMTPHandoff | None = None,
) -> None:
    """Send email with provided config; `handoff` records how far the send got."""
    msg = MIMEMultipart()
    msg["From"] = formataddr((config.from_name, config.from_address))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid() if message_id is None else message_id
    msg["Date"] = datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S %z")
    msg.attach(MIMEText(body, "plain", "utf-8"))

    send_smtp_email(
        host=config.smtp_host,
        port=config.smtp_port,
        user=config.smtp_username,
        password=config.smtp_password,
        from_addr=config.from_address,
        to_addrs=[to],
        msg_string=msg.as_string(),
        use_ssl=config.smtp_ssl,
        timeout=config.smtp_timeout_seconds,
        public_only=config.public_only,
        handoff=handoff,
    )


async def send_password_reset_email(
    to: str,
    display_name: str,
    reset_url: str,
    expiry_minutes: int,
) -> None:
    """Send a password reset email using the configured template.

    Args:
        to: Recipient email
        display_name: User display name
        reset_url: Password reset URL
        expiry_minutes: Token expiry time in minutes
    """
    variables = {
        "display_name": display_name,
        "reset_url": reset_url,
        "expiry_minutes": str(expiry_minutes),
    }
    subject, body = await render_email_template("password_reset", variables)
    await send_system_email(to, subject, body)


# ── Email Templates ──────────────────────────────────────────────────────────

# Default templates for each email scenario.
# Each scenario has a fixed set of available variables (using {{variable}} syntax).
DEFAULT_EMAIL_TEMPLATES: EmailTemplates = {
    "email_verification": {
        "subject": "Verify your MaraClaw email address",
        "body": (
            "Hello {{display_name}},\n\n"
            "Welcome to MaraClaw! Please use the following 6-digit code to verify your email address:\n\n"
            "Verification code: {{verification_code}}\n\n"
            "Or open this link: {{verification_url}}\n\n"
            "This code expires in {{expiry_minutes}} minutes. "
            "If you did not create an account, you can ignore this email."
        ),
    },
    "password_reset": {
        "subject": "Reset your MaraClaw password",
        "body": (
            "Hello {{display_name}},\n\n"
            "We received a request to reset your MaraClaw password.\n\n"
            "Reset link: {{reset_url}}\n\n"
            "This link expires in {{expiry_minutes}} minutes. "
            "If you did not request this, you can ignore this email."
        ),
    },
    "company_invitation": {
        "subject": "{{inviter_name}} invited you to join {{company_name}} on MaraClaw",
        "body": (
            "Hello,\n\n"
            "{{inviter_name}} has invited you to join their team '{{company_name}}' on MaraClaw.\n\n"
            "To accept the invitation and create your account, please click the link below:\n\n"
            "{{invite_url}}\n\n"
            "Invitation code: {{invite_code}}\n"
            "It can only be used by this email address and expires on {{expires_at}}.\n\n"
            "If you don't want to join this team or didn't expect this invitation, you can ignore this email."
        ),
    },
}

# Fixed available variables per scenario (for frontend display)
EMAIL_TEMPLATE_VARIABLES: dict[str, list[str]] = {
    "email_verification": ["display_name", "verification_code", "verification_url", "expiry_minutes"],
    "password_reset": ["display_name", "reset_url", "expiry_minutes"],
    "company_invitation": ["inviter_name", "company_name", "invite_url", "invite_code", "expires_at"],
}


async def get_email_templates() -> EmailTemplates:
    """Load email templates from DB, falling back to defaults.

    Returns:
        A dict mapping scenario_key -> {"subject": str, "body": str}
    """
    templates = dict(DEFAULT_EMAIL_TEMPLATES)  # start with defaults
    return await _load_templates_from_db(templates)


async def _load_templates_from_db(templates: EmailTemplates) -> EmailTemplates:
    """Internal helper: overlay DB-saved templates on top of defaults."""
    from app.dao import system_setting_dao

    try:
        saved_raw: object = await system_setting_dao.get_value("email_templates", {})
        saved = json_object_from(saved_raw)
        if saved:
            for key in templates:
                entry = json_object_from(saved.get(key))
                if not entry:
                    continue
                subject = json_as_str(entry.get("subject"))
                if subject not in (None, ""):
                    templates[key]["subject"] = subject
                body = json_as_str(entry.get("body"))
                if body not in (None, ""):
                    templates[key]["body"] = body
    except Exception as e:
        logger.warning("Error loading email templates from DB: {error}", error=e)

    return templates


def _render_template(template_str: str, variables: dict[str, str]) -> str:
    """Replace {{variable_name}} placeholders with actual values."""
    result = template_str
    for key, value in variables.items():
        result = result.replace(f"{{{{{key}}}}}", str(value))
    return result


async def render_email_template(
    scenario_key: str,
    variables: dict[str, str],
) -> tuple[str, str]:
    """Render an email template for a given scenario.

    Args:
        scenario_key: One of the known scenario keys (e.g. 'email_verification')
        variables: Dict of variable_name -> value to substitute

    Returns:
        (subject, body) tuple with variables substituted
    """
    templates = await get_email_templates()
    empty: EmailTemplate = {"subject": "", "body": ""}
    template: EmailTemplate = templates.get(scenario_key) or DEFAULT_EMAIL_TEMPLATES.get(scenario_key) or empty

    subject = _render_template(template.get("subject", ""), variables)
    body = _render_template(template.get("body", ""), variables)
    return subject, body
