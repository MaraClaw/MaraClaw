"""Attempt-keyed immutable evidence. Release locks during storage I/O and re-authorize before publishing."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import HTTPException

from app.core.acl_locks import lock_tenants
from app.core.json_types import str_from_row
from app.core.notification_kinds import NotificationKind
from app.dao import organization_billing_queries as query, organization_billing_writes as writes
from app.db.connection import DbConnection
from app.db.session import connection_ctx, durable_transaction, run_after_commit
from app.records.organization_billing_settlement import (
    FIRST_PAGE,
    BillingCode,
    BillingError,
    InvoiceDetail,
    InvoiceKey,
    InvoiceState,
)
from app.services.capacity_evidence import (
    MAX_EVIDENCE_BYTES,
    EvidenceFile,
    discard_evidence,
    safe_filename,
    sha256_hex,
    sniff_evidence,
    store_evidence,
)
from app.services.storage_runtime.base import StorageReadLimitExceededError
from app.services.storage_runtime.facade import get_storage_backend


async def _upload_slot(
    db: DbConnection, key: InvoiceKey, attempt: UUID, *, actor: UUID, digest: str, at: datetime
) -> tuple[InvoiceState, bool]:
    await query.authorize(db, actor, key.tenant_id)
    current = await query.current(db, key, at)
    row = await db.fetchone(
        """SELECT submitted_by,sha256 FROM organization_billing_attempts
        WHERE tenant_id=%(tenant)s AND invoice_id=%(invoice)s AND id=%(attempt)s""",
        {"tenant": key.tenant_id, "invoice": key.invoice_id, "attempt": attempt},
    )
    if row is not None:
        if row["submitted_by"] == actor and row["sha256"] == digest:
            return current, True
        raise BillingError(BillingCode.CONFLICT)
    latest = current.latest_attempt
    if current.invoice.paid_at is not None or (latest is not None and latest.action is None):
        raise BillingError(BillingCode.CONFLICT)
    if at < current.invoice.available_at or (
        latest is not None and latest.reviewed_at is not None and at < latest.reviewed_at
    ):
        raise BillingError(BillingCode.INVALID_INPUT)
    return current, False


async def submit_evidence(
    user_id: UUID, key: InvoiceKey, attempt_id: UUID, *, data: bytes, filename: str | None, now: datetime | None = None
) -> InvoiceDetail:
    digest = sha256_hex(data) if len(data) <= MAX_EVIDENCE_BYTES else ""
    async with durable_transaction() as db:
        await lock_tenants(db, (key.tenant_id,), shared=True)
        current, replay = await _upload_slot(
            db, key, attempt_id, actor=user_id, digest=digest, at=now or datetime.now(UTC)
        )
        if replay:
            return await query.detail(db, current, FIRST_PAGE)
    if len(data) > MAX_EVIDENCE_BYTES:
        raise BillingError(BillingCode.TOO_LARGE)
    kind = sniff_evidence(data)
    if kind is None:
        raise BillingError(BillingCode.UNSUPPORTED_TYPE)
    name = safe_filename(filename, kind)
    storage = get_storage_backend()
    prefix = f"_organization_renewals/{key.tenant_id}/{key.invoice_id}/{attempt_id}"
    try:
        stored = await store_evidence(storage, lambda: f"{prefix}/{uuid4()}.{kind.extension}", kind, data)
    except (OSError, HTTPException) as exc:
        raise BillingError(BillingCode.UNAVAILABLE) from exc

    committed = False

    def keep() -> None:
        nonlocal committed
        committed = True

    try:
        async with durable_transaction() as db:
            await lock_tenants(db, (key.tenant_id,))
            at = now or datetime.now(UTC)
            current, replay = await _upload_slot(db, key, attempt_id, actor=user_id, digest=digest, at=at)
            if replay:
                return await query.detail(db, current, FIRST_PAGE)
            recipient = await query.notice_recipient(db, None)
            await db.execute(
                """INSERT INTO organization_billing_attempts
                (id,tenant_id,invoice_id,number,submitted_by,submitted_at,filename,content_type,size_bytes,sha256,storage_key)
                VALUES (%(attempt)s,%(tenant)s,%(invoice)s,%(number)s,%(actor)s,%(at)s,%(name)s,%(type)s,%(size)s,%(digest)s,%(key)s)""",
                {
                    "attempt": attempt_id,
                    "tenant": key.tenant_id,
                    "invoice": key.invoice_id,
                    "number": (current.latest_attempt.number if current.latest_attempt else 0) + 1,
                    "actor": user_id,
                    "at": at,
                    "name": name,
                    "type": kind.content_type,
                    "size": len(data),
                    "digest": digest,
                    "key": stored,
                },
            )
            await writes.notice(
                db,
                key,
                recipient=recipient,
                kind=NotificationKind.ORGANIZATION_RENEWAL_SUBMITTED,
                body="A renewal receipt is awaiting your review.",
                now=at,
            )
            await writes.audit(db, key, actor=user_id, attempt=attempt_id, event="organization_renewal_submit", now=at)
            result = await query.detail(db, await query.current(db, key, at), FIRST_PAGE)
            run_after_commit(keep)
            return result
    finally:
        if not committed:
            with CancelScope(shield=True):
                await discard_evidence(storage, stored)


async def read_evidence(user_id: UUID, key: InvoiceKey, attempt_id: UUID, *, review: bool = False) -> EvidenceFile:
    """Hold the fresh authorization through the bounded download; the caller cannot supply a storage key."""
    async with connection_ctx() as db:
        await lock_tenants(db, (key.tenant_id,), shared=True)
        await query.authorize(db, user_id, key.tenant_id, review=review)
        row = await db.fetchone(
            """SELECT storage_key,filename,content_type,sha256 FROM organization_billing_attempts
            WHERE tenant_id=%(tenant)s AND invoice_id=%(invoice)s AND id=%(attempt)s""",
            {"tenant": key.tenant_id, "invoice": key.invoice_id, "attempt": attempt_id},
        )
        if row is None:
            raise BillingError(BillingCode.NOT_FOUND)
        try:
            data = await get_storage_backend().read_bytes_bounded(str_from_row(row["storage_key"]), MAX_EVIDENCE_BYTES)
        except FileNotFoundError:
            raise BillingError(BillingCode.NOT_FOUND) from None
        except (StorageReadLimitExceededError, OSError) as exc:
            raise BillingError(BillingCode.UNAVAILABLE) from exc
        if sha256_hex(data) != row["sha256"]:
            raise BillingError(BillingCode.UNAVAILABLE)
        return EvidenceFile(data, str_from_row(row["content_type"]), str_from_row(row["filename"]))
