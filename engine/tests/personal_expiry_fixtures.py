"""Real PostgreSQL lanes: one gateway report relayed into a personal send journal the test plays the bridge for.

A lane is one send path (WhatsApp Personal text, Zalo Personal text, Zalo Personal media) holding a completed reply and
its delivery intent. The relay runs for real on the fixture's first connection. The test answers for the bridge by
dispatching the oldest queued send and reporting its outcome, or leaves the queue alone to model a bridge that is down.
"""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, NamedTuple, assert_never
from uuid import UUID, uuid4

import anyio
import pytest
from pydantic import TypeAdapter
from tests.channel_submission_fixtures import ChannelDatabase, Clock
from tests.test_whatsapp_personal_integration import connected as whatsapp_connected, target_for as whatsapp_target_for
from tests.zalo_personal_fixtures import bind, connected as zalo_connected, route_for

from app.config import get_settings
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao as dao
from app.db import session as db_session
from app.db.connection import DbConnection
from app.db.session import connection_ctx, transaction
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord, TerminalReason
from app.records.whatsapp_personal import PersonalConnection, PersonalRoute
from app.records.zalo_personal import ZaloConnection
from app.services import gateway_report_relay as relay
from app.services.channels import channel_media
from app.services.channels.whatsapp_personal_events import handle_frame as whatsapp_handle_frame
from app.services.channels.whatsapp_personal_journal import authorize_dispatch as whatsapp_authorize
from app.services.channels.whatsapp_personal_protocol import SendResult as WhatsAppSendResult
from app.services.channels.zalo_personal_events import handle_frame as zalo_handle_frame
from app.services.channels.zalo_personal_journal import authorize_dispatch as zalo_authorize
from app.services.channels.zalo_personal_media_journal import authorize_media_dispatch, pending_media
from app.services.channels.zalo_personal_protocol import SendResult as ZaloSendResult
from app.services.storage_runtime.local import LocalStorageBackend

ATTEMPT_LIMIT: Final = get_settings().GATEWAY_REPORT_MAX_ATTEMPTS
AGE_LIMIT: Final = timedelta(hours=get_settings().GATEWAY_REPORT_MAX_AGE_HOURS)
MEDIA: Final = "MEDIA:/home/node/custom-state/workspace/report.pdf"

type LaneKind = Literal["whatsapp", "zalo", "zalo_media"]
type Outcome = Literal["accepted", "rejected", "uncertain"]
LANE_KIND: Final = TypeAdapter(LaneKind)

REPLIES: Final[dict[LaneKind, str]] = {"whatsapp": "a reply", "zalo": "a reply", "zalo_media": MEDIA}
TWO_CHUNK_REPLIES: Final[dict[LaneKind, str]] = {
    "whatsapp": "a" * 4097,
    "zalo": "a" * 2001,
    "zalo_media": f"caption\n{MEDIA}",
}
TABLES: Final[dict[LaneKind, tuple[str, ...]]] = {
    "whatsapp": ("whatsapp_personal_sends",),
    "zalo": ("zalo_personal_sends", "zalo_personal_media_sends"),
    "zalo_media": ("zalo_personal_sends", "zalo_personal_media_sends"),
}


REHOME: Final = {
    "whatsapp_personal_sends": "UPDATE whatsapp_personal_sends SET generation=%(generation)s WHERE command_id=%(id)s",
    "zalo_personal_sends": "UPDATE zalo_personal_sends SET generation=%(generation)s WHERE command_id=%(id)s",
    "zalo_personal_media_sends": "UPDATE zalo_personal_media_sends SET generation=%(generation)s WHERE command_id=%(id)s",
}
ROWS: Final = {
    "whatsapp_personal_sends": "SELECT command_id, state, finished_at FROM whatsapp_personal_sends",
    "zalo_personal_sends": "SELECT command_id, state, finished_at FROM zalo_personal_sends",
    "zalo_personal_media_sends": "SELECT command_id, state, finished_at FROM zalo_personal_media_sends",
}
AGE: Final = {
    "whatsapp_personal_sends": (
        "UPDATE whatsapp_personal_sends SET finished_at = now() - make_interval(hours => %(hours)s) "
        "WHERE finished_at IS NOT NULL"
    ),
    "zalo_personal_sends": (
        "UPDATE zalo_personal_sends SET finished_at = now() - make_interval(hours => %(hours)s) "
        "WHERE finished_at IS NOT NULL"
    ),
    "zalo_personal_media_sends": (
        "UPDATE zalo_personal_media_sends SET finished_at = now() - make_interval(hours => %(hours)s) "
        "WHERE finished_at IS NOT NULL"
    ),
}


class Sent(NamedTuple):
    command_id: UUID
    message_id: str


async def wait_until_blocked(waiting: DbConnection, observer: DbConnection, done: anyio.Event) -> None:
    """Poll from `observer` until `waiting` is blocked behind another transaction's lock, or `done` is set."""
    pid = waiting.raw.info.backend_pid
    while not done.is_set() and not await observer.fetchval(
        "SELECT cardinality(pg_blocking_pids(%(pid)s))", {"pid": pid}
    ):
        await anyio.lowlevel.checkpoint()


