"""Offline world for board mentions: the board API world plus an in-memory ledger, agents, locks and notifications.

The fakes answer the way the DAOs and the lock helpers do, and record each step in ``events`` so a test can tell what
happened before what. The rules they apply (who may be mentioned, which agents an author sees) are the ones the
PostgreSQL tests hold the real statements to.
"""

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Final
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response

from app.api import board_mentions as mention_routes
from app.core.domain.boards import BoardMentionKind, BoardRole
from app.core.domain.users import UserRole
from app.core.notification_kinds import NotificationKind
from app.core.security import get_current_user
from app.dao.board_dao import board_mention_dao
from app.dao.board_mention_page import (
    MentionCandidate,
    MentionCandidateWindow,
    MentionSource,
    MentionTargets,
)
from app.db.connection import DbConnection
from app.records.board import BoardMemberRecord, BoardRecord
from app.records.user import UserRecord
from app.schemas.board_mentions import MentionRefIn
from app.services import board_mentions as mention_service
from app.services.board_mentions import MentionOutcome
from board_api_fixtures import NOW, World, person, world

__all__ = ["world"]

REFUSED: Final = (
    "other_organization_user",
    "inactive_user",
    "platform_admin_by_role",
    "platform_admin_by_identity",
    "user_outside_the_access_set",
    "unknown_user",
    "agent_the_author_cannot_see",
    "system_agent",
    "other_organization_agent",
    "unknown_agent",
)
"""Every kind of ref an author may not mention, as ``Mentions.refused`` builds it."""


@dataclass(frozen=True, slots=True)
class FakeAgent:
    """An agent of a company; ``viewers`` are the people who see it (None: every member of the company)."""

    tenant_id: UUID
    name: str
    is_system: bool = False
    viewers: frozenset[UUID] | None = None


@dataclass(frozen=True, slots=True)
class Sent:
    """One notification as ``send_notification`` was asked for it."""

    user_id: UUID | None
    agent_id: UUID | None
    kind: NotificationKind
    title: str
    body: str
    link: str | None
    ref_id: UUID | None
    sender_name: str | None


