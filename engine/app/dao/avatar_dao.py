"""Avatar images of accounts and agents, and the addresses a page of names shows."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, final
from uuid import UUID

from app.config import get_settings
from app.core.domain.avatars import BuiltinAvatar
from app.core.json_types import str_from_row, uuid_from_row
from app.db.session import connection_ctx


def builtin_avatar_url(avatar: BuiltinAvatar) -> str:
    return f"{get_settings().API_PREFIX}/avatars/builtin/{avatar}"


class AvatarOwnerKind(StrEnum):
    USER = "user"
    AGENT = "agent"


@dataclass(frozen=True, slots=True)
class AvatarOwner:
    kind: AvatarOwnerKind
    id: UUID


@dataclass(frozen=True, slots=True)
class AvatarUrls:
    """The addresses found for a page of ids; an owner without an avatar, or gone, is absent."""

    users: Mapping[UUID, str]
    agents: Mapping[UUID, str]

    def of_user(self, user_id: UUID | None) -> str | None:
        return None if user_id is None else self.users.get(user_id)

    def of_agent(self, agent_id: UUID | None) -> str | None:
        return None if agent_id is None else self.agents.get(agent_id)


_PUT_SQL: Final = {
    AvatarOwnerKind.USER: (
        "INSERT INTO avatar_images (id, user_id, image) VALUES (%(id)s, %(owner)s, %(image)s) "
        "ON CONFLICT (user_id) DO UPDATE SET id = EXCLUDED.id, image = EXCLUDED.image, created_at = now()"
    ),
    AvatarOwnerKind.AGENT: (
        "INSERT INTO avatar_images (id, agent_id, image) VALUES (%(id)s, %(owner)s, %(image)s) "
        "ON CONFLICT (agent_id) DO UPDATE SET id = EXCLUDED.id, image = EXCLUDED.image, created_at = now()"
    ),
}
_DELETE_SQL: Final = {
    AvatarOwnerKind.USER: "DELETE FROM avatar_images WHERE user_id = %(owner)s",
    AvatarOwnerKind.AGENT: "DELETE FROM avatar_images WHERE agent_id = %(owner)s",
}
_URLS_SQL: Final = (
    "SELECT 'user' AS kind, id, avatar_url FROM users WHERE id = ANY(%(users)s) AND avatar_url <> '' "
    "AND (%(tenant)s::uuid IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant)s) "
    "UNION ALL "
    "SELECT 'agent', id, avatar_url FROM agents WHERE id = ANY(%(agents)s) AND avatar_url <> '' "
    "AND (%(tenant)s::uuid IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant)s)"
)


@final
class AvatarDAO:
    """``avatar_images`` holds one image per owner. Its id is the public address, so a new image gets a new id."""

    async def put(self, owner: AvatarOwner, image_id: UUID, image: bytes) -> None:
        """Store the owner's only image under ``image_id``, replacing the one before it."""
        async with connection_ctx() as db:
            await db.execute(_PUT_SQL[owner.kind], {"id": image_id, "owner": owner.id, "image": image})

    async def delete(self, owner: AvatarOwner) -> None:
        async with connection_ctx() as db:
            await db.execute(_DELETE_SQL[owner.kind], {"owner": owner.id})

    async def image(self, image_id: UUID) -> bytes | None:
        async with connection_ctx() as db:
            row = await db.fetchone("SELECT image FROM avatar_images WHERE id = %(id)s", {"id": image_id})
        if row is None:
            return None
        image = row["image"]
        if not isinstance(image, bytes):
            raise TypeError("avatar_images.image is not bytes")
        return image

    async def urls_for(
        self, tenant_id: UUID | None, *, user_ids: Iterable[UUID | None] = (), agent_ids: Iterable[UUID | None] = ()
    ) -> AvatarUrls:
        """The current avatars behind the ids of a page, in one query, or none when the page names nobody.

        A company sees its own accounts and agents and the platform's, never the new photo of someone who moved to
        another company. ``tenant_id`` None is a reader of every company.
        """
        users = sorted({item for item in user_ids if item is not None})
        agents = sorted({item for item in agent_ids if item is not None})
        if not users and not agents:
            return AvatarUrls({}, {})
        async with connection_ctx() as db:
            rows = await db.fetchall(_URLS_SQL, {"users": users, "agents": agents, "tenant": tenant_id})
        found: dict[AvatarOwnerKind, dict[UUID, str]] = {kind: {} for kind in AvatarOwnerKind}
        for row in rows:
            found[AvatarOwnerKind(str_from_row(row["kind"]))][uuid_from_row(row["id"])] = str_from_row(
                row["avatar_url"]
            )
        return AvatarUrls(found[AvatarOwnerKind.USER], found[AvatarOwnerKind.AGENT])


avatar_dao = AvatarDAO()