@dataclass(frozen=True, slots=True)
class Lane:
    kind: LaneKind
    f: ChannelDatabase
    owner: PersonalConnection | ZaloConnection
    clock: Clock
    intent: GatewayReportDeliveryRecord

    async def relay(self) -> int:
        return await relay.relay_batch(self.clock)

    async def report(self, intent: GatewayReportDeliveryRecord | None = None) -> GatewayReportDeliveryRecord:
        current = await dao.get((intent or self.intent).id)
        assert current is not None
        return current

    async def _sends(self) -> list[tuple[UUID, str, bool]]:
        """Every send of this lane as (command id, state, stamped for retention), read on the second connection."""
        async with transaction(self.f.db.second):
            rows = [row for table in TABLES[self.kind] for row in await self.f.db.second.fetchall(ROWS[table])]
        sends: list[tuple[UUID, str, bool]] = []
        for row in rows:
            command_id, state = row["command_id"], row["state"]
            if isinstance(command_id, UUID) and isinstance(state, str):
                sends.append((command_id, state, row["finished_at"] is not None))
        return sends

    async def journal(self) -> dict[UUID, str]:
        """Every send of this lane as command id to state, read on the second connection."""
        return {command_id: state for command_id, state, _ in await self._sends()}

    async def finished(self) -> set[UUID]:
        """The sends stamped for retention."""
        return {command_id for command_id, _, stamped in await self._sends() if stamped}

    async def age_journal(self, hours: int) -> None:
        """Finish every ended send of this lane `hours` ago, as a retention pass would find it."""
        async with transaction(self.f.db.second):
            for table in TABLES[self.kind]:
                await self.f.db.second.execute(AGE[table], {"hours": hours})

    async def lose_destination(self) -> None:
        """Delete the session the report is addressed to: an identity change the queued send must not outlive."""
        async with transaction(self.f.db.second):
            await self.f.db.second.execute("DELETE FROM chat_sessions WHERE id=%(id)s", {"id": self.f.db.session_id})

    async def reroute(self) -> None:
        """Point the session at another generation of the account: the route its send was queued on is revoked."""
        async with transaction(self.f.db.second):
            await self.f.db.second.execute(
                "UPDATE chat_sessions SET external_conv_id=%(route)s WHERE id=%(id)s",
                {"route": self.foreign_destination(), "id": self.f.db.session_id},
            )

    async def rehome_send(self, command_id: UUID) -> None:
        """Stamp a queued send with another connection generation, as a send queued on another route would be."""
        async with transaction(self.f.db.second):
            for table in TABLES[self.kind]:
                await self.f.db.second.execute(REHOME[table], {"generation": uuid4(), "id": command_id})

    def foreign_destination(self) -> str:
        """The lane's route under another connection generation."""
        match self.owner:
            case PersonalConnection():
                route = PersonalRoute.from_external_id(whatsapp_target_for(self.owner).destination)
                return route.model_copy(update={"generation": uuid4()}).external_id()
            case ZaloConnection():
                return route_for(self.owner).model_copy(update={"generation": uuid4()}).external_id()

    async def queue(self) -> UUID:
        """Run the first attempt: the plan is stored, the first chunk is queued for the bridge and the report waits."""
        assert await self.relay() == 1
        queued = await self.journal()
        (command_id,) = queued
        assert set(queued.values()) == {"pending"}
        self.clock.now += timedelta(seconds=1)
        return command_id

    async def dispatch(self) -> Sent | None:
        """The bridge authorizes the oldest queued send, as its next tick would."""
        match self.owner:
            case PersonalConnection():
                command = await whatsapp_authorize(self.owner)
                return Sent(command.command_id, command.message_id) if command is not None else None
            case ZaloConnection():
                text = await zalo_authorize(self.owner)
                if text is not None:
                    return Sent(text.command_id, f"native-{text.command_id}")
                queued = await pending_media(self.owner)
                media = await authorize_media_dispatch(self.owner, queued.command_id) if queued is not None else None
                return Sent(media.command_id, f"native-{media.command_id}") if media is not None else None

    async def answer(self, sent: Sent, outcome: Outcome) -> None:
        """The bridge reports how a dispatched send ended."""
        match self.owner:
            case PersonalConnection():
                await whatsapp_handle_frame(
                    self.owner,
                    WhatsAppSendResult(
                        type="send_result",
                        id="result",
                        token="test",
                        command_id=str(sent.command_id),
                        message_id=sent.message_id,
                        outcome=outcome,
                    ),
                )
            case ZaloConnection():
                await zalo_handle_frame(
                    self.owner,
                    ZaloSendResult(
                        type="send_result",
                        id="result",
                        token="test",
                        command_id=str(sent.command_id),
                        message_id=sent.message_id,
                        outcome=outcome,
                    ),
                )

    async def wear(self, *, attempts: int | None = None, aged: bool = False) -> None:
        """Move the report to a limit: the next claim is attempt `attempts`, or the report is a whole age window old."""
        async with transaction(self.f.db.second):
            if attempts is not None:
                await self.f.db.second.execute(
                    "UPDATE gateway_report_deliveries SET attempts=%(attempts)s WHERE id=%(id)s",
                    {"attempts": attempts - 1, "id": self.intent.id},
                )
            if aged:
                await self.f.db.second.execute(
                    "UPDATE gateway_report_deliveries SET created_at=%(at)s WHERE id=%(id)s",
                    {"at": self.clock.now - AGE_LIMIT, "id": self.intent.id},
                )

    async def two_chunks(self) -> None:
        async with transaction(self.f.db.second):
            await self.f.db.second.execute(
                "UPDATE gateway_messages SET result=%(result)s WHERE id=%(id)s",
                {"result": TWO_CHUNK_REPLIES[self.kind], "id": self.intent.message_id},
            )

    async def another_report(self) -> GatewayReportDeliveryRecord:
        """A fresh reply to the same conversation, due on the lane's clock however long the test has been running."""
        async with transaction(self.f.db.first):
            message_id = uuid4()
            await self.f.db.first.execute(
                "INSERT INTO gateway_messages(id,agent_id,content,status,result) "
                "VALUES(%(id)s,%(agent)s,'request','completed',%(result)s)",
                {"id": message_id, "agent": self.f.db.agent.id, "result": REPLIES[self.kind]},
            )
            created = await dao.create_intent(
                message_id=message_id,
                destination_kind="im",
                destination_id=self.f.db.session_id,
                tenant_id=self.f.tenant_id,
            )
        assert created is not None
        async with transaction(self.f.db.second):
            await self.f.db.second.execute(
                "UPDATE gateway_report_deliveries SET available_at=%(at)s WHERE id=%(id)s",
                {"at": self.clock.now, "id": created.id},
            )
        return await self.report(created)


