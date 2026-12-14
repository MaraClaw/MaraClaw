from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from itertools import product
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.channels import ChannelType
from app.core.json_types import JsonObject, JsonValue
from app.core.stored_credentials import CredentialContext, StoredCredentialError, open_credential
from app.dao.channel_config_dao import channel_config_dao
from app.db.connection import DbConnection
from app.records.channel_authority import ChannelStreamAuthority, LoadedChannelStream
from app.records.channel_config import ChannelConfigRecord
from app.services.channels import stream_reconcile
from app.services.channels.stream_reconcile import StreamReconciler
from app.services.channels.stream_source import (
    StreamSource,
    check_stream_source,
    desired_stream_source,
    stream_marker,
    stream_source,
)
from stream_source_fixtures import authority_of, configured_rows
from test_openclaw_update_postgres import agent, db, member, tenant

__all__ = ["db"]


def row(
    provider: ChannelType = ChannelType.FEISHU,
    *,
    configured: bool = True,
    extra: JsonObject | None = None,
    credential: str = "secret",
) -> ChannelConfigRecord:
    mode = "gateway" if provider == ChannelType.DISCORD else "websocket"
    return ChannelConfigRecord(
        id=uuid4(),
        agent_id=uuid4(),
        channel_type=provider,
        app_id="app",
        app_secret=credential,
        is_configured=configured,
        extra_config={"connection_mode": mode, "bot_id": "bot", "bot_secret": credential} if extra is None else extra,
    )


@pytest.mark.parametrize("provider", [ChannelType.FEISHU, ChannelType.DINGTALK, ChannelType.WECOM, ChannelType.DISCORD])
def test_a_configured_stream_row_desires_its_own_source_and_passes_the_check(provider: ChannelType) -> None:
    config = row(provider)
    source = desired_stream_source(config)
    assert source == stream_source(config)
    assert source is not None
    assert check_stream_source(config, source) is config


@pytest.mark.parametrize(
    "config",
    [
        row(configured=False),
        row(extra={"connection_mode": "webhook"}),
        row(ChannelType.DINGTALK, extra={"connection_mode": "webhook"}),
        row(ChannelType.DISCORD, extra={"connection_mode": "webhook"}),
        row(credential=""),
        row(ChannelType.WECOM, extra={"connection_mode": "websocket", "bot_id": "bot"}),
        row(ChannelType.SLACK),
    ],
    ids=[
        "unconfigured",
        "feishu-webhook",
        "dingtalk-webhook",
        "discord-webhook",
        "no-secret",
        "no-bot-secret",
        "slack",
    ],
)
def test_a_row_without_a_stream_desires_nothing_and_its_source_fails_the_check(config: ChannelConfigRecord) -> None:
    # Given a row that asks for no stream; When the predicate reads it; Then it never raises and says None.
    assert desired_stream_source(config) is None
    # And the authority check agrees: a source built from the same row is refused.
    claimed = StreamSource(config.id, config.agent_id, config.channel_type, "websocket", config.app_id, "digest")
    with pytest.raises(HTTPException) as refused:
        _ = check_stream_source(config, claimed)
    assert refused.value.status_code == 403


class Streams:
    """A manager double that keeps the live source of every client it started."""

    def __init__(self, failing: set[UUID] | None = None) -> None:
        self.live: dict[UUID, StreamSource] = {}
        self.failing: set[UUID] = failing or set()
        self.starts: list[UUID] = []
        self.stops: list[UUID] = []

    def live_source(self, agent_id: UUID, /) -> StreamSource | None:
        return self.live.get(agent_id)

    def tracked_agents(self) -> Iterable[UUID]:
        return set(self.live)

    async def ensure_source(self, config: ChannelConfigRecord, source: StreamSource, /) -> None:
        self.starts.append(config.agent_id)
        if config.agent_id in self.failing:
            raise RuntimeError("provider refused the connection")
        self.live[config.agent_id] = source

    async def stop_client(self, agent_id: UUID, /) -> None:
        self.stops.append(agent_id)
        _ = self.live.pop(agent_id, None)


