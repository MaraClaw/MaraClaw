"""The key a board gets from its name."""

import pytest

from app.services.board_keys import board_key


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Roadmap", "ROAD"),
        ("Q4 plan", "QPLA"),
        ("L\u1ed9 tr\u00ecnh", "LOTR"),
        ("\u0110\u1ed9i ng\u0169", "DOIN"),
        ("\u0111\u1ed9i", "DOI"),
        ("X", "X"),
        ("2026", "BOARD"),
        ("\u6f22\u5b57", "BOARD"),
    ],
)
def test_a_key_is_the_first_letters_of_the_name(name: str, key: str) -> None:
    assert board_key(name, ()) == key


def test_a_taken_key_gets_the_smallest_free_number() -> None:
    assert board_key("Road trip", {"ROAD"}) == "ROAD2"
    assert board_key("Road trip", {"ROAD", "ROAD2", "ROAD4"}) == "ROAD3"
    # A number in the name is no part of the key, so it never meets the one a second board was given.
    assert board_key("Road 2", {"ROAD", "ROAD2"}) == "ROAD3"
    # A key a deleted board gave up is free again.
    assert board_key("Roadmap", {"ROAD2"}) == "ROAD"
