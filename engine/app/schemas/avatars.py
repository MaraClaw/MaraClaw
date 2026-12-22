"""Request and response contracts of the avatar routes."""

from pydantic import BaseModel, Field

from app.core.domain.avatars import AgentAvatar, UserAvatar


class BuiltinAgentAvatarIn(BaseModel):
    name: AgentAvatar


class BuiltinUserAvatarIn(BaseModel):
    name: UserAvatar


class AvatarOut(BaseModel):
    """The owner's avatar after a write."""

    avatar_url: str = Field(description="Root-relative address of the uploaded image or the built-in avatar.")
