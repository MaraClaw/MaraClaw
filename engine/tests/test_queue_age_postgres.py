"""Queue ages on real PostgreSQL: each ``oldest_due`` reads its claim's own due rows, and each worker publishes them.

Rows are inserted without their parents: ``session_replication_role = replica`` switches foreign keys off for the
fixture's own connection. Ages below are in minutes relative to the test's ``now``.
"""

from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import anyio
import pytest

from app.config import get_settings
from app.core.work_metrics import QueueName
from app.dao.auth_email_dao import auth_email_dao
from app.dao.board_dispatch_dao import board_dispatch_dao
from app.dao.broadcast_email_dao import broadcast_email_dao
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.dao.invitation_delivery_dao import invitation_delivery_dao
from app.dao.organization_admission_email_dao import organization_admission_email_dao
from app.records.invitation_delivery import InvitationDeliveryAttempt
from app.services import (
    auth_email_worker,
    board_dispatch_worker,
    broadcast_email_worker,
    document_ocr_worker,
    gateway_report_relay,
    invitation_email_worker,
    organization_admission_email_worker,
    queue_age,
)
from app.services.board_dispatch import POLICY
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from work_metrics_fixtures import SignalingDue, fresh_work_metrics, labels, samples

__all__ = ["broadcast_db"]

AGE = "maraclaw_queue_oldest_due_age_seconds"
OCR_MAX_ATTEMPTS = 2


@pytest.fixture(autouse=True)
def due(monkeypatch: pytest.MonkeyPatch) -> SignalingDue:
    return fresh_work_metrics(monkeypatch)


@pytest.fixture
async def queue_db(broadcast_db: PersistenceDB) -> PersistenceDB:
    await broadcast_db.admin.execute("SET session_replication_role = replica")
    return broadcast_db


def _at(now: datetime, minutes: float | None) -> datetime | None:
    return None if minutes is None else now + timedelta(minutes=minutes)


def _lease(now: datetime, minutes: float | None) -> dict[str, object]:
    return {"claim": None if minutes is None else uuid4(), "lease": _at(now, minutes)}


async def _auth_email_rows(db: PersistenceDB, now: datetime) -> None:
    # due, under a live lease, not yet due, out of attempts, expired
    for available, lease, attempts, expires in (
        (-10, None, 0, 60),
        (-20, 5, 1, 60),
        (10, None, 0, 60),
        (-30, None, 5, 60),
        (-40, None, 0, -1),
    ):
        await db.admin.execute(
            """INSERT INTO auth_email_jobs
               (id, identity_id, kind, expires_at, payload, attempts, available_at, claim_token, lease_expires_at)
               VALUES (%(id)s, %(identity)s, 'verification', %(expires)s, %(payload)s, %(attempts)s, %(available)s,
                       %(claim)s, %(lease)s)""",
            {
                "id": uuid4(),
                "identity": uuid4(),
                "expires": _at(now, expires),
                "payload": b"sealed",
                "attempts": attempts,
                "available": _at(now, available),
                **_lease(now, lease),
            },
        )


async def _broadcast_email_rows(db: PersistenceDB, now: datetime) -> None:
    # due, under a live lease, not yet due, out of attempts, past its delivery deadline
    for available, lease, attempts, deliver_by in (
        (-10, None, 0, 60),
        (-20, 5, 1, 60),
        (10, None, 0, 60),
        (-30, None, 5, 60),
        (-40, None, 0, -1),
    ):
        row_id = uuid4()
        await db.admin.execute(
            """INSERT INTO broadcast_emails
               (id, tenant_id, broadcast_id, user_id, to_email, subject, body, message_id, attempts, available_at,
                deliver_by, claim_token, lease_expires_at)
               VALUES (%(id)s, %(tenant)s, %(broadcast)s, %(user)s, 'a@example.test', 's', 'b', %(message)s,
                       %(attempts)s, %(available)s, %(deliver_by)s, %(claim)s, %(lease)s)""",
            {
                "id": row_id,
                "tenant": uuid4(),
                "broadcast": uuid4(),
                "user": uuid4(),
                "message": row_id.hex,
                "attempts": attempts,
                "available": _at(now, available),
                "deliver_by": _at(now, deliver_by),
                **_lease(now, lease),
            },
        )


