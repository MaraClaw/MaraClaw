from typing import TypedDict
from uuid import UUID


class AgentNameAvatarProjection(TypedDict):
    id: UUID
    name: str
    avatar_url: str | None


class RosterNameProjection(TypedDict):
    id: UUID
    name: str


class UserNameAvatarProjection(TypedDict):
    id: UUID
    display_name: str
    avatar_url: str | None


class UserGenerationsProjection(TypedDict):
    auth_generation: int
    membership_generation: int
