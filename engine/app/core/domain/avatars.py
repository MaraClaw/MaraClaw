"""The built-in pictures of agents and of people."""

from enum import StrEnum
from typing import Self
from uuid import UUID


class BuiltinAvatar(StrEnum):
    """Members are drawings, in the order they are offered in. A name stands for one drawing in both sets."""

    @classmethod
    def for_id(cls, owner_id: UUID) -> Self:
        """The one an owner has until another is chosen. ``scripts/schema_baseline.sql`` repeats this rule once."""
        members = tuple(cls)
        return members[owner_id.bytes[-1] % len(members)]


class AgentAvatar(BuiltinAvatar):
    """Drawn in ``app/assets/agent_avatars``."""

    CRAB = "crab"
    OWL = "owl"
    FOX = "fox"
    OCTOPUS = "octopus"
    CAT = "cat"
    BEAR = "bear"
    FROG = "frog"
    PENGUIN = "penguin"
    RABBIT = "rabbit"
    ROBOT = "robot"
    LION = "lion"
    PANDA = "panda"
    ELEPHANT = "elephant"
    WHALE = "whale"
    TURTLE = "turtle"
    BEE = "bee"
    UNICORN = "unicorn"
    ALIEN = "alien"
    GHOST = "ghost"
    ASTRONAUT = "astronaut"


class UserAvatar(BuiltinAvatar):
    """Drawn in ``app/assets/user_avatars``."""

    SUN = "sun"
    MOON = "moon"
    STAR = "star"
    CLOUD = "cloud"
    RAINBOW = "rainbow"
    MOUNTAIN = "mountain"
    WAVE = "wave"
    TREE = "tree"
    CACTUS = "cactus"
    FLOWER = "flower"
    MUSHROOM = "mushroom"
    STRAWBERRY = "strawberry"
    AVOCADO = "avocado"
    PINEAPPLE = "pineapple"
    TEACUP = "teacup"
    BALLOON = "balloon"
    ROCKET = "rocket"
    PLANET = "planet"
    LIGHTHOUSE = "lighthouse"
    SNOWMAN = "snowman"