async def _invitation_email_rows(db: PersistenceDB, now: datetime) -> None:
    # due, under a live lease, not yet due, already sent
    for available, lease, status, settled in (
        (-10, None, "pending", None),
        (-20, 5, "pending", None),
        (10, None, "pending", None),
        (-30, None, "sent", -1),
    ):
        await db.admin.execute(
            """INSERT INTO invitation_email_deliveries
               (invitation_id, public_base_url, status, available_at, claim_token, lease_expires_at, settled_at)
               VALUES (%(id)s, 'https://example.test', %(status)s, %(available)s, %(claim)s, %(lease)s, %(settled)s)""",
            {
                "id": uuid4(),
                "status": status,
                "available": _at(now, available),
                "settled": _at(now, settled),
                **_lease(now, lease),
            },
        )


async def _admission_email_rows(db: PersistenceDB, now: datetime) -> None:
    # due, under a live lease, not yet due, out of attempts, past its delivery deadline
    for available, lease, attempts, deliver_by in (
        (-10, None, 0, 60),
        (-20, 5, 1, 60),
        (10, None, 0, 60),
        (-30, None, 5, 60),
        (-40, None, 0, -1),
    ):
        request_id = uuid4()
        await db.admin.execute(
            """INSERT INTO organization_admission_credential_emails
               (request_id, identity_id, to_email, credential_fingerprint, payload, message_id, attempts,
                available_at, deliver_by, claim_token, lease_expires_at)
               VALUES (%(id)s, %(identity)s, 'a@example.test', %(fingerprint)s, %(payload)s, %(message)s,
                       %(attempts)s, %(available)s, %(deliver_by)s, %(claim)s, %(lease)s)""",
            {
                "id": request_id,
                "identity": uuid4(),
                "fingerprint": "a" * 64,
                "payload": b"sealed",
                "message": request_id.hex,
                "attempts": attempts,
                "available": _at(now, available),
                "deliver_by": _at(now, deliver_by),
                **_lease(now, lease),
            },
        )


async def _ocr_row(
    db: PersistenceDB, now: datetime, *, available: float, lease: float | None = None, attempts: int = 0
) -> None:
    job_id = uuid4()
    await db.admin.execute(
        """INSERT INTO document_ocr_jobs
           (id, scope, agent_id, storage_key, sidecar_keys, filename, content_sha256, size_bytes, state, attempts,
            available_at, claim_token, lease_expires_at)
           VALUES (%(id)s, 'agent', %(agent)s, %(key)s, %(sidecars)s, 'scan.pdf', %(sha)s, 1, %(state)s,
                   %(attempts)s, %(available)s, %(claim)s, %(lease)s)""",
        {
            "id": job_id,
            "agent": uuid4(),
            "key": f"{job_id}/scan.pdf",
            "sidecars": [f"{job_id}/scan.md"],
            "sha": "b" * 64,
            "state": "pending" if lease is None else "running",
            "attempts": attempts,
            "available": _at(now, available),
            **_lease(now, lease),
        },
    )


async def _document_ocr_rows(db: PersistenceDB, now: datetime) -> None:
    await _ocr_row(db, now, available=-10)
    await _ocr_row(db, now, available=-20, lease=5, attempts=1)
    await _ocr_row(db, now, available=10)
    await _ocr_row(db, now, available=-30, attempts=OCR_MAX_ATTEMPTS)
    await _ocr_row(db, now, available=-40, lease=-35, attempts=OCR_MAX_ATTEMPTS)


