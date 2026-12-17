from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import anyio
import pytest

from app.core.domain.gateway import GatewayMessageStatus
from app.records.agent import AgentRecord
from app.records.channel_config import ChannelConfigRecord
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord, TerminalReason
from app.records.outbound_plan import OutboundChunk, OutboundFileChunk, OutboundPlan, OutboundTarget
from app.services import gateway_report_relay as relay, gateway_report_relay_expiry as expiry
from app.services.channels.outbound_identity import OutboundPreflight
from app.services.channels.outbound_plan import ConfiguredOutbound
from app.services.channels.types import im_provider_key
from app.services.channels.whatsapp_personal_journal import PersonalSendTerminalError, observe
from app.services.openclaw_routing import PreparedOpenClawMessage


class RelayStore:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 16, tzinfo=UTC)
        tenant = uuid4()
        self.source = AgentRecord(uuid4(), "source", uuid4(), tenant_id=tenant)
        self.destination = AgentRecord(uuid4(), "destination", uuid4(), tenant_id=tenant)
        self.session = ChatSessionRecord(
            uuid4(), self.source.id, uuid4(), source_channel="slack", external_conv_id="C1"
        )
        self.other_sessions: dict[UUID, ChatSessionRecord] = {}
        self.config = ChannelConfigRecord(uuid4(), self.source.id, app_id="account", app_secret="secret")
        self.message = GatewayMessageRecord(
            uuid4(),
            self.source.id,
            "request",
            status=GatewayMessageStatus.COMPLETED,
            result="authoritative",
            sender_agent_id=self.destination.id,
            conversation_id=str(self.session.id),
        )
        self.rows: dict[UUID, GatewayReportDeliveryRecord] = {}
        self.inbox: list[GatewayMessageRecord] = []
        self.wakes: list[str] = []
        self.sends: list[str] = []
        self.transaction = ContextVar("relay_test_transaction", default=False)
        self.fail_ack = False
        self.fail_send = False
        self.crash_after_send = False
        self.preparation_elapsed = 0
        self.send_entered = anyio.Event()
        self.block_send = False
        self.on_prepare: Callable[[], None] = lambda: None
        self.on_lock: Callable[[], None] = lambda: None
        self.send_error: Exception | None = None
        self.block_enqueue = False
        self.enqueue_entered = anyio.Event()
        self.claim_calls: list[int | None] = []
        self.provider_free_calls: list[Mapping[str, int] | None] = []
        self.stalled = set[str]()
        self.unstall = anyio.Event()
        self.active = Counter[str]()
        self.peak = Counter[str]()
        self.sent_by = Counter[str]()
        self.jitter = 1.0
        self.personal_qr = False
        self.bridge_journal: dict[UUID, str] = {}
        self.before_enqueue: Callable[[], None] = lambda: None
        self.on_retire: Callable[[], None] = lambda: None
        self.other_route_sends = set[UUID]()

    def clock(self) -> datetime:
        return self.now

    def session_on(self, channel: str) -> ChatSessionRecord:
        """An IM session of the source agent on another channel, reachable by its own delivery intents."""
        session = ChatSessionRecord(
            uuid4(), self.source.id, uuid4(), source_channel=channel, external_conv_id=f"{channel}-{uuid4()}"
        )
        self.other_sessions[session.id] = session
        return session

    def lookup_session(self, session_id: UUID) -> ChatSessionRecord | None:
        return self.session if session_id == self.session.id else self.other_sessions.get(session_id)

    def provider_of(self, row: GatewayReportDeliveryRecord) -> str | None:
        session = self.lookup_session(row.destination_id) if row.destination_kind == "im" else None
        return im_provider_key(session.source_channel) if session is not None else None

    def intent(self, kind: str = "agent", *, session: ChatSessionRecord | None = None) -> GatewayReportDeliveryRecord:
        assert kind in {"agent", "im"}
        row = GatewayReportDeliveryRecord(
            uuid4(),
            self.message.id,
            "agent" if kind == "agent" else "im",
            self.destination.id if kind == "agent" else (session or self.session).id,
            tenant_id=self.source.tenant_id,
            available_at=self.now,
            created_at=self.now,
        )
        self.rows[row.id] = row
        return row

    async def claim_batch(
        self,
        *,
        limit: int,
        lease_seconds: float,
        now: datetime,
        per_tenant_limit: int | None = None,
        provider_free: Mapping[str, int] | None = None,
    ) -> list[GatewayReportDeliveryRecord]:
        free = dict(provider_free or {})
        taken = Counter[str]()
        eligible: list[GatewayReportDeliveryRecord] = []
        for r in self.rows.values():
            if (
                r.delivered_at is not None
                or r.terminal_at is not None
                or r.available_at is None
                or r.available_at > now
                or (r.lease_expires_at is not None and r.lease_expires_at > now)
            ):
                continue
            provider = self.provider_of(r)
            if provider in free:
                if taken[provider] >= free[provider]:
                    continue  # past the provider's allowance: never leased, so no attempt and no new available_at
                taken[provider] += 1
            eligible.append(r)
        ranks = Counter[UUID | None]()
        ranked: list[tuple[int, GatewayReportDeliveryRecord]] = []
        for r in eligible:
            ranks[r.tenant_id] += 1
            ranked.append((ranks[r.tenant_id], r))
        cap = limit if per_tenant_limit is None else per_tenant_limit
        due = [r for rank, r in sorted(ranked, key=lambda item: item[0]) if rank <= cap][:limit]
        self.claim_calls.append(per_tenant_limit)
        self.provider_free_calls.append(provider_free)
        for row in due:
            row.claim_token = uuid4()
            row.lease_expires_at = now + timedelta(seconds=lease_seconds)
            row.attempts += 1
        return [replace(row, provider_key=self.provider_of(row)) for row in due]

    async def lock_claim(self, claim: GatewayReportDeliveryRecord, *, now: datetime) -> bool:
        row = self.rows.get(claim.id)
        return bool(
            row
            and claim.claim_token is not None
            and row.claim_token == claim.claim_token
            and row.delivered_at is None
            and row.terminal_at is None
            and row.lease_expires_at
            and row.lease_expires_at > now
        )

    async def acknowledge(self, claim: GatewayReportDeliveryRecord, *, now: datetime) -> bool:
        if self.fail_ack or not await self.lock_claim(claim, now=now):
            return False
        self.rows[claim.id].delivered_at = now
        self.rows[claim.id].claim_token = None
        self.rows[claim.id].lease_expires_at = None
        return True

    async def retry(self, claim: GatewayReportDeliveryRecord, *, available_at: datetime, now: datetime) -> bool:
        if not await self.lock_claim(claim, now=now):
            return False
        row = self.rows[claim.id]
        row.available_at, row.claim_token, row.lease_expires_at = available_at, None, None
        return True

    async def initialize_plan(self, claim: GatewayReportDeliveryRecord, plan: OutboundPlan, *, now: datetime) -> bool:
        row = self.rows[claim.id]
        if row.im_plan is not None or row.next_chunk != 0 or not await self.lock_claim(claim, now=now):
            return False
        row.im_plan = plan
        return True

    async def stored_plan(self, claim: GatewayReportDeliveryRecord) -> OutboundPlan | None:
        row = self.rows.get(claim.id)
        if row is None or row.claim_token != claim.claim_token or row.next_chunk != claim.next_chunk:
            return None
        return row.im_plan

    async def checkpoint_chunk(self, claim: GatewayReportDeliveryRecord, *, now: datetime) -> bool:
        row = self.rows[claim.id]
        if self.fail_ack or not await self.lock_claim(claim, now=now):
            return False
        if row.im_plan is None or row.next_chunk != claim.next_chunk or row.next_chunk >= len(row.im_plan.chunks):
            return False
        row.next_chunk += 1
        if row.next_chunk == len(row.im_plan.chunks):
            row.delivered_at = now
        elif row.im_plan.target.mode == "personal_qr":
            row.attempts = 0
        row.available_at, row.claim_token, row.lease_expires_at = now, None, None
        return True

    async def checkpoint_terminal(
        self, claim: GatewayReportDeliveryRecord, reason: TerminalReason, *, now: datetime, detail: str | None = None
    ) -> bool:
        row = self.rows[claim.id]
        if not await self.lock_claim(claim, now=now):
            return False
        if row.im_plan is None or row.next_chunk != claim.next_chunk or row.next_chunk + 1 >= len(row.im_plan.chunks):
            return False
        row.next_chunk += 1
        row.terminal_reason, row.terminal_at, row.failure_detail = reason, now, detail
        row.claim_token, row.lease_expires_at = None, None
        return True

    async def finish_terminal(
        self, delivery_id: UUID, claim_token: UUID, reason: TerminalReason, *, now: datetime, detail: str | None = None
    ) -> bool:
        row = self.rows[delivery_id]
        claim = replace(row, claim_token=claim_token)
        if not await self.lock_claim(claim, now=now):
            return False
        row.terminal_reason, row.terminal_at, row.failure_detail = reason, now, detail
        row.claim_token, row.lease_expires_at = None, None
        return True

    async def lock_identity(self, claim: GatewayReportDeliveryRecord) -> None:
        assert self.transaction.get()
        self.on_lock()

    @asynccontextmanager
    async def connection(self) -> AsyncGenerator[None]:
        assert not self.transaction.get()
        token = self.transaction.set(True)
        inbox, rows, journal = (
            self.inbox.copy(),
            {k: replace(v) for k, v in self.rows.items()},
            self.bridge_journal.copy(),
        )
        try:
            yield
        except BaseException:
            self.inbox, self.rows, self.bridge_journal = inbox, rows, journal
            raise
        else:
            self.wakes.extend(row.content for row in self.inbox[len(inbox) :])
        finally:
            self.transaction.reset(token)

    async def get_message(self, message_id: UUID) -> GatewayMessageRecord | None:
        return self.message if message_id == self.message.id else None

    async def get_agent(self, agent_id: UUID) -> AgentRecord | None:
        return next((a for a in (self.source, self.destination) if a.id == agent_id), None)

    async def get_agents(self, ids: Sequence[UUID]) -> list[AgentRecord]:
        return [agent for agent in (self.source, self.destination) if agent.id in ids]

    async def get_session(self, session_id: UUID) -> ChatSessionRecord | None:
        return self.lookup_session(session_id)

    async def prepare(self, *, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        assert not self.transaction.get()
        self.now += timedelta(seconds=self.preparation_elapsed)
        self.on_prepare()
        return PreparedOpenClawMessage(agent, content, "primary", None, "test")

    async def enqueue(
        self, prepared: PreparedOpenClawMessage, *, sender_agent_id: UUID, conversation_id: str | None = None
    ) -> GatewayMessageRecord:
        assert self.transaction.get()
        assert sender_agent_id == self.source.id
        row = GatewayMessageRecord(
            uuid4(),
            prepared.agent.id,
            prepared.content,
            sender_agent_id=sender_agent_id,
            conversation_id=conversation_id,
        )
        self.inbox.append(row)
        self.enqueue_entered.set()
        if self.block_enqueue:
            await anyio.sleep_forever()
        return row

    async def send(self, *, agent: AgentRecord, session: ChatSessionRecord, content: str, strict: bool = False) -> None:
        assert not self.transaction.get()
        assert strict
        assert agent.id == session.agent_id
        self.send_entered.set()
        if self.block_send:
            await anyio.sleep_forever()
        if self.fail_send:
            raise OSError("provider failure")
        if self.send_error is not None:
            raise self.send_error
        self.sends.append(content)
        if self.crash_after_send:
            self.now += timedelta(seconds=61)

    async def outbound(self, agent: AgentRecord, session: ChatSessionRecord) -> ConfiguredOutbound:
        target = OutboundTarget.model_validate(
            {
                "provider": im_provider_key(session.source_channel),
                "mode": "personal_qr" if self.personal_qr else "cloud",
                "config_id": self.config.id,
                "account": [self.config.app_id or ""],
                "destination": session.external_conv_id,
            }
        )
        return ConfiguredOutbound(target, self.config)

    async def preflight(self, outbound: ConfiguredOutbound) -> OutboundPreflight:
        assert not self.transaction.get()
        return OutboundPreflight(deepcopy(outbound), outbound.target)

    async def send_chunk(
        self,
        outbound: ConfiguredOutbound,
        chunk: OutboundChunk,
        *,
        clock: Callable[[], datetime] | None = None,
        guard: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        provider = outbound.target.provider.value
        self.active[provider] += 1
        self.peak[provider] = max(self.peak[provider], self.active[provider])
        try:
            if provider in self.stalled:
                await self.unstall.wait()
            if outbound.target.mode == "personal_qr":
                self.before_enqueue()
                if guard is not None:
                    await guard()
                if chunk.key in self.other_route_sends:
                    raise PersonalSendTerminalError("personal_target_changed")
                state = self.bridge_journal.setdefault(chunk.key, "pending")
                match state:
                    case "pending" | "dispatch_started" | "accepted" | "rejected" | "uncertain" | "cancelled":
                        observe(state)
                    case _:
                        raise AssertionError(state)
                self.sent_by[provider] += 1
                return
            await self.send(agent=self.source, session=self.session, content=chunk.text, strict=True)
            self.sent_by[provider] += 1
        finally:
            self.active[provider] -= 1

    async def retire_chunk(self, target: OutboundTarget, chunk: OutboundChunk | OutboundFileChunk) -> str | None:
        assert self.transaction.get()
        if target.mode != "personal_qr":
            return None
        if chunk.key in self.other_route_sends:
            raise PersonalSendTerminalError("personal_target_changed")
        state = self.bridge_journal.get(chunk.key, "cancelled")
        if state == "pending":
            state = self.bridge_journal[chunk.key] = "cancelled"
        self.on_retire()
        return state

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(relay, "agent_work_blocking_codes", AsyncMock(return_value=()))
        monkeypatch.setattr(relay, "gateway_report_delivery_dao", self)
        monkeypatch.setattr(expiry, "gateway_report_delivery_dao", self)
        monkeypatch.setattr(expiry, "connection_ctx", self.connection)
        monkeypatch.setattr(expiry, "retire_chunk", self.retire_chunk)
        monkeypatch.setattr(relay.gateway_message_dao, "get", self.get_message)
        monkeypatch.setattr(relay.agent_dao, "get", self.get_agent)
        monkeypatch.setattr(relay.agent_dao, "get_many", self.get_agents)
        monkeypatch.setattr(relay.chat_session_dao, "get", self.get_session)
        monkeypatch.setattr(relay, "connection_ctx", self.connection)
        monkeypatch.setattr(relay, "_lock_identity", self.lock_identity)
        monkeypatch.setattr(relay, "prepare_openclaw_message", self.prepare)
        monkeypatch.setattr(relay, "enqueue_prepared_openclaw_message", self.enqueue)
        monkeypatch.setattr(relay, "configured_outbound", self.outbound)
        monkeypatch.setattr(relay, "preflight_outbound", self.preflight)
        monkeypatch.setattr(relay, "send_chunk", self.send_chunk)
        monkeypatch.setattr(relay, "jitter_unit", lambda: self.jitter)
