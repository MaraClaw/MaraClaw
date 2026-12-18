"""Pressure download tickets: expiry in the store, what a stored value must be to be redeemed, and the namespace."""

import json
import time
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException

from app.dao.agent_resource_pressure_episode_dao import EpisodeFilters
from app.services import agent_resource_pressure_tickets as tickets, user_roster_tickets
from user_roster_export_fixtures import TicketRedis


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> TicketRedis:
    redis = TicketRedis()
    monkeypatch.setattr(tickets, "get_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(user_roster_tickets, "get_redis", AsyncMock(return_value=redis))
    return redis


def _binding() -> tickets.PressureTicketBinding:
    return tickets.PressureTicketBinding(
        user_id=UUID(int=1),
        identity_id=UUID(int=2),
        actor_tenant_id=None,
        filters=EpisodeFilters(tenant_id=UUID(int=3), open_only=True),
        auth_deadline=int(time.time()) + 3600,
        auth_generation=7,
        membership_generation=8,
    )


async def test_a_ticket_is_gone_from_the_store_after_a_minute(store: TicketRedis):
    issued = await tickets.issue(_binding())
    assert issued.expires_in == tickets.TICKET_TTL_SECONDS == 60
    store.now = 61

    with pytest.raises(HTTPException) as expired:
        _ = await tickets.redeem(issued.ticket)

    assert (expired.value.status_code, expired.value.detail) == (400, "Invalid download ticket")
    assert store.values == {}


@pytest.mark.parametrize(
    "damage",
    [
        "empty",
        "no_membership_generation",
        "negative_auth_generation",
        "text_membership_generation",
        "extra_field",
        "unknown_resource",
    ],
)
async def test_a_stored_value_that_is_not_a_whole_binding_is_refused_and_consumed(store: TicketRedis, damage: str):
    stored = json.loads(_binding().model_dump_json())
    match damage:
        case "empty":
            stored = {}
        case "no_membership_generation":
            del stored["membership_generation"]
        case "negative_auth_generation":
            stored["auth_generation"] = -1
        case "text_membership_generation":
            stored["membership_generation"] = "8"
        case "extra_field":
            stored["role"] = "platform_admin"
        case "unknown_resource":
            stored["filters"]["resource"] = "network"
        case _:
            pytest.fail(f"unknown damage {damage}")
    store.values[tickets.ticket_key("opaque")] = (json.dumps(stored), 1000)

    with pytest.raises(HTTPException) as refused:
        _ = await tickets.redeem("opaque")

    assert (refused.value.status_code, refused.value.detail) == (400, "Invalid download ticket")
    assert store.values == {}


async def test_pressure_and_roster_tickets_live_in_separate_namespaces(store: TicketRedis):
    roster = await user_roster_tickets.issue(
        user_roster_tickets.RosterTicketBinding(
            user_id=UUID(int=1),
            identity_id=UUID(int=2),
            actor_tenant_id=None,
            tenant_id=UUID(int=3),
            search="",
            auth_deadline=int(time.time()) + 3600,
            auth_generation=0,
        )
    )
    pressure = await tickets.issue(_binding())

    with pytest.raises(HTTPException) as foreign:
        _ = await tickets.redeem(roster.ticket)

    assert foreign.value.status_code == 400
    assert tickets.ticket_key(pressure.ticket) != user_roster_tickets.ticket_key(pressure.ticket)
    assert (await user_roster_tickets.redeem(roster.ticket)).tenant_id == UUID(int=3)
    assert (await tickets.redeem(pressure.ticket)).filters == EpisodeFilters(tenant_id=UUID(int=3), open_only=True)
