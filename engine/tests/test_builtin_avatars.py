"""The built-in avatars: which one an agent or a person gets, and pictures that are safe to serve to anyone."""

import re
from collections import Counter
from uuid import UUID

import pytest

from app.core.domain.avatars import AgentAvatar, BuiltinAvatar, UserAvatar
from app.services.avatars import BUILTIN_AVATARS

_ALL = [*AgentAvatar, *UserAvatar]
_ATTRIBUTES = {"xmlns", "viewBox", "width", "height", "d", "x", "y", "cx", "cy", "r", "rx", "ry"} | {
    "fill",
    "stroke",
    "stroke-width",
    "stroke-linecap",
    "stroke-linejoin",
}


@pytest.mark.parametrize("avatars", [AgentAvatar, UserAvatar])
def test_there_are_twenty_and_every_owner_gets_one_of_them(avatars: type[BuiltinAvatar]) -> None:
    assert len(avatars) == 20

    given = Counter(avatars.for_id(UUID(int=number)) for number in range(100))

    assert set(given) == set(avatars)
    assert set(given.values()) == {5}


@pytest.mark.parametrize("avatar", _ALL)
def test_each_is_a_square_drawing_of_plain_shapes(avatar: BuiltinAvatar) -> None:
    drawing = BUILTIN_AVATARS[avatar].decode()

    assert drawing.startswith('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96" ')
    # Nothing in it loads, runs or needs a style, which the answer's CSP would block.
    assert set(re.findall(r"<(\w+)", drawing)) <= {"svg", "path", "circle", "ellipse", "rect"}
    assert set(re.findall(r"([\w:-]+)=", drawing)) <= _ATTRIBUTES


def test_the_drawings_and_their_names_differ() -> None:
    # Agents and people share one public route, so a name stands for one drawing only.
    assert len({str(avatar) for avatar in _ALL}) == len(set(BUILTIN_AVATARS.values())) == 40
