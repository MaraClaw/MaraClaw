"""The subscription renewal pass: which rows are due, how a refresh ends, the block flag with its one alert, and the
reconcile of a company's guests (no database, no network)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.notification_kinds import NotificationKind
from app.db.errors import DbError
from app.records.llm import LLMModelRecord, SubscriptionRenewalCandidate
from app.records.user import UserRecord
from app.services import chatgpt_subscription, grok_subscription, subscription_renewal as renewal
from app.services.openclaw_login_import import LoginImportWave
from app.services.subscription_boundaries import SubscriptionRefreshError
from subscription_renewal_fakes import (
    NOW,
    TENANT,
    FakeRedis,
    RecordingLogger,
    RecordingProgress,
    candidate,
    redis,
)

__all__ = ["redis"]

type Effect = Exception | None


def row_for(
    remaining: float | None, age: float | None, *, has_refresh_token: bool = True
) -> SubscriptionRenewalCandidate:
    """A row that expires in ``remaining`` seconds and was persisted ``age`` seconds ago (None: unknown)."""
    return candidate(
        token_expires_at=None if remaining is None else NOW + timedelta(seconds=remaining),
        updated_at=None if age is None else NOW - timedelta(seconds=age),
        has_refresh_token=has_refresh_token,
    )


@pytest.mark.parametrize(
    ("remaining", "age", "expected"),
    [
        pytest.param(7200, 14400, False, id="far-from-expiry"),
        pytest.param(3000, 18600, True, id="inside-the-window"),
        pytest.param(3600, 18000, True, id="window-edge"),
        pytest.param(-60, 21660, True, id="already-expired"),
        pytest.param(2000, 5200, False, id="quarter-lifetime-clamp-outside"),
        pytest.param(1800, 5400, True, id="quarter-lifetime-clamp-edge"),
        pytest.param(700, 500, False, id="ten-minute-floor-outside"),
        pytest.param(600, 600, True, id="ten-minute-floor-edge"),
        pytest.param(3000, None, True, id="unknown-lifetime-uses-the-setting-inside"),
        pytest.param(4000, None, False, id="unknown-lifetime-uses-the-setting-outside"),
        pytest.param(600, 100, False, id="persisted-moments-ago-waits"),
        pytest.param(301, 100, False, id="persisted-moments-ago-waits-until-five-minutes-remain"),
        pytest.param(300, 100, True, id="persisted-moments-ago-but-imminent"),
        pytest.param(500, 299, False, id="age-just-under-five-minutes-waits"),
        pytest.param(500, 300, True, id="age-of-five-minutes-no-longer-waits"),
    ],
)
def test_a_row_is_due_inside_its_clamped_renew_ahead_window(
    remaining: float, age: float | None, expected: bool
) -> None:
    # Given a Grok window of one hour and a row with the given remaining life and age.
    row = row_for(remaining, age)

    # Then it is due exactly when the rule says.
    assert renewal.renewal_due(row, now=NOW, ahead_seconds=3600.0, lifetime=renewal.observed_lifetime(row)) is expected


@pytest.mark.parametrize(("has_refresh_token", "expected"), [(True, True), (False, False)])
def test_a_row_without_an_expiry_is_due_only_when_it_has_a_refresh_token(
    has_refresh_token: bool, expected: bool
) -> None:
    # Given a row whose expiry was never recorded.
    row = row_for(None, None, has_refresh_token=has_refresh_token)

    # Then it is renewed only if something can renew it.
    assert renewal.renewal_due(row, now=NOW, ahead_seconds=3600.0, lifetime=renewal.observed_lifetime(row)) is expected


@pytest.mark.parametrize(("remaining", "expected"), [(1800, True), (5400, False)])
def test_naive_datetimes_are_read_as_utc(remaining: float, expected: bool) -> None:
    # Given the same row as naive timestamps.
    aware = row_for(remaining, 18000)
    assert aware.token_expires_at is not None
    assert aware.updated_at is not None
    naive = replace(
        aware,
        token_expires_at=aware.token_expires_at.replace(tzinfo=None),
        updated_at=aware.updated_at.replace(tzinfo=None),
    )

    # Then it is judged as the aware row is.
    assert (
        renewal.renewal_due(naive, now=NOW, ahead_seconds=3600.0, lifetime=renewal.observed_lifetime(naive)) is expected
    )


def test_the_observed_lifetime_is_the_span_of_the_last_persisted_token_or_unknown() -> None:
    # Then it is the span between the last persist and the expiry; unknown without a persist time or when the
    # persist is not before the expiry.
    assert renewal.observed_lifetime(row_for(1800, 5400)) == 7200
    assert renewal.observed_lifetime(row_for(1800, None)) is None
    assert renewal.observed_lifetime(row_for(None, 5400)) is None
    assert renewal.observed_lifetime(row_for(-60, -60)) is None
    assert renewal.observed_lifetime(row_for(-60, -120)) is None


def admin() -> UserRecord:
    return UserRecord(id=uuid4(), role=UserRole.ORG_ADMIN, tenant_id=TENANT)


class World:
    """The database, the providers, the notifications and the guests behind one pass, as fakes."""

    def __init__(self) -> None:
        self.rows: list[SubscriptionRenewalCandidate] = []
        self.models: dict[UUID, LLMModelRecord] = {}
        self.advanced: dict[UUID, datetime] = {}
        self.refreshed: list[tuple[str, UUID]] = []
        self.effects: dict[UUID, list[Effect]] = {}
        self.admins: list[UserRecord] = [admin(), admin()]
        self.admin_lookup_errors: list[Exception] = []
        self.notifications: list[tuple[UUID, dict[str, object]]] = []
        self.failing_admins: set[UUID] = set()
        self.pushes: list[UUID] = []
        self.push_waits: list[bool] = []
        self.push_depths: list[int] = []
        self.waves: list[LoginImportWave | Exception | None] = []
        self.memory: renewal.RenewalMemory = renewal.RenewalMemory()
        self.progress: RecordingProgress = RecordingProgress()
        self.logger: RecordingLogger = RecordingLogger()

    def add(self, **changes: object) -> SubscriptionRenewalCandidate:
        row = candidate(**changes)
        self.rows.append(row)
        self.models[row.id] = LLMModelRecord(
            id=row.id,
            provider="grok",
            model="grok-4.7",
            api_key_encrypted="enc-access",
            label=row.label,
            tenant_id=row.tenant_id,
            auth_kind=row.auth_kind,
            refresh_token_encrypted="enc-refresh",
            token_expires_at=row.token_expires_at,
            updated_at=row.updated_at,
        )
        return row

    async def run(self, now: datetime = NOW) -> renewal.RenewalPass:
        return await renewal.run_renewal_pass(self.memory, clock=lambda: now)

    def refresher(self, provider: str) -> Callable[..., object]:
        async def refresh(model: LLMModelRecord, *, actor: UserRecord | None = None) -> LLMModelRecord:
            assert actor is None
            self.refreshed.append((provider, model.id))
            queue = self.effects.get(model.id, [])
            effect = queue.pop(0) if queue else None
            if effect is not None:
                raise effect
            return model

        return refresh

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def list_candidates() -> list[SubscriptionRenewalCandidate]:
            return list(self.rows)

        async def get(row_id: UUID) -> LLMModelRecord | None:
            return self.models.get(row_id)

        async def get_metadata(row_id: UUID) -> LLMModelRecord | None:
            model = self.models.get(row_id)
            if model is None or row_id not in self.advanced:
                return model
            return replace(model, token_expires_at=self.advanced[row_id])

        async def access_marker(row_id: UUID) -> str | None:
            return next((row.access_marker for row in self.rows if row.id == row_id), None)

        async def active_admins(_tenant_id: UUID) -> list[UserRecord]:
            if self.admin_lookup_errors:
                raise self.admin_lookup_errors.pop(0)
            return list(self.admins)

        async def notify(user_id: UUID, **fields: object) -> None:
            if user_id in self.failing_admins:
                raise RuntimeError("smtp-SECRET")
            self.notifications.append((user_id, fields))

        async def push(tenant_id: UUID, *, wait_for_busy: bool = True) -> LoginImportWave | None:
            self.pushes.append(tenant_id)
            self.push_waits.append(wait_for_busy)
            self.push_depths.append(self.progress.depth)
            answer = self.waves.pop(0) if self.waves else None
            if isinstance(answer, Exception):
                raise answer
            return answer

        dao = SimpleNamespace(
            list_subscription_renewal_candidates=list_candidates,
            get=get,
            get_metadata=get_metadata,
            access_marker=access_marker,
        )
        monkeypatch.setattr(renewal, "llm_model_dao", dao)
        monkeypatch.setattr(grok_subscription, "refresh_subscription_model", self.refresher("grok"))
        monkeypatch.setattr(chatgpt_subscription, "refresh_subscription_model", self.refresher("chatgpt"))
        monkeypatch.setattr(renewal, "active_org_admins", active_admins)
        monkeypatch.setattr(renewal, "send_notification", notify)
        monkeypatch.setattr(renewal, "push_company_models_to_guests", push)
        monkeypatch.setattr(renewal, "loop_progress", lambda: self.progress)
        monkeypatch.setattr(renewal, "logger", self.logger)


@pytest.fixture(autouse=True)
def pinned_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "GROK_SUBSCRIPTION_RENEW_AHEAD_SECONDS", 3600)
    monkeypatch.setattr(settings, "CHATGPT_SUBSCRIPTION_RENEW_AHEAD_SECONDS", 86400)
    monkeypatch.setattr(settings, "SUBSCRIPTION_RENEWAL_BLOCK_SECONDS", 43200)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, redis: FakeRedis) -> World:
    fake = World()
    fake.install(monkeypatch)
    return fake


def not_due(**changes: object) -> dict[str, object]:
    """Fields of a row that expires in ten hours, 12 hours after it was persisted: far outside its window."""
    return {
        "token_expires_at": NOW + timedelta(hours=10),
        "updated_at": NOW - timedelta(hours=2),
        **changes,
    }


async def test_a_due_row_is_refreshed_and_a_row_far_from_expiry_is_left_alone(world: World, redis: FakeRedis) -> None:
    # Given one row inside its window and one far from expiry.
    due = world.add()
    _ = world.add(**not_due())

    # When the pass runs.
    result = await world.run()

    # Then only the due row is refreshed, and nothing touches Redis for the other.
    assert world.refreshed == [("grok", due.id)]
    assert result == renewal.RenewalPass(renewed=1, reconciled=1)
    assert redis.commands == ["get"]
    assert world.notifications == []


async def test_each_provider_renews_through_its_own_refresh_and_its_own_window(world: World) -> None:
    # Given a Grok and a ChatGPT row that both expire in 20 hours (a ten-day token last persisted 4 days ago).
    kwargs = {"token_expires_at": NOW + timedelta(hours=20), "updated_at": NOW - timedelta(days=9)}
    _ = world.add(label="Grok", **kwargs)
    gpt = world.add(label="ChatGPT", auth_kind="chatgpt_subscription", **kwargs)

    # When the pass runs.
    result = await world.run()

    # Then only the ChatGPT row (a one-day window) is due, and it goes to the ChatGPT refresh.
    assert world.refreshed == [("chatgpt", gpt.id)]
    assert result.renewed == 1


async def test_a_row_disabled_after_the_listing_is_never_renewed(world: World) -> None:
    # Given a due row that an admin disabled after the candidates were read.
    row = world.add()
    world.models[row.id] = replace(world.models[row.id], enabled=False)

    # When the pass runs.
    result = await world.run()

    # Then no provider is called.
    assert world.refreshed == []
    assert result.renewed == 0
    assert result.failed == 0


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(HTTPException(409, "Model changed during subscription request; retry"), id="model-changed"),
        pytest.param(SubscriptionRefreshError("idp-detail-SECRET", terminal=False), id="transient-refresh-error"),
        pytest.param(httpx.ConnectError("net-SECRET"), id="network"),
    ],
)
async def test_a_transient_failure_is_retried_next_pass_without_an_alert_or_a_flag(
    world: World, redis: FakeRedis, failure: Exception
) -> None:
    # Given a due row whose first refresh fails for a reason retrying can fix.
    row = world.add()
    world.effects[row.id] = [failure]

    # When two passes run.
    first = await world.run()
    second = await world.run()

    # Then the first only counts a failure (logged with the row and the exception type, never the detail), the second
    # renews, and no admin was told and no flag was set.
    assert first == renewal.RenewalPass(failed=1, reconciled=1)
    assert second.renewed == 1
    assert world.refreshed == [("grok", row.id)] * 2
    assert world.notifications == []
    assert redis.values == {}
    text = world.logger.text()
    assert str(row.id) in text
    assert type(failure).__name__ in text
    assert "SECRET" not in text


async def test_a_lost_race_counts_as_renewed_when_the_expiry_advanced(world: World, redis: FakeRedis) -> None:
    # Given a refresh that lost the race for the row, which another caller has since renewed.
    row = world.add()
    world.effects[row.id] = [HTTPException(409, "Model changed during subscription request; retry")]
    world.advanced[row.id] = NOW + timedelta(hours=6)

    # When the pass runs.
    result = await world.run()

    # Then it is renewed, not failed, and nothing is blocked.
    assert (result.renewed, result.failed, result.blocked) == (1, 0, 0)
    assert redis.values == {}


async def test_a_terminal_failure_blocks_the_row_and_alerts_each_org_admin_once(world: World, redis: FakeRedis) -> None:
    # Given a due row the provider refuses to renew for good.
    row = world.add()
    world.effects[row.id] = [SubscriptionRefreshError("idp-detail-SECRET", terminal=True)]

    # When the pass runs twice.
    first = await world.run()
    second = await world.run()

    # Then the flag holds the access-token marker for the configured period, each admin got exactly one alert, and the
    # second pass made no provider call and sent nothing.
    assert redis.values == {renewal.block_key(row.id): "marker-1"}
    assert redis.options[renewal.block_key(row.id)] == {"ex": 43200, "px": None}
    assert sorted(user_id for user_id, _fields in world.notifications) == sorted(a.id for a in world.admins)
    assert world.refreshed == [("grok", row.id)]
    assert (first.blocked, second.blocked) == (1, 1)
    assert "SECRET" not in world.logger.text()


async def test_the_alert_says_what_to_do_without_any_secret_or_provider_detail(world: World) -> None:
    # Given a blocked row with a long label that expires at a known moment.
    row = world.add(label="L" * 300, access_marker="marker-SECRET")
    world.effects[row.id] = [SubscriptionRefreshError("idp-detail-SECRET", terminal=True)]

    # When the pass runs.
    _ = await world.run()

    # Then the alert is a system alert linking to Models, titled for the row within 200 characters, whose body names
    # when agents can still use the login (UTC) and what to do.
    _admin, fields = world.notifications[0]
    assert fields["notification_kind"] is NotificationKind.SYSTEM_ALERT
    assert fields["link"] == "/models"
    assert fields["ref_id"] == row.id
    assert fields["sender_name"] == "System"
    title, body = str(fields["title"]), str(fields["body"])
    assert title == ("L" * 300 + " needs a new sign-in")[:200]
    assert "could not be renewed" in body
    assert "until 2026-12-07 12:30 UTC" in body
    assert "connect it again in Models" in body
    assert "SECRET" not in title + body


async def test_the_alert_of_a_login_that_already_expired_says_agents_cannot_use_it(world: World) -> None:
    # Given a blocked row that expired a minute ago.
    row = world.add(token_expires_at=NOW - timedelta(minutes=1))
    world.effects[row.id] = [SubscriptionRefreshError("gone", terminal=True)]

    # When the pass runs.
    _ = await world.run()

    # Then the body no longer promises a date.
    body = str(world.notifications[0][1]["body"])
    assert "cannot use it" in body
    assert "UTC" not in body


async def test_a_row_without_a_refresh_token_alerts_once_without_calling_the_provider(
    world: World, redis: FakeRedis
) -> None:
    # Given a row about to expire that has no refresh token.
    row = world.add(has_refresh_token=False)

    # When the pass runs twice.
    _ = await world.run()
    second = await world.run()

    # Then nobody is called, the row is blocked and each admin is told once.
    assert world.refreshed == []
    assert second.blocked == 1
    assert redis.values == {renewal.block_key(row.id): "marker-1"}
    assert len(world.notifications) == len(world.admins)


async def test_a_new_sign_in_clears_the_block_and_the_row_is_renewed_again(world: World, redis: FakeRedis) -> None:
    # Given a blocked row, then an admin who connects it again (a new access-token marker, still close to expiry).
    row = world.add()
    world.effects[row.id] = [SubscriptionRefreshError("gone", terminal=True)]
    _ = await world.run()
    world.rows[0] = replace(row, access_marker="marker-2")

    # When the pass runs.
    result = await world.run()

    # Then the flag no longer applies: the provider is called again, the row renews and no second alert goes out.
    assert world.refreshed == [("grok", row.id)] * 2
    assert result.renewed == 1
    assert redis.values == {}
    assert len(world.notifications) == len(world.admins)


async def test_a_new_sign_in_that_fails_again_alerts_again_for_its_own_marker(world: World, redis: FakeRedis) -> None:
    # Given a blocked row and a new sign-in whose renewal is refused as well.
    row = world.add()
    world.effects[row.id] = [
        SubscriptionRefreshError("gone", terminal=True),
        SubscriptionRefreshError("gone", terminal=True),
    ]
    _ = await world.run()
    world.rows[0] = replace(row, access_marker="marker-2")

    # When the pass runs.
    _ = await world.run()

    # Then the flag carries the new marker and the admins are told once more.
    assert redis.values == {renewal.block_key(row.id): "marker-2"}
    assert len(world.notifications) == 2 * len(world.admins)


async def test_only_the_pass_that_sets_the_flag_alerts(world: World, redis: FakeRedis) -> None:
    # Given another process that sets the flag between this pass's check and its own set.
    row = world.add()
    world.effects[row.id] = [SubscriptionRefreshError("gone", terminal=True)]
    redis.taken_after_miss = row.access_marker

    # When this pass hits the terminal failure.
    result = await world.run()

    # Then it is blocked, but the other process owns the alert.
    assert result.blocked == 1
    assert world.notifications == []


async def test_one_admin_failing_to_receive_the_alert_does_not_stop_the_others(world: World, redis: FakeRedis) -> None:
    # Given three admins, the first of whom cannot be notified.
    world.admins = [admin(), admin(), admin()]
    world.failing_admins = {world.admins[0].id}
    row = world.add()
    world.effects[row.id] = [SubscriptionRefreshError("gone", terminal=True)]

    # When the pass runs.
    result = await world.run()

    # Then the other two are told, the failure is logged without its detail and the pass completes.
    assert [user_id for user_id, _fields in world.notifications] == [a.id for a in world.admins[1:]]
    assert result.blocked == 1
    assert "SECRET" not in world.logger.text()
    assert str(world.admins[0].id) in world.logger.text()


async def test_a_company_without_an_active_admin_is_blocked_with_a_warning(world: World, redis: FakeRedis) -> None:
    # Given a blocked row whose company has no admin to tell.
    world.admins = []
    row = world.add()
    world.effects[row.id] = [SubscriptionRefreshError("gone", terminal=True)]

    # When the pass runs.
    result = await world.run()

    # Then the block holds and the missing recipients are logged.
    assert result.blocked == 1
    assert redis.values == {renewal.block_key(row.id): "marker-1"}
    assert "no active org admin" in world.logger.text()


async def test_a_failed_admin_lookup_frees_the_flag_so_the_retry_alerts(world: World, redis: FakeRedis) -> None:
    # Given a blocked row whose admin lookup fails once (the database is down).
    row = world.add()
    world.effects[row.id] = [
        SubscriptionRefreshError("gone", terminal=True),
        SubscriptionRefreshError("gone", terminal=True),
    ]
    world.admin_lookup_errors = [DbError("down")]

    # When the pass fails and runs again.
    with pytest.raises(DbError):
        _ = await world.run()
    assert redis.values == {}
    _ = await world.run()

    # Then the retry is the pass that alerts.
    assert len(world.notifications) == len(world.admins)
    assert redis.values == {renewal.block_key(row.id): "marker-1"}


async def test_a_redis_outage_ends_the_pass_instead_of_counting_a_failed_row(world: World, redis: FakeRedis) -> None:
    # Given a due row and a Redis that is down.
    _ = world.add()
    redis.fail = RedisError("down")

    # Then the pass raises for the loop to retry, and the provider was not called.
    with pytest.raises(RedisError):
        _ = await world.run()
    assert world.refreshed == []


async def test_a_database_error_while_renewing_ends_the_pass(world: World) -> None:
    # Given a due row whose refresh fails on the database.
    row = world.add()
    world.effects[row.id] = [DbError("down")]

    # Then the pass raises for the loop to retry instead of counting the row as failed.
    with pytest.raises(DbError):
        _ = await world.run()


async def test_the_pass_beats_between_candidates(world: World) -> None:
    # Given three rows of three companies that are all reconciled already.
    for _ in range(3):
        _ = world.add(tenant_id=uuid4(), **not_due())
    _ = await world.run()
    world.progress.beats = 0

    # When the pass runs again, with nothing to renew or reconcile.
    _ = await world.run()

    # Then it still beat once per candidate.
    assert world.progress.beats == 3


async def test_a_short_lived_token_is_logged_once_per_row_and_still_renewed(world: World) -> None:
    # Given a due row whose last token lived only 20 minutes, and a row that lived two hours.
    short = world.add(token_expires_at=NOW + timedelta(minutes=9), updated_at=NOW - timedelta(minutes=11))
    _ = world.add(token_expires_at=NOW + timedelta(minutes=30), updated_at=NOW - timedelta(minutes=90))

    # When two passes run.
    _ = await world.run()
    _ = await world.run()

    # Then only the short one is logged, once, and both are renewed on each pass.
    warned = [message for level, message, _extra in world.logger.records if "lives only" in message]
    assert len(warned) == 1
    assert str(short.id) in warned[0]
    assert len(world.refreshed) == 4


async def test_an_admin_edit_after_the_token_was_first_seen_does_not_move_the_due_point(world: World) -> None:
    # Given a Grok row whose token lives six hours (a one hour window), seen by the loop when it is fresh.
    row = world.add(token_expires_at=NOW + timedelta(hours=6), updated_at=NOW)
    assert (await world.run()).renewed == 0

    # When an admin edits the row at 4:30: updated_at moves, the token does not.
    world.rows[0] = replace(row, updated_at=NOW + timedelta(hours=4, minutes=30))

    # Then the row is renewed exactly one hour before expiry, not 22 minutes before as the edited timestamp suggests.
    _ = await world.run(NOW + timedelta(hours=5, seconds=-1))
    assert world.refreshed == []
    _ = await world.run(NOW + timedelta(hours=5))
    assert world.refreshed == [("grok", row.id)]


async def test_a_new_marker_is_a_new_token_whose_lifetime_is_learned_again(world: World) -> None:
    # Given a row whose first token lived six hours, seen by the loop.
    row = world.add(token_expires_at=NOW + timedelta(hours=6), updated_at=NOW)
    _ = await world.run()

    # When it is renewed into a token that lives two hours (persisted at 1:00, marker 2).
    world.rows[0] = replace(
        row,
        access_marker="marker-2",
        token_expires_at=NOW + timedelta(hours=3),
        updated_at=NOW + timedelta(hours=1),
    )

    # Then its window is the one of a two-hour token (30 minutes), not of the six-hour one (one hour).
    _ = await world.run(NOW + timedelta(hours=3, seconds=-2400))
    assert world.refreshed == []
    assert world.memory.lifetimes == {row.id: ("marker-2", 7200.0)}
    _ = await world.run(NOW + timedelta(hours=3, seconds=-1800))
    assert world.refreshed == [("grok", row.id)]


async def test_a_row_seen_for_the_first_time_is_judged_by_the_database_estimate_and_remembered(world: World) -> None:
    # Given a row whose token lives two hours and expires in 40 minutes, and one whose persist time is unknown.
    row = world.add(token_expires_at=NOW + timedelta(minutes=40), updated_at=NOW - timedelta(minutes=80))
    _ = world.add(**not_due(updated_at=None))

    # When the loop sees them for the first time.
    _ = await world.run()

    # Then the first is judged by its clamped window (30 minutes), not the one hour setting, and its lifetime is
    # remembered under its marker; nothing is remembered for the one whose lifetime cannot be estimated.
    assert world.refreshed == []
    assert world.memory.lifetimes == {row.id: ("marker-1", 7200.0)}


async def test_an_edit_near_expiry_does_not_make_a_long_lived_token_look_short_lived(world: World) -> None:
    # Given a row whose token lives six hours, seen by the loop when it is fresh.
    row = world.add(token_expires_at=NOW + timedelta(hours=6), updated_at=NOW)
    _ = await world.run()

    # When an admin edits it ten minutes before expiry and the loop passes a minute later.
    edited_at = NOW + timedelta(hours=5, minutes=50)
    world.rows[0] = replace(row, updated_at=edited_at)
    _ = await world.run(edited_at + timedelta(minutes=1))

    # Then it is not reported as a token that lives only ten minutes.
    assert [message for _level, message, _extra in world.logger.records if "lives only" in message] == []


def settled_rows(world: World) -> set[UUID]:
    return {row_id for _tenant, row_id, _marker in world.memory.settled}


async def test_an_unsettled_company_is_pushed_once_and_settled_when_no_wave_was_needed(world: World) -> None:
    # Given a company whose row is far from expiry and nothing has reconciled it yet.
    row = world.add(**not_due())

    # When two passes run.
    first = await world.run()
    second = await world.run()

    # Then the first pushes the company once and the second leaves it alone.
    assert world.pushes == [TENANT]
    assert (first.reconciled, second.reconciled) == (1, 0)
    assert settled_rows(world) == {row.id}


async def test_a_settled_wave_settles_the_company(world: World) -> None:
    # Given a wave that restarted its guests.
    _ = world.add(**not_due())
    world.waves = [LoginImportWave(guests=2, restarted=2)]

    # When two passes run.
    _ = await world.run()
    _ = await world.run()

    # Then the company is not pushed again.
    assert world.pushes == [TENANT]


@pytest.mark.parametrize(
    "unsettled",
    [
        pytest.param(LoginImportWave(guests=2, restarted=1, left_busy=1), id="busy-guest"),
        pytest.param(LoginImportWave(guests=2, restarted=1, failed=1), id="failed-import"),
        pytest.param(LoginImportWave(guests=2, restarted=1, errored=1), id="errored-guest"),
        pytest.param(LoginImportWave(guests=2, restarted=1, held_back=1), id="held-back-guest"),
        pytest.param(LoginImportWave(guests=0, overlapped=True), id="overlapping-wave"),
    ],
)
async def test_a_wave_that_is_not_settled_is_pushed_again_next_pass_until_it_is(
    world: World, unsettled: LoginImportWave
) -> None:
    # Given a wave that leaves a guest waiting, then one that finishes.
    _ = world.add(**not_due())
    world.waves = [unsettled, LoginImportWave(guests=2, restarted=1)]

    # When three passes run.
    results = [await world.run() for _ in range(3)]

    # Then the second pass pushes again and the third does not.
    assert world.pushes == [TENANT, TENANT]
    assert [result.reconciled for result in results] == [1, 1, 0]


async def test_a_new_marker_unsettles_the_row(world: World) -> None:
    # Given a settled row that an admin then connects again.
    row = world.add(**not_due())
    _ = await world.run()
    world.rows[0] = replace(row, access_marker="marker-2")

    # When the next pass runs.
    _ = await world.run()

    # Then the company is pushed again for the new login.
    assert world.pushes == [TENANT, TENANT]
    assert settled_rows(world) == {row.id}


async def test_a_row_renewed_in_this_pass_is_reconciled_by_the_next_one(world: World) -> None:
    # Given a due row, which the renewal itself pushes to the guests.
    row = world.add()

    # When the pass runs, and then the row shows up again with its new marker and a fresh expiry.
    first = await world.run()
    world.rows[0] = replace(
        row,
        access_marker="marker-2",
        token_expires_at=NOW + timedelta(hours=6),
        updated_at=NOW,
    )
    second = await world.run()

    # Then only the next pass pushes it.
    assert (first.renewed, first.reconciled) == (1, 0)
    assert (second.renewed, second.reconciled) == (0, 1)
    assert world.pushes == [TENANT]


async def test_a_company_with_a_renewed_and_an_unsettled_row_is_pushed_for_the_unsettled_one(world: World) -> None:
    # Given two rows of one company, one due and one far from expiry.
    renewed = world.add()
    other = world.add(auth_kind="chatgpt_subscription", **not_due())

    # When the pass runs.
    _ = await world.run()

    # Then the company is pushed, and only the row that was not renewed is marked settled.
    assert world.pushes == [TENANT]
    assert settled_rows(world) == {other.id}
    assert renewed.id not in settled_rows(world)


async def test_the_loops_own_waves_never_wait_for_a_busy_guest(world: World) -> None:
    # Given an unsettled company.
    _ = world.add(**not_due())

    # When the pass runs.
    _ = await world.run()

    # Then the push was asked not to wait for busy guests: the next pass pushes the company again instead.
    assert world.push_waits == [False]


async def test_the_push_runs_inside_the_exempt_window_of_the_loop(world: World) -> None:
    # Given an unsettled company.
    _ = world.add(**not_due())

    # When the pass runs.
    _ = await world.run()

    # Then the push ran inside ``exempt()`` and the pass left it.
    assert world.push_depths == [1]
    assert world.progress.depth == 0


async def test_a_failing_push_is_logged_and_retried_without_stopping_the_pass(world: World) -> None:
    # Given two companies, the first of which fails to push once.
    first = world.add(tenant_id=uuid4(), **not_due())
    second = world.add(tenant_id=uuid4(), **not_due())
    world.waves = [RuntimeError("docker-SECRET"), None, None]

    # When two passes run.
    one = await world.run()
    two = await world.run()

    # Then the other company was still pushed, the failed one is pushed again, and the detail is not logged.
    assert world.pushes == [first.tenant_id, second.tenant_id, first.tenant_id]
    assert (one.reconciled, two.reconciled) == (1, 1)
    assert "SECRET" not in world.logger.text()
    assert settled_rows(world) == {first.id, second.id}


async def test_the_settled_memory_forgets_rows_that_are_no_longer_candidates(world: World) -> None:
    # Given a settled row that is then disabled (it leaves the candidates).
    _ = world.add(**not_due())
    _ = await world.run()
    assert len(world.memory.settled) == 1
    world.rows.clear()

    # When the next pass runs.
    _ = await world.run()

    # Then nothing is remembered about it.
    assert world.memory.settled == set()