async def test_one_agents_failing_start_backs_off_while_the_pass_and_other_agents_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given two configured agents, one of whose starts keeps failing.
    now = 0.0
    broken, healthy = row(), row()
    streams = Streams(failing={broken.agent_id})
    reconciler = StreamReconciler(ChannelType.FEISHU, "[test]", clock=lambda: now)
    configured = configured_rows(monkeypatch, [broken, healthy])
    # When the first pass runs.
    results = await reconciler.reconcile(streams)
    # Then the pass reports each row, and the healthy agent started despite the failure before it.
    assert [(result.agent_id, result.current) for result in results] == [
        (broken.agent_id, False),
        (healthy.agent_id, True),
    ]
    assert streams.starts == [broken.agent_id, healthy.agent_id]
    assert streams.live == {healthy.agent_id: stream_source(healthy)}
    assert configured.loads == [[broken.id, healthy.id]]
    # When later passes come sooner than the broken agent's backoff.
    now = stream_reconcile.RETRY_BASE_SECONDS - 1
    _ = await reconciler.reconcile(streams)
    # Then neither agent is touched and no row is loaded: one waits out its backoff, the other is unchanged.
    assert streams.starts == [broken.agent_id, healthy.agent_id]
    assert len(configured.loads) == 1
    # When its backoff elapses, it is loaded and retried once and the next delay doubles.
    now = stream_reconcile.RETRY_BASE_SECONDS
    _ = await reconciler.reconcile(streams)
    assert streams.starts.count(broken.agent_id) == 2
    assert configured.loads[1:] == [[broken.id]]
    now += 2 * stream_reconcile.RETRY_BASE_SECONDS - 1
    _ = await reconciler.reconcile(streams)
    assert streams.starts.count(broken.agent_id) == 2
    assert len(configured.loads) == 2
    now += 1
    _ = await reconciler.reconcile(streams)
    assert streams.starts.count(broken.agent_id) == 3
    assert streams.starts.count(healthy.agent_id) == 1
    assert configured.loads[2:] == [[broken.id]]


async def test_a_changed_or_revoked_row_is_applied_at_once_even_while_backing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given an agent whose start just failed and is backing off.
    config = row()
    streams = Streams(failing={config.agent_id})
    reconciler = StreamReconciler(ChannelType.FEISHU, "[test]", clock=lambda: 0.0)
    configured = configured_rows(monkeypatch, [config])
    _ = await reconciler.reconcile(streams)
    # When its credentials change, the next pass tries the new source without waiting.
    streams.failing.clear()
    config.app_secret = "rotated"
    _ = await reconciler.reconcile(streams)
    assert streams.live == {config.agent_id: stream_source(config)}
    # When the row is revoked, the next pass stops the client and forgets the agent.
    configured.rows.clear()
    _ = await reconciler.reconcile(streams)
    assert streams.stops == [config.agent_id]
    assert streams.live == {}
    _ = await reconciler.reconcile(streams)
    assert streams.stops == [config.agent_id]


async def test_a_failed_projection_fails_the_pass_without_touching_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    streams = Streams()
    streams.live[uuid4()] = stream_source(row())
    reconciler = StreamReconciler(ChannelType.FEISHU, "[test]")
    monkeypatch.setattr(
        channel_config_dao, "list_configured_authority", AsyncMock(side_effect=OSError("database unavailable"))
    )
    with pytest.raises(OSError, match="database unavailable"):
        _ = await reconciler.reconcile(streams)
    assert streams.stops == []
    assert len(streams.live) == 1