def hold_settlement(lane: Lane, monkeypatch: pytest.MonkeyPatch) -> anyio.Event:
    """Hold the report's terminal write, inside the expiry transaction, until the second connection waits on its locks.

    The returned event is set when the settlement is reached."""
    reached = anyio.Event()
    settle = dao.finish_terminal

    async def held(
        delivery_id: UUID, claim_token: UUID, reason: TerminalReason, *, now: datetime, detail: str | None = None
    ) -> bool:
        reached.set()
        async with connection_ctx() as db:
            await wait_until_blocked(lane.f.db.second, db, anyio.Event())
        return await settle(delivery_id, claim_token, reason, now=now, detail=detail)

    monkeypatch.setattr(dao, "finish_terminal", held)
    return reached


async def _connect(f: ChannelDatabase, kind: LaneKind) -> tuple[PersonalConnection | ZaloConnection, str, str]:
    """The bridge's connection, the session's channel and its external conversation id."""
    match kind:
        case "whatsapp":
            owner = await whatsapp_connected(f)
            destination = whatsapp_target_for(owner).destination
            assert isinstance(owner, PersonalConnection)
            assert isinstance(destination, str)
            return owner, "whatsapp", destination
        case "zalo" | "zalo_media":
            owned = await zalo_connected(f)
            await bind(f, owned)
            return owned, "zalo_personal", route_for(owned).external_id()
        case unreachable:
            assert_never(unreachable)


@pytest.fixture(params=["whatsapp", "zalo", "zalo_media"])
async def lane(
    request: pytest.FixtureRequest, channel_db: ChannelDatabase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Lane:
    kind = LANE_KIND.validate_python(request.param)
    f = channel_db

    class Pool:
        @asynccontextmanager
        async def connection(self):
            yield f.db.first.raw

    monkeypatch.setattr(db_session, "get_pool", lambda: Pool())
    if kind == "zalo_media":
        guest = tmp_path / "guest"
        (guest / "workspace").mkdir(parents=True)
        (guest / "workspace/report.pdf").write_bytes(b"private document")
        monkeypatch.setattr(channel_media.agent_manager, "_agent_dir", lambda _: guest)
        monkeypatch.setattr(
            channel_media, "get_storage_backend", lambda: LocalStorageBackend(str(tmp_path / "storage"))
        )
    async with transaction(f.db.first):
        owner, channel, conversation = await _connect(f, kind)
        await f.db.first.execute(
            "UPDATE chat_sessions SET source_channel=%(channel)s,external_conv_id=%(conversation)s WHERE id=%(id)s",
            {"channel": channel, "conversation": conversation, "id": f.db.session_id},
        )
        message_id = uuid4()
        await f.db.first.execute(
            "INSERT INTO gateway_messages(id,agent_id,content,status,result) "
            "VALUES(%(id)s,%(agent)s,'request','completed',%(result)s)",
            {"id": message_id, "agent": f.db.agent.id, "result": REPLIES[kind]},
        )
        intent = await dao.create_intent(
            message_id=message_id, destination_kind="im", destination_id=f.db.session_id, tenant_id=f.tenant_id
        )
    assert intent is not None
    return Lane(kind, f, owner, Clock(datetime.now(UTC) + timedelta(seconds=2)), intent)
