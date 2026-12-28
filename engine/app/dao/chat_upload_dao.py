"""Short, fenced transactions for the multipart upload receipt."""

from dataclasses import dataclass
from uuid import UUID, uuid4

from app.core.json_types import str_from_row_opt
from app.db.errors import UniqueViolationError
from app.db.session import connection_ctx


@dataclass(frozen=True, slots=True)
class UploadIdentity:
    user_id: UUID
    agent_id: UUID
    upload_id: UUID


@dataclass(frozen=True, slots=True)
class UploadClaim:
    token: UUID
    candidate: str | None
    version: str | None
    publication_id: str | None


@dataclass(frozen=True, slots=True)
class UploadReceipt:
    candidate: str
    version: str
    extracted: str
    publication_id: str | None


class UploadConflictError(Exception):
    """The request cannot safely create a file or return an earlier result."""


async def claim(identity: UploadIdentity, filename: str, sha256: str) -> UploadClaim | UploadReceipt:
    key = (identity.user_id, identity.agent_id, identity.upload_id)
    token = uuid4()
    async with connection_ctx() as db:
        # Retain small tombstones so an old key cannot silently become a new
        # upload. Only the bounded extracted text is cached, never an image.
        await db.execute(
            """UPDATE chat_uploads SET extracted=NULL WHERE (user_id, agent_id, upload_id) IN
               (SELECT user_id, agent_id, upload_id FROM chat_uploads
                WHERE completed_at < now() - interval '7 days' AND extracted IS NOT NULL
                ORDER BY completed_at LIMIT 32 FOR UPDATE SKIP LOCKED)"""
        )
    async with connection_ctx() as db:
        await db.execute(
            """INSERT INTO chat_uploads (user_id, agent_id, upload_id, filename, sha256)
               VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id, agent_id, upload_id) DO NOTHING""",
            (*key, filename, sha256),
        )
        row = await db.fetchone(
            """SELECT filename, sha256, candidate, version_token, publication_id, extracted, completed_at,
                      lease_until > clock_timestamp() AS busy, completed_at < now() - interval '7 days' AS expired
               FROM chat_uploads WHERE user_id=%s AND agent_id=%s AND upload_id=%s FOR UPDATE""",
            key,
        )
        if row is None or row["filename"] != filename or row["sha256"] != sha256:
            raise UploadConflictError("This upload ID belongs to a different file")
        candidate = str_from_row_opt(row["candidate"])
        version = str_from_row_opt(row["version_token"])
        publication_id = str_from_row_opt(row["publication_id"])
        if row["completed_at"] is not None:
            extracted = row["extracted"]
            if row["expired"] or candidate is None or version is None or not isinstance(extracted, bytes):
                raise UploadConflictError("This upload receipt has expired; attach the file again")
            return UploadReceipt(candidate, version, extracted.decode(), publication_id)
        if row["busy"]:
            raise UploadConflictError("This attachment is still uploading; retry shortly")
        await db.execute(
            """UPDATE chat_uploads SET claim_token=%s, lease_until=clock_timestamp() + interval '5 minutes'
               WHERE user_id=%s AND agent_id=%s AND upload_id=%s""",
            (token, *key),
        )
        return UploadClaim(token, candidate, version, publication_id)


async def reserve(token: UUID, candidate: str | None, publication_id: str | None = None) -> None:
    """Set before a create; clear only when the provider definitely refused it."""
    try:
        async with connection_ctx() as db:
            owned = await db.fetchval(
                """UPDATE chat_uploads SET candidate=%s, publication_id=%s,
                       lease_until=clock_timestamp() + interval '5 minutes'
                   WHERE claim_token=%s AND lease_until > clock_timestamp() AND version_token IS NULL
                   RETURNING true""",
                (candidate, publication_id, token),
            )
    except UniqueViolationError as exc:
        raise UploadConflictError("Another upload is writing this filename; retry shortly") from exc
    if not owned:
        raise UploadConflictError("Upload ownership changed; retry this attachment")


async def published(token: UUID, version: str) -> None:
    async with connection_ctx() as db:
        if not await db.fetchval(
            """UPDATE chat_uploads SET version_token=%s, lease_until=clock_timestamp() + interval '5 minutes'
               WHERE claim_token=%s AND lease_until > clock_timestamp() AND candidate IS NOT NULL
                 AND version_token IS NULL RETURNING true""",
            (version, token),
        ):
            raise UploadConflictError("Upload ownership changed before extraction; retry this attachment")


async def complete(token: UUID, extracted: str) -> None:
    async with connection_ctx() as db:
        if not await db.fetchval(
            """UPDATE chat_uploads SET extracted=%s, completed_at=now(), claim_token=NULL, lease_until=NULL
               WHERE claim_token=%s AND lease_until > clock_timestamp() AND version_token IS NOT NULL RETURNING true""",
            (extracted.encode(), token),
        ):
            raise UploadConflictError("Upload ownership changed during extraction; retry this attachment")


async def forget_extracted(agent_id: UUID) -> int:
    """Drop the text of each of the agent's uploads, as `claim` does after 7 days, and return how many had one.

    It is only read when the same upload is sent again, which then has to be attached anew.
    """
    async with connection_ctx() as db:
        rows = await db.fetchall(
            """UPDATE chat_uploads SET extracted=NULL WHERE agent_id=%(agent_id)s AND extracted IS NOT NULL
               RETURNING upload_id""",
            {"agent_id": agent_id},
        )
    return len(rows)


async def release(token: UUID) -> None:
    async with connection_ctx() as db:
        await db.execute("UPDATE chat_uploads SET claim_token=NULL, lease_until=NULL WHERE claim_token=%s", (token,))