@pytest.mark.parametrize("failure", [OSError("database unavailable"), StoredCredentialError()], ids=["io", "corrupt"])
async def test_a_failed_full_load_fails_the_pass_before_any_client_action(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    # Given a running client, another tracked client whose row is gone, and a row whose stored secret then changed.
    config = row()
    streams = Streams()
    _ = configured_rows(monkeypatch, [config])
    reconciler = StreamReconciler(ChannelType.FEISHU, "[test]")
    _ = await reconciler.reconcile(streams)
    orphan = uuid4()
    streams.live[orphan] = stream_source(row())
    config.app_secret = "rotated"
    load = AsyncMock(side_effect=failure)
    monkeypatch.setattr(channel_config_dao, "load_stream_rows", load)
    # When the pass must open that row and cannot, Then it fails before it stops the orphan or restarts anything.
    with pytest.raises(type(failure)):
        _ = await reconciler.reconcile(streams)
    load.assert_awaited_once_with([config.id], ChannelType.FEISHU, ANY)
    assert streams.stops == []
    assert streams.starts == [config.agent_id]
    assert orphan in streams.live


class Fleet:
    """Sealed Feishu rows on real PostgreSQL, one agent each, with a count of every credential the DAO opens."""

    def __init__(self, db: DbConnection, company: UUID, owner: UUID, opens: list[CredentialContext]) -> None:
        self.db: DbConnection = db
        self.company: UUID = company
        self.owner: UUID = owner
        self.opens: list[CredentialContext] = opens

    async def add(self, *, mode: str = "websocket", credential: str = "secret") -> ChannelConfigRecord:
        agent_id = await agent(self.db, self.company, self.owner)
        config = await channel_config_dao.create(
            obj_in={
                "agent_id": agent_id,
                "channel_type": ChannelType.FEISHU,
                "app_id": f"app-{agent_id.hex[:8]}",
                "app_secret": credential,
                "is_configured": True,
                "extra_config": {"connection_mode": mode},
            }
        )
        self.opens.clear()
        return config

    async def stored_secret(self, config: ChannelConfigRecord) -> str:
        return str(
            await self.db.fetchval("SELECT app_secret FROM channel_configs WHERE id = %(id)s", {"id": config.id})
        )

    async def corrupt(self, config: ChannelConfigRecord, donor: ChannelConfigRecord) -> None:
        """Substitute another row's sealed secret, which fails authentication for this row."""
        await self.db.execute(
            "UPDATE channel_configs SET app_secret = (SELECT app_secret FROM channel_configs WHERE id = %(donor)s) "
            "WHERE id = %(id)s",
            {"id": config.id, "donor": donor.id},
        )


@pytest.fixture
async def fleet(db: DbConnection, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    opens: list[CredentialContext] = []

    def counting(value: str, context: CredentialContext) -> str:
        opens.append(context)
        return open_credential(value, context)

    monkeypatch.setattr("app.dao.channel_credentials.open_credential", counting)
    company = await tenant(db)
    return Fleet(db, company, await member(db, company), opens)


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[list[UUID]]:
    """The ids of every full load a pass asked for."""
    recorded: list[list[UUID]] = []
    load = channel_config_dao.load_stream_rows

    async def counting(
        ids: Sequence[UUID], channel_type: ChannelType, wanted: Callable[[ChannelStreamAuthority], bool]
    ) -> list[LoadedChannelStream]:
        recorded.append(list(ids))
        return await load(ids, channel_type, wanted)

    monkeypatch.setattr(channel_config_dao, "load_stream_rows", counting)
    return recorded


async def test_a_second_pass_over_healthy_unchanged_stream_rows_opens_no_credentials(
    fleet: Fleet, loads: list[list[UUID]]
) -> None:
    # Given two websocket rows and a webhook row, all sealed on real PostgreSQL.
    first, second = await fleet.add(), await fleet.add()
    _ = await fleet.add(mode="webhook")
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    # When the first pass starts both clients.
    _ = await reconciler.reconcile(streams)
    # Then only the two stream rows were opened, once each, in one batch; the webhook row never was.
    assert len(fleet.opens) == 2
    assert [set(ids) for ids in loads] == [{first.id, second.id}]
    assert sorted(streams.starts) == sorted([first.agent_id, second.agent_id])
    # When later passes find everything unchanged.
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    _ = await reconciler.reconcile(streams)
    # Then they open no credential, load no row and touch no client.
    assert fleet.opens == []
    assert len(loads) == 1
    assert len(streams.starts) == 2
    assert streams.stops == []


async def test_resaving_the_same_secret_rechecks_once_and_keeps_the_running_client(fleet: Fleet) -> None:
    # Given a running client whose secret is then saved again: a fresh nonce changes the stored bytes only.
    row = await fleet.add(credential="same")
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    _ = await reconciler.reconcile(streams)
    running = streams.live[row.agent_id]
    sealed = await fleet.stored_secret(row)
    _ = await channel_config_dao.update(db_obj=row, obj_in={"app_secret": "same"})
    assert await fleet.stored_secret(row) != sealed
    # When the next pass runs, Then it opens the row once, finds the same source and keeps the client.
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    assert len(fleet.opens) == 1
    assert streams.starts == [row.agent_id]
    assert streams.stops == []
    assert streams.live[row.agent_id] is running
    # And the pass after that is free again.
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    assert fleet.opens == []


async def test_a_rotation_between_the_projection_and_the_full_load_starts_the_rotated_source(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a row that is rotated after the pass read its projection and before the pass loads it.
    row = await fleet.add(credential="before")
    rotated: list[ChannelConfigRecord] = []
    load = channel_config_dao.load_stream_rows

    async def rotate_then_load(
        ids: Sequence[UUID], channel_type: ChannelType, wanted: Callable[[ChannelStreamAuthority], bool]
    ) -> list[LoadedChannelStream]:
        if not rotated:
            rotated.append(await channel_config_dao.update(db_obj=row, obj_in={"app_secret": "after"}))
        return await load(ids, channel_type, wanted)

    monkeypatch.setattr(channel_config_dao, "load_stream_rows", rotate_then_load)
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    # When the pass runs, Then the full load went through the seam and the client holds the rotated source.
    _ = await reconciler.reconcile(streams)
    assert len(rotated) == 1
    assert streams.live == {row.agent_id: stream_source(rotated[0])}
    # And the load that saw the rotation is what the next passes remember: they open nothing and keep the client.
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    _ = await reconciler.reconcile(streams)
    assert fleet.opens == []
    assert streams.starts == [row.agent_id]
    assert streams.stops == []


async def test_an_unrelated_edit_opens_no_credentials(fleet: Fleet) -> None:
    # Given a running client.
    row = await fleet.add()
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    _ = await reconciler.reconcile(streams)
    # When the row's callback secrets, free-form options and health change.
    row = await channel_config_dao.update(db_obj=row, obj_in={"verification_token": "token", "encrypt_key": "key"})
    row = await channel_config_dao.update(
        db_obj=row, obj_in={"extra_config": {"connection_mode": "websocket", "label": "renamed"}}
    )
    await channel_config_dao.set_connected(row.id, connected=True)
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    # Then the next pass opens nothing and leaves the client alone.
    assert fleet.opens == []
    assert streams.starts == [row.agent_id]
    assert streams.stops == []


async def test_a_mode_switch_stops_the_client_without_opening_and_switching_back_loads_the_row_once(
    fleet: Fleet,
) -> None:
    # Given a running client and a bystander.
    row, bystander = await fleet.add(), await fleet.add()
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    _ = await reconciler.reconcile(streams)
    # When the row switches to webhook mode.
    row = await channel_config_dao.update(db_obj=row, obj_in={"extra_config": {"connection_mode": "webhook"}})
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    # Then its client stops, nothing was opened, and the bystander kept running.
    assert fleet.opens == []
    assert streams.stops == [row.agent_id]
    assert set(streams.live) == {bystander.agent_id}
    # When it switches back, Then exactly that row is opened and its client starts again.
    row = await channel_config_dao.update(db_obj=row, obj_in={"extra_config": {"connection_mode": "websocket"}})
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    assert len(fleet.opens) == 1
    assert streams.starts.count(row.agent_id) == 2
    assert set(streams.live) == {row.agent_id, bystander.agent_id}


async def test_a_deleted_row_stops_its_client_and_leaves_the_observed_state(fleet: Fleet) -> None:
    # Given two running clients.
    row, bystander = await fleet.add(), await fleet.add()
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    _ = await reconciler.reconcile(streams)
    # When one row is deleted, Then the next pass stops only that client without opening anything.
    assert await channel_config_dao.delete(record_id=row.id) is not None
    fleet.opens.clear()
    _ = await reconciler.reconcile(streams)
    assert fleet.opens == []
    assert streams.stops == [row.agent_id]
    assert set(streams.live) == {bystander.agent_id}
    # And the reconciler no longer remembers it.
    assert set(reconciler._observed) == {bystander.agent_id}


async def test_corrupt_credentials_fail_the_pass_before_any_client_is_touched(fleet: Fleet) -> None:
    # Given one healthy running client, a webhook row and a second stream row.
    healthy, victim = await fleet.add(), await fleet.add()
    webhook = await fleet.add(mode="webhook")
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    _ = await reconciler.reconcile(streams)
    # When the webhook row is corrupted, Then the pass still succeeds: a webhook row is never opened.
    await fleet.corrupt(webhook, donor=healthy)
    _ = await reconciler.reconcile(streams)
    # When a running stream row is corrupted, Then its full load fails the pass and no client is touched.
    await fleet.corrupt(victim, donor=healthy)
    with pytest.raises(StoredCredentialError):
        _ = await reconciler.reconcile(streams)
    assert streams.stops == []
    assert len(streams.live) == 2
    # And a cold reconciler over the same rows fails the same way before it starts anything.
    cold = Streams()
    with pytest.raises(StoredCredentialError):
        _ = await StreamReconciler(ChannelType.FEISHU, "[test]").reconcile(cold)
    assert cold.starts == []
    assert cold.stops == []


async def test_a_mode_flipped_away_and_back_around_the_full_load_is_not_missed(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a row that is switched to webhook mode after the pass read its projection and before it loads the row.
    row = await fleet.add()
    flipped: list[ChannelConfigRecord] = []
    load = channel_config_dao.load_stream_rows

    async def flip_then_load(
        ids: Sequence[UUID], channel_type: ChannelType, wanted: Callable[[ChannelStreamAuthority], bool]
    ) -> list[LoadedChannelStream]:
        if not flipped:
            flipped.append(
                await channel_config_dao.update(db_obj=row, obj_in={"extra_config": {"connection_mode": "webhook"}})
            )
            fleet.opens.clear()
        return await load(ids, channel_type, wanted)

    monkeypatch.setattr(channel_config_dao, "load_stream_rows", flip_then_load)
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    # When the pass runs, Then it saw the webhook row, opened none of it and started nothing.
    _ = await reconciler.reconcile(streams)
    assert len(flipped) == 1
    assert fleet.opens == []
    assert streams.starts == []
    # When the row is switched back to the very bytes the projection had read, Then the next pass starts its client.
    _ = await channel_config_dao.update(db_obj=flipped[0], obj_in={"extra_config": {"connection_mode": "websocket"}})
    _ = await reconciler.reconcile(streams)
    assert streams.starts == [row.agent_id]


def edit_after_projection(
    monkeypatch: pytest.MonkeyPatch, edit: Callable[[], Awaitable[ChannelConfigRecord]]
) -> list[ChannelConfigRecord]:
    """Run ``edit`` once, right after the first pass read its projection and before it loads anything."""
    edited: list[ChannelConfigRecord] = []
    project = channel_config_dao.list_configured_authority

    async def project_then_edit(channel_type: ChannelType) -> Sequence[ChannelStreamAuthority]:
        projected = await project(channel_type)
        if not edited:
            edited.append(await edit())
        return projected

    monkeypatch.setattr(channel_config_dao, "list_configured_authority", project_then_edit)
    return edited


@pytest.mark.parametrize("corrupt", [False, True], ids=["intact", "corrupt"])
async def test_a_row_switched_to_webhook_between_the_projection_and_the_load_is_not_opened(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, corrupt: bool
) -> None:
    # Given a stream row that is switched to webhook mode, and corrupted or not, after the pass read its projection.
    row, donor = await fleet.add(), await fleet.add(mode="webhook")

    async def switch() -> ChannelConfigRecord:
        switched = await channel_config_dao.update(db_obj=row, obj_in={"extra_config": {"connection_mode": "webhook"}})
        if corrupt:
            await fleet.corrupt(row, donor=donor)
        fleet.opens.clear()
        return switched

    edited = edit_after_projection(monkeypatch, switch)
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    # When the pass loads its rows, Then it opened no credential, so a corrupt one cannot fail it, and started nothing.
    _ = await reconciler.reconcile(streams)
    assert len(edited) == 1
    assert fleet.opens == []
    assert streams.starts == []


async def test_a_row_disabled_between_the_projection_and_the_load_starts_once_it_is_enabled_again(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a stream row that is disabled after the pass read its projection and before it loads the row.
    row = await fleet.add()
    edited = edit_after_projection(
        monkeypatch, lambda: channel_config_dao.update(db_obj=row, obj_in={"is_configured": False})
    )
    streams, reconciler = Streams(), StreamReconciler(ChannelType.FEISHU, "[test]")
    # When the pass runs, Then it started nothing.
    _ = await reconciler.reconcile(streams)
    assert len(edited) == 1
    assert streams.starts == []
    # When the row is enabled again with the very authority the projection had read, Then the next pass starts it.
    _ = await channel_config_dao.update(db_obj=edited[0], obj_in={"is_configured": True})
    _ = await reconciler.reconcile(streams)
    assert streams.starts == [row.agent_id]


PROVIDERS = [ChannelType.FEISHU, ChannelType.DINGTALK, ChannelType.WECOM, ChannelType.DISCORD]


def with_extra(config: ChannelConfigRecord, **extra: JsonValue) -> ChannelConfigRecord:
    return replace(config, extra_config={**config.extra_config, **extra})


def variants(config: ChannelConfigRecord) -> tuple[dict[str, ChannelConfigRecord], dict[str, ChannelConfigRecord]]:
    """Edits of a stream row that change the source it desires, and edits that leave it alone."""
    changing = {
        "row": replace(config, id=uuid4()),
        "agent": replace(config, agent_id=uuid4()),
        "account": replace(config, app_id="other-app"),
    }
    ignored = {
        "encrypt key": replace(config, encrypt_key="key"),
        "callback token": replace(config, verification_token="token"),
        "health": replace(config, is_connected=not config.is_connected),
        "validation": replace(config, last_tested_at=datetime.now(UTC)),
        "unrelated option": with_extra(config, label="renamed"),
    }
    if config.channel_type == ChannelType.WECOM:
        changing |= {
            "bot id": with_extra(config, bot_id="other-bot"),
            "bot secret": with_extra(config, bot_secret="other"),
        }
        ignored |= {"app secret": replace(config, app_secret="other")}
    else:
        changing |= {"app secret": replace(config, app_secret="other")}
        ignored |= {
            "bot id": with_extra(config, bot_id="other-bot"),
            "bot secret": with_extra(config, bot_secret="other"),
        }
    return changing, ignored


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_marker_changes_with_each_input_of_the_source_and_with_nothing_else(provider: ChannelType) -> None:
    base = row(provider)
    marker = stream_marker(authority_of(base))
    assert marker is not None
    changing, ignored = variants(base)
    for name, edited in changing.items():
        assert stream_source(edited) != stream_source(base), name
        assert stream_marker(authority_of(edited)) != marker, name
    for name, edited in ignored.items():
        assert stream_source(edited) == stream_source(base), name
        assert stream_marker(authority_of(edited)) == marker, name


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_mode_that_asks_for_no_stream_has_no_marker_and_the_defaults_agree_with_the_source(
    provider: ChannelType,
) -> None:
    base = row(provider)
    webhook = with_extra(base, connection_mode="webhook")
    assert stream_marker(authority_of(webhook)) is None
    assert desired_stream_source(webhook) is None
    # A missing or non-string mode falls back to the provider's default on both sides.
    for extra in (
        {"bot_id": "bot", "bot_secret": "secret"},
        {"connection_mode": True, "bot_id": "bot", "bot_secret": "secret"},
    ):
        defaulted = replace(base, extra_config=extra)
        assert (stream_marker(authority_of(defaulted)) is not None) == (desired_stream_source(defaulted) is not None)


def test_equal_markers_never_stand_for_different_sources_even_when_a_stored_credential_is_not_a_string() -> None:
    odd: list[JsonValue] = [5, 6, True, "x", "", None, ["x"]]
    base = row(ChannelType.WECOM)
    pairs = [
        (with_extra(base, bot_secret=left), with_extra(base, bot_secret=right)) for left, right in product(odd, odd)
    ]
    for left, right in pairs:
        if stream_marker(authority_of(left)) == stream_marker(authority_of(right)):
            assert stream_source(left) == stream_source(right)