@dataclass
class Mentions:
    """The board API world with mentions behind it: the ledger, the agents, the locks taken and what was sent."""

    world: World
    client: AsyncClient
    events: list[str]
    sent: list[Sent]
    ledger: dict[UUID, set[tuple[BoardMentionKind, UUID]]]
    agents: dict[UUID, FakeAgent]

    @property
    def board(self) -> BoardRecord:
        return self.world.records.boards[self.world.roadmap]

    def user_ref(self, user: UserRecord) -> MentionRefIn:
        return MentionRefIn(kind=BoardMentionKind.USER, id=user.id)

    def ref(self, who: str) -> MentionRefIn:
        return self.user_ref(self.world.people[who])

    def add_person(
        self,
        role: UserRole = UserRole.MEMBER,
        *,
        tenant: UUID | None = None,
        on_board: bool = True,
        active: bool = True,
        platform: bool = False,
    ) -> UserRecord:
        """A new person of Acme (or ``tenant``), by default with a row on Roadmap."""
        company = tenant or self.world.acme_id
        user = person(role, company, platform=platform)
        user.is_active = active
        self.world.records.people[user.id] = user
        if on_board:
            row = BoardMemberRecord(
                board_id=self.world.roadmap, user_id=user.id, tenant_id=company, role=BoardRole.MEMBER, created_at=NOW
            )
            self.world.records.members[(row.board_id, row.user_id)] = row
        return user

    def add_agent(
        self,
        name: str = "Helper",
        *,
        tenant: UUID | None = None,
        is_system: bool = False,
        viewers: frozenset[UUID] | None = None,
    ) -> MentionRefIn:
        agent_id = uuid4()
        self.agents[agent_id] = FakeAgent(tenant or self.world.acme_id, name, is_system, viewers)
        return MentionRefIn(kind=BoardMentionKind.AGENT, id=agent_id)

    def refused(self, case: str) -> MentionRefIn:
        """A ref the author ``ba`` may not mention, of one of the kinds in ``REFUSED``."""
        match case:
            case "other_organization_user":
                return self.ref("foreign_oa")
            case "inactive_user":
                return self.user_ref(self.add_person(active=False))
            case "platform_admin_by_role":
                return self.user_ref(self.add_person(UserRole.PLATFORM_ADMIN))
            case "platform_admin_by_identity":
                return self.user_ref(self.add_person(platform=True))
            case "user_outside_the_access_set":
                return self.ref("plain")
            case "unknown_user":
                return MentionRefIn(kind=BoardMentionKind.USER, id=uuid4())
            case "agent_the_author_cannot_see":
                return self.add_agent(viewers=frozenset({self.world.people["oa"].id}))
            case "system_agent":
                return self.add_agent(is_system=True)
            case "other_organization_agent":
                return self.add_agent(tenant=self.world.other_id)
            case "unknown_agent":
                return MentionRefIn(kind=BoardMentionKind.AGENT, id=uuid4())
            case _:
                raise ValueError(case)

    def rows(self, source: UUID) -> set[tuple[BoardMentionKind, UUID]]:
        return set(self.ledger.get(source, set()))

    async def apply(
        self,
        who: str,
        refs: Sequence[MentionRefIn],
        *,
        ticket: UUID,
        comment: UUID | None = None,
        title: str = "Ship it",
    ) -> MentionOutcome:
        return await mention_service.apply_mentions(
            AsyncMock(spec=DbConnection),
            board=self.board,
            ticket_id=ticket,
            comment_id=comment,
            author=self.world.people[who],
            title=title,
            refs=refs,
        )

    async def candidates(self, who: str, board: UUID | None = None, /, **params: str | int) -> Response:
        self.world.act_as(who)
        return await self.client.get(f"/api/boards/{board or self.world.roadmap}/mention-candidates", params=params)

    # The fakes below stand in for the DAO and the helpers the service reaches; each notes itself in ``events``.

    async def lock_tenants(self, db: DbConnection, ids: Sequence[UUID | None], *, shared: bool = False) -> None:
        self.events.append(f"lock:tenant:{'shared' if shared else 'exclusive'}")

    async def lock_user(self, db: DbConnection, user_id: UUID, tenant_id: UUID | None, *, shared: bool = False) -> None:
        self.events.append(f"lock:user:{user_id}:{'shared' if shared else 'exclusive'}")
        person = self.world.records.people.get(user_id)
        if person is None:
            raise HTTPException(404, "User not found")
        if person.tenant_id != tenant_id:
            raise HTTPException(409, "User organization changed; retry")

    async def lock_agent(self, db: DbConnection, agent_id: UUID, tenant_id: UUID | None) -> None:
        self.events.append(f"lock:agent:{agent_id}")
        agent = self.agents.get(agent_id)
        if agent is None:
            raise HTTPException(404, "Agent not found")
        if agent.tenant_id != tenant_id:
            raise HTTPException(409, "Agent organization changed; retry")

    def _in_access_set(self, board_id: UUID, tenant_id: UUID, user: UserRecord) -> bool:
        belongs = user.tenant_id == tenant_id and user.is_active and not user.is_platform_admin
        return belongs and (user.role is UserRole.ORG_ADMIN or (board_id, user.id) in self.world.records.members)

    async def mentionable_users(self, board_id: UUID, tenant_id: UUID, user_ids: Sequence[UUID]) -> set[UUID]:
        self.events.append("read:users")
        people = self.world.records.people
        return {uid for uid in user_ids if uid in people and self._in_access_set(board_id, tenant_id, people[uid])}

    def _sees(self, viewer_id: UUID, tenant_id: UUID, agent: FakeAgent) -> bool:
        seen = agent.viewers is None or viewer_id in agent.viewers
        return agent.tenant_id == tenant_id and not agent.is_system and seen

    async def mentionable_agents(self, tenant_id: UUID, viewer_id: UUID, agent_ids: Sequence[UUID]) -> set[UUID]:
        self.events.append("read:agents")
        return {aid for aid in agent_ids if aid in self.agents and self._sees(viewer_id, tenant_id, self.agents[aid])}

    async def replace_for_source(self, source: MentionSource, wanted: MentionTargets) -> MentionTargets:
        self.events.append("write")
        wanted_rows = {(BoardMentionKind.USER, uid) for uid in wanted.users}
        wanted_rows |= {(BoardMentionKind.AGENT, aid) for aid in wanted.agents}
        held = self.ledger.setdefault(source.source_id, set())
        added = wanted_rows - held
        held &= wanted_rows
        held |= added
        return MentionTargets(
            users=tuple(sorted(uid for kind, uid in added if kind is BoardMentionKind.USER)),
            agents=tuple(sorted(aid for kind, aid in added if kind is BoardMentionKind.AGENT)),
        )

    @staticmethod
    def _page(rows: list[MentionCandidate], window: MentionCandidateWindow) -> list[MentionCandidate]:
        """What the keyset statements answer: the fragment, the order ``(lower(label), id)``, the seek and the limit."""
        needle = (window.search or "").lower()
        ordered = sorted((row for row in rows if needle in row.label.lower()), key=lambda r: (r.label.lower(), r.id))
        if window.after is not None:
            after = (window.after.label.lower(), window.after.id)
            ordered = [row for row in ordered if (row.label.lower(), row.id) > after]
        return ordered[: window.limit]

    async def list_user_candidates(self, window: MentionCandidateWindow) -> list[MentionCandidate]:
        people = self.world.records.people.values()
        allowed = (p for p in people if self._in_access_set(window.board_id, window.tenant_id, p))
        rows = [MentionCandidate(BoardMentionKind.USER, p.id, p.email or "", p.avatar_url) for p in allowed]
        return self._page(rows, window)

    async def list_agent_candidates(self, window: MentionCandidateWindow) -> list[MentionCandidate]:
        seen = (
            (agent_id, agent)
            for agent_id, agent in self.agents.items()
            if self._sees(window.viewer_id, window.tenant_id, agent)
        )
        rows = [MentionCandidate(BoardMentionKind.AGENT, agent_id, agent.name, None) for agent_id, agent in seen]
        return self._page(rows, window)

    async def send_notification(
        self,
        user_id: UUID | None = None,
        *,
        agent_id: UUID | None = None,
        notification_kind: NotificationKind,
        title: str,
        body: str = "",
        link: str | None = None,
        ref_id: UUID | None = None,
        sender_name: str | None = None,
    ) -> None:
        self.events.append(f"notify:{user_id}")
        self.sent.append(Sent(user_id, agent_id, notification_kind, title, body, link, ref_id, sender_name))


@pytest.fixture
async def mentions(world: World, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Mentions]:
    app = FastAPI()
    app.include_router(mention_routes.router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://mentions.test") as client:
        state = Mentions(world=world, client=client, events=[], sent=[], ledger={}, agents={})
        for name in (
            "mentionable_users",
            "mentionable_agents",
            "replace_for_source",
            "list_user_candidates",
            "list_agent_candidates",
        ):
            monkeypatch.setattr(board_mention_dao, name, getattr(state, name))
        monkeypatch.setattr(mention_service, "lock_tenants", state.lock_tenants)
        monkeypatch.setattr(mention_service, "lock_user", state.lock_user)
        monkeypatch.setattr(mention_service, "lock_agent", state.lock_agent)
        monkeypatch.setattr(mention_service, "send_notification", state.send_notification)
        app.dependency_overrides[get_current_user] = lambda: world.actor
        yield state
