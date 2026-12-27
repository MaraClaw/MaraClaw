"""DAO for llm_models"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import ClassVar, final, override
from uuid import UUID, uuid4

from app.core.json_types import str_from_row, uuid_from_row, uuid_from_row_opt
from app.core.logging import logger
from app.core.stored_credentials import StoredCredentialError, open_credential, seal_credential
from app.dao.base import BaseDAO
from app.dao.credential_contexts import model_key_context
from app.records.llm import LLMModelRecord, RefreshClaim, RefreshFence, RefreshState, SubscriptionRenewalCandidate

_LLM_COLUMNS = (
    "id",
    "tenant_id",
    "provider",
    "model",
    "api_key_encrypted",
    "base_url",
    "label",
    "max_tokens_per_day",
    "enabled",
    "supports_vision",
    "temperature",
    "request_timeout",
    "max_output_tokens",
    "reasoning_effort",
    "auth_kind",
    "refresh_token_encrypted",
    "token_expires_at",
    "oauth_account_id",
    "created_at",
    "updated_at",
)

# The credential a refresh attempt was made on, as the hash of the two stored ciphertexts (``m`` is the model row): the
# attempt is for this credential only, and a new sign-in or an edit of either secret ends its claim on the row.
_CREDENTIAL_DIGEST = (
    "encode(sha256(convert_to(COALESCE(m.api_key_encrypted, '') || chr(10) || "
    "COALESCE(m.refresh_token_encrypted, ''), 'UTF8')), 'hex')"
)

# A digest of the stored access token (``m`` is the model row). It changes exactly when the row is persisted with a new
# token, so the renewal loop reads a refresh or a new sign-in off it, whatever the new expiry.
_ACCESS_MARKER = "md5(m.api_key_encrypted)"


@final
class LLMModelDAO(BaseDAO[LLMModelRecord]):
    """DAO for LLM model pool rows."""

    table: ClassVar[str] = "llm_models"
    columns: ClassVar[tuple[str, ...]] = _LLM_COLUMNS
    record_factory = staticmethod(LLMModelRecord.from_row)

    @override
    def _from_row(self, row: Mapping[str, object]) -> LLMModelRecord:
        record = self.record_factory(row)
        if record.auth_kind == "api_key" and record.api_key_encrypted:
            _ = open_credential(record.api_key_encrypted, model_key_context(record.tenant_id, record.id))
        return record

    @override
    def _deleted_row(self, row: Mapping[str, object]) -> LLMModelRecord:
        return replace(self.record_factory(row), api_key_encrypted="", refresh_token_encrypted=None)

    @override
    def _updated_row(self, row: Mapping[str, object]) -> LLMModelRecord:
        try:
            return self._from_row(row)
        except StoredCredentialError:
            return self._deleted_row(row)

    @override
    async def create(self, *, obj_in: Mapping[str, object]) -> LLMModelRecord:
        data = {**obj_in, "id": obj_in.get("id", uuid4())}
        if data.get("auth_kind", "api_key") == "api_key" and data.get("api_key_encrypted"):
            data["api_key_encrypted"] = seal_credential(
                str_from_row(data["api_key_encrypted"]),
                model_key_context(uuid_from_row_opt(data.get("tenant_id")), uuid_from_row(data["id"])),
            )
        return await super().create(obj_in=data)

    @override
    async def update(self, *, db_obj: LLMModelRecord, obj_in: Mapping[str, object]) -> LLMModelRecord:
        data = dict(obj_in)
        kind = str_from_row(data.get("auth_kind", db_obj.auth_kind))
        if kind == "api_key" and data.get("api_key_encrypted"):
            data["api_key_encrypted"] = seal_credential(
                str_from_row(data["api_key_encrypted"]),
                model_key_context(uuid_from_row_opt(data.get("tenant_id", db_obj.tenant_id)), db_obj.id),
            )
        return await super().update(db_obj=db_obj, obj_in=data)

    async def get_metadata(self, record_id: UUID) -> LLMModelRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM llm_models WHERE id = %(id)s", {"id": record_id}
            )
            return self._deleted_row(row) if row is not None else None

    async def list_metadata_for_tenant(self, tenant_id: UUID | None) -> Sequence[LLMModelRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM llm_models "
                + ("WHERE tenant_id = %(tenant_id)s " if tenant_id is not None else "")
                + "ORDER BY created_at DESC NULLS LAST",
                {"tenant_id": tenant_id},
            )
            return [self._deleted_row(row) for row in rows]

    async def list_enabled(self, *, tenant_id: UUID | None = None) -> Sequence[LLMModelRecord]:
        params: dict[str, object] = {}
        clauses = ["enabled = TRUE"]
        if tenant_id is not None:
            clauses.append("tenant_id = %(tenant_id)s")
            params["tenant_id"] = tenant_id
        where = " AND ".join(clauses)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM llm_models WHERE {where} ORDER BY label ASC",
                params or None,
            )
            return [self._from_row(row) for row in rows]

    async def list_enabled_readable(self, *, tenant_id: UUID) -> Sequence[LLMModelRecord]:
        """The company's enabled rows in id order, without a row whose stored key no longer opens.

        `list_enabled` raises `StoredCredentialError` for one tampered row; a caller that cannot let one bad row take
        every other row down (the guest config catalog) uses this and gets a warning per skipped row instead.
        """
        return await self._readable("enabled = TRUE AND tenant_id = %(tenant_id)s", tenant_id)

    async def list_readable(self, *, tenant_id: UUID) -> Sequence[LLMModelRecord]:
        """`list_enabled_readable`, with the rows that are turned off."""
        return await self._readable("tenant_id = %(tenant_id)s", tenant_id)

    async def _readable(self, condition: str, tenant_id: UUID) -> Sequence[LLMModelRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM llm_models WHERE {condition} ORDER BY id ASC",
                {"tenant_id": tenant_id},
            )
        readable: list[LLMModelRecord] = []
        for row in rows:
            try:
                readable.append(self._from_row(row))
            except StoredCredentialError:
                logger.warning("[llm] skipping model {}: its stored key cannot be read", row["id"])
        return readable

    async def first_enabled_id_for_tenant(self, tenant_id: UUID) -> UUID | None:
        async with self.session() as db:
            return uuid_from_row_opt(
                await db.fetchval(
                    "SELECT id FROM llm_models "
                    "WHERE tenant_id = %(tenant_id)s AND enabled IS TRUE "
                    "ORDER BY created_at ASC NULLS LAST LIMIT 1",
                    {"tenant_id": tenant_id},
                )
            )

    async def list_for_tenant(self, tenant_id: UUID | None) -> Sequence[LLMModelRecord]:
        """List models for a tenant (or all models when tenant_id is None)."""
        async with self.session() as db:
            if tenant_id is None:
                rows = await db.fetchall(
                    f"SELECT {self._select_list()} FROM llm_models ORDER BY created_at DESC NULLS LAST"
                )
            else:
                rows = await db.fetchall(
                    f"SELECT {self._select_list()} FROM llm_models "
                    "WHERE tenant_id = %(tenant_id)s ORDER BY created_at DESC NULLS LAST",
                    {"tenant_id": tenant_id},
                )
            return [self._from_row(row) for row in rows]

    async def get_subscription_for_tenant(
        self, tenant_id: UUID, *, auth_kind: str = "grok_subscription"
    ) -> LLMModelRecord | None:
        """Return the company subscription row for ``auth_kind`` when one exists."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM llm_models "
                "WHERE tenant_id = %(tenant_id)s AND auth_kind = %(auth_kind)s "
                "ORDER BY updated_at DESC NULLS LAST LIMIT 1",
                {"tenant_id": tenant_id, "auth_kind": auth_kind},
            )
            return self._from_row(row) if row is not None else None

    async def list_subscription_renewal_candidates(self) -> Sequence[SubscriptionRenewalCandidate]:
        """The enabled company subscription rows an active company really uses, as metadata only.

        Used means: a company default or fallback slot, or the primary or fallback model of any of its agents. A
        disabled row is never returned (persisting a refresh would enable it again) and no credential is selected.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT m.id, m.tenant_id, m.label, m.auth_kind, m.token_expires_at, m.updated_at, "
                "COALESCE(m.refresh_token_encrypted, '') <> '' AS has_refresh_token, "
                f"{_ACCESS_MARKER} AS access_marker "
                "FROM llm_models m JOIN tenants t ON t.id = m.tenant_id "
                "WHERE m.enabled IS TRUE AND t.is_active IS TRUE "
                "AND m.auth_kind IN ('grok_subscription', 'chatgpt_subscription') "
                "AND (t.default_model_id = m.id OR t.default_fallback_model_id = m.id OR m.id IN ("
                "SELECT primary_model_id FROM agents WHERE primary_model_id IS NOT NULL "
                "UNION SELECT fallback_model_id FROM agents WHERE fallback_model_id IS NOT NULL)) "
                "ORDER BY m.tenant_id, m.id"
            )
            return [SubscriptionRenewalCandidate.from_row(row) for row in rows]

    async def access_marker(self, model_id: UUID) -> str | None:
        """The marker of the row's stored access token as the renewal listing carries it; None when the row is gone."""
        async with self.session() as db:
            sql = f"SELECT {_ACCESS_MARKER} FROM llm_models m WHERE m.id = %(id)s"
            marker = await db.fetchval(sql, {"id": model_id})
            return None if marker is None else str_from_row(marker)

    async def claim_refresh(self, model_id: UUID, lease: timedelta) -> RefreshClaim:
        """Claim the refresh of a subscription row, or learn why it cannot be had.

        One statement arbitrates every replica: the row takes the claim when it has no attempt or its attempt was made
        on a credential the row no longer holds. Otherwise the attempt on record decides, and is never touched: a live
        lease is another caller still refreshing (``LIVE``); a lapsed or abandoned one was cut off after the provider
        may have spent the single-use refresh token (``UNRESOLVED``), so nobody takes it over and the token is never
        presented twice. The lease is counted on the database clock.
        """
        token = uuid4()
        async with self.session() as db:
            claimed = await db.fetchval(
                "INSERT INTO llm_model_refresh_attempts AS a (model_id, claim_token, credential_digest, lease_expires_at) "
                f"SELECT m.id, %(token)s, {_CREDENTIAL_DIGEST}, clock_timestamp() + %(lease)s "
                "FROM llm_models m WHERE m.id = %(id)s "
                "ON CONFLICT (model_id) DO UPDATE SET claim_token = EXCLUDED.claim_token, "
                "credential_digest = EXCLUDED.credential_digest, lease_expires_at = EXCLUDED.lease_expires_at "
                "WHERE a.credential_digest <> EXCLUDED.credential_digest RETURNING TRUE",
                {"id": model_id, "token": token, "lease": lease},
            )
            if claimed:
                return RefreshClaim(RefreshState.CLAIMED, RefreshFence(model_id, token))
            lapsed = await db.fetchval(
                "SELECT lease_expires_at <= clock_timestamp() FROM llm_model_refresh_attempts WHERE model_id = %(id)s",
                {"id": model_id},
            )
        return RefreshClaim(RefreshState.UNRESOLVED if lapsed else RefreshState.LIVE)

    async def refresh_in_flight(self, model_id: UUID) -> bool:
        """Whether a caller is refreshing the row now: an attempt on its current credential with an unexpired lease."""
        async with self.session() as db:
            return bool(
                await db.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM llm_model_refresh_attempts a JOIN llm_models m ON m.id = a.model_id "
                    "WHERE a.model_id = %(id)s AND a.lease_expires_at > clock_timestamp() "
                    f"AND a.credential_digest = {_CREDENTIAL_DIGEST})",
                    {"id": model_id},
                )
            )

    async def end_refresh(self, fence: RefreshFence) -> bool:
        """End the claim: it settled with the token write, or the provider proved it spent nothing.

        False when the row's attempt is no longer this claim's (a new sign-in ended it or another credential replaced it).
        """
        async with self.session() as db:
            return bool(
                await db.fetchval(
                    "DELETE FROM llm_model_refresh_attempts WHERE model_id = %(id)s AND claim_token = %(token)s "
                    "RETURNING TRUE",
                    {"id": fence.model_id, "token": fence.token},
                )
            )

    async def abandon_refresh(self, fence: RefreshFence) -> None:
        """Leave the claim on record, over: the provider may have spent the refresh token and the outcome is unknown."""
        async with self.session() as db:
            await db.execute(
                "UPDATE llm_model_refresh_attempts SET lease_expires_at = clock_timestamp() "
                "WHERE model_id = %(id)s AND claim_token = %(token)s",
                {"id": fence.model_id, "token": fence.token},
            )

    async def supersede_refresh(self, model_id: UUID) -> None:
        """A new sign-in replaced the credential: whatever attempt the row had is over, claimed or unresolved."""
        async with self.session() as db:
            await db.execute("DELETE FROM llm_model_refresh_attempts WHERE model_id = %(id)s", {"id": model_id})


llm_model_dao = LLMModelDAO()