async def _dispatch_row(
    db: PersistenceDB,
    now: datetime,
    *,
    available: float,
    lease: float | None = None,
    attempts: int = 0,
    state: str | None = None,
) -> None:
    state = state or ("pending" if lease is None else "running")
    await db.admin.execute(
        """INSERT INTO board_agent_dispatches
           (id, tenant_id, board_id, ticket_id, source_id, agent_id, state, attempts, available_at, claim_token,
            lease_expires_at, finished_at)
           VALUES (%(id)s, %(tenant)s, %(board)s, %(ticket)s, %(source)s, %(agent)s, %(state)s, %(attempts)s,
                   %(available)s, %(claim)s, %(lease)s, %(finished)s)""",
        {
            "id": uuid4(),
            "tenant": uuid4(),
            "board": uuid4(),
            "ticket": uuid4(),
            "source": uuid4(),
            "agent": uuid4(),
            "state": state,
            "attempts": attempts,
            "available": _at(now, available),
            "finished": now if state == "done" else None,
            **_lease(now, lease),
        },
    )


async def _board_dispatch_rows(db: PersistenceDB, now: datetime) -> None:
    await _dispatch_row(db, now, available=-10)
    await _dispatch_row(db, now, available=-20, lease=5, attempts=1)
    await _dispatch_row(db, now, available=10)
    await _dispatch_row(db, now, available=-30, attempts=POLICY.max_attempts)
    await _dispatch_row(db, now, available=-40, state="done")


async def _gateway_report_rows(db: PersistenceDB, now: datetime) -> None:
    # due, under a live lease, not yet due, source not completed, delivered, terminal
    for available, lease, source, delivered, terminal in (
        (-10, None, "completed", None, None),
        (-20, 5, "completed", None, None),
        (10, None, "completed", None, None),
        (-30, None, "pending", None, None),
        (-40, None, "completed", -1, None),
        (-50, None, "completed", None, -1),
    ):
        message_id = uuid4()
        await db.admin.execute(
            "INSERT INTO gateway_messages (id, agent_id, content, status) VALUES (%(id)s, %(agent)s, 'c', %(status)s)",
            {"id": message_id, "agent": uuid4(), "status": source},
        )
        await db.admin.execute(
            """INSERT INTO gateway_report_deliveries
               (id, message_id, destination_kind, destination_id, available_at, claim_token, lease_expires_at,
                delivered_at, terminal_reason, terminal_at)
               VALUES (%(id)s, %(message)s, 'agent', %(destination)s, %(available)s, %(claim)s, %(lease)s,
                       %(delivered)s, %(reason)s, %(terminal)s)""",
            {
                "id": uuid4(),
                "message": message_id,
                "destination": uuid4(),
                "available": _at(now, available),
                "delivered": _at(now, delivered),
                "reason": None if terminal is None else "attempts_exhausted",
                "terminal": _at(now, terminal),
                **_lease(now, lease),
            },
        )


type Insert = Callable[[PersistenceDB, datetime], Awaitable[None]]
type Read = Callable[[datetime], Awaitable[datetime | None]]
type Run = Callable[[], Coroutine[object, object, None]]

QUEUES = [
    pytest.param(_auth_email_rows, lambda now: auth_email_dao.oldest_due(now=now), id="auth_email"),
    pytest.param(_broadcast_email_rows, lambda now: broadcast_email_dao.oldest_due(now=now), id="broadcast_email"),
    pytest.param(_invitation_email_rows, lambda now: invitation_delivery_dao.oldest_due(now=now), id="invitation"),
    pytest.param(
        _admission_email_rows,
        lambda now: organization_admission_email_dao.oldest_due(max_attempts=5, now=now),
        id="organization_admission",
    ),
    pytest.param(
        _document_ocr_rows,
        lambda now: document_ocr_job_dao.oldest_due(max_attempts=OCR_MAX_ATTEMPTS, now=now),
        id="document_ocr",
    ),
    pytest.param(_board_dispatch_rows, lambda now: board_dispatch_dao.oldest_due(POLICY, now=now), id="board_dispatch"),
    pytest.param(
        _gateway_report_rows, lambda now: gateway_report_delivery_dao.oldest_due(now=now), id="gateway_report"
    ),
]


@pytest.mark.parametrize(("insert", "read"), QUEUES)
async def test_oldest_due_is_the_oldest_row_the_claim_would_take(
    queue_db: PersistenceDB, insert: Insert, read: Read
) -> None:
    now = datetime.now(UTC)
    assert await read(now) is None

    await insert(queue_db, now)

    assert await read(now) == _at(now, -10)


async def test_a_lapsed_ocr_lease_is_due_from_the_time_it_lapsed(queue_db: PersistenceDB) -> None:
    now = datetime.now(UTC)
    await _ocr_row(queue_db, now, available=-10)
    await _ocr_row(queue_db, now, available=-50, lease=-15, attempts=1)

    assert await document_ocr_job_dao.oldest_due(max_attempts=OCR_MAX_ATTEMPTS, now=now) == _at(now, -15)


async def test_a_lapsed_board_lease_is_due_from_the_time_it_lapsed(queue_db: PersistenceDB) -> None:
    now = datetime.now(UTC)
    await _dispatch_row(queue_db, now, available=-10)
    await _dispatch_row(queue_db, now, available=-50, lease=-15, attempts=1)

    assert await board_dispatch_dao.oldest_due(POLICY, now=now) == _at(now, -15)


def _with_token(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"METRICS_TOKEN": "scrape-token"})
    monkeypatch.setattr(queue_age, "get_settings", lambda: settings)


async def _until(run: Run, published: anyio.Event) -> None:
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(run)
        with anyio.fail_after(10):
            await published.wait()
        tasks.cancel_scope.cancel()


@pytest.mark.parametrize(
    ("queue", "run"),
    [
        ("auth_email", auth_email_worker.start_auth_email_worker),
        ("broadcast_email", broadcast_email_worker.start_broadcast_email_worker),
        ("invitation_email", invitation_email_worker.run_pass),
        ("organization_admission_email", organization_admission_email_worker.start_organization_admission_email_worker),
        ("document_ocr", document_ocr_worker.start_document_ocr_worker),
        ("board_dispatch", board_dispatch_worker.run_pass),
        ("gateway_report", gateway_report_relay.start_gateway_report_relay),
    ],
)
async def test_each_worker_reports_zero_for_its_empty_queue(
    queue_db: PersistenceDB,
    monkeypatch: pytest.MonkeyPatch,
    due: SignalingDue,
    queue: QueueName,
    run: Run,
) -> None:
    async def no_subscriber() -> None:
        _ = await anyio.Event().wait()

    monkeypatch.setattr(gateway_report_relay, "subscribe_wakes", no_subscriber)
    _with_token(monkeypatch)

    await _until(run, due.recorded(queue))

    assert samples(AGE) == {labels(queue=queue): 0.0}


async def test_the_invitation_worker_reports_a_backlog_its_claim_left_out(
    queue_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _invitation_email_rows(queue_db, datetime.now(UTC))

    async def settled_only(**_kwargs: object) -> list[InvitationDeliveryAttempt]:
        return []

    monkeypatch.setattr(invitation_delivery_dao, "claim_due", settled_only)
    _with_token(monkeypatch)

    await invitation_email_worker.run_pass()

    assert samples(AGE)[labels(queue="invitation_email")] >= 600


@pytest.mark.parametrize(
    ("queue", "rows", "module", "job", "run"),
    [
        ("document_ocr", _ocr_row, document_ocr_worker, "_run", document_ocr_worker.start_document_ocr_worker),
        ("board_dispatch", _dispatch_row, board_dispatch_worker, "process_dispatch", board_dispatch_worker.run_pass),
    ],
)
async def test_a_job_worker_reads_the_due_time_after_its_claim_and_before_the_job(
    queue_db: PersistenceDB,
    monkeypatch: pytest.MonkeyPatch,
    due: SignalingDue,
    queue: QueueName,
    rows: Callable[..., Awaitable[None]],
    module: object,
    job: str,
    run: Run,
) -> None:
    now = datetime.now(UTC)
    await rows(queue_db, now, available=-20)
    await rows(queue_db, now, available=-10)
    seen: list[dict[QueueName, datetime | None]] = []
    ran = anyio.Event()

    async def work(_claim: object) -> None:
        seen.append(dict(due))
        ran.set()

    monkeypatch.setattr(module, job, work)
    _with_token(monkeypatch)

    await _until(run, ran)

    # The claim took the older row, so the age left is the newer one's, and it was published before the job ran.
    assert seen[0] == {queue: _at(now, -10)}
