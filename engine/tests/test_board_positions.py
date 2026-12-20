"""Fractional position keys: a generated key always sorts strictly between the two neighbours it was made for."""

import random

import pytest

from app.core.domain.boards import POSITION_REBALANCE_LENGTH
from app.services.board_positions import generate_key_between, generate_n_keys_between, needs_rebalance

SMALLEST_INTEGER = "A" + "0" * 26
LARGEST_INTEGER = "z" * 27


def sorts_between(lower: str | None, key: str, upper: str | None) -> bool:
    """Bytewise, the order PostgreSQL gives a ``COLLATE "C"`` column."""
    encoded = key.encode()
    return (lower is None or lower.encode() < encoded) and (upper is None or encoded < upper.encode())


@pytest.mark.parametrize(
    ("lower", "upper", "expected"),
    [
        (None, None, "a0"),
        (None, "a0", "Zz"),
        (None, "Zz", "Zy"),
        ("a0", None, "a1"),
        ("a1", None, "a2"),
        ("a0", "a1", "a0V"),
        ("a1", "a2", "a1V"),
        ("a0V", "a1", "a0l"),
        ("Zz", "a0", "ZzV"),
        ("Zz", "a1", "a0"),
        (None, "Y00", "Xzzz"),
        ("bzz", None, "c000"),
        ("a0", "a0V", "a0G"),
        ("a0", "a0G", "a08"),
        ("b125", "b129", "b127"),
        ("a0", "a1V", "a1"),
        ("Zz", "a01", "a0"),
        (None, "a0V", "a0"),
        (None, "b999", "b99"),
        (None, SMALLEST_INTEGER + "1", SMALLEST_INTEGER + "0V"),
        ("z" * 26 + "y", None, LARGEST_INTEGER),
        (LARGEST_INTEGER, None, LARGEST_INTEGER + "V"),
    ],
)
def test_the_key_between_two_neighbours_is_the_one_the_reference_algorithm_gives(
    lower: str | None, upper: str | None, expected: str
):
    assert generate_key_between(lower, upper) == expected


@pytest.mark.parametrize(
    ("lower", "upper"),
    [
        (None, SMALLEST_INTEGER),
        ("a00", None),
        ("a00", "a1"),
        (None, "a10"),
        ("0", "1"),
        ("", None),
        ("b1", None),
        ("a-", None),
        (None, "a0 "),
        (None, "a\u00e9"),
        ("a1", "a0"),
        ("a1", "a1"),
    ],
    ids=[
        "smallest-integer",
        "fraction-ends-in-zero",
        "fraction-ends-in-zero-below-a-key",
        "upper-fraction-ends-in-zero",
        "no-integer-head",
        "empty",
        "integer-part-too-short",
        "outside-the-alphabet",
        "space",
        "non-ascii",
        "descending",
        "equal",
    ],
)
def test_keys_that_are_malformed_or_out_of_order_are_refused(lower: str | None, upper: str | None):
    with pytest.raises(ValueError):
        generate_key_between(lower, upper)
    with pytest.raises(ValueError):
        generate_n_keys_between(lower, upper, 3)


def test_a_thousand_random_insert_sequences_keep_every_key_between_its_neighbours():
    for seed in range(1000):
        rng = random.Random(seed)
        keys: list[str] = []
        for _ in range(40):
            index = rng.randint(0, len(keys))
            lower = keys[index - 1] if index else None
            upper = keys[index] if index < len(keys) else None
            key = generate_key_between(lower, upper)
            assert sorts_between(lower, key, upper), (seed, lower, key, upper)
            keys.insert(index, key)
        assert keys == sorted(set(keys))


@pytest.mark.parametrize(
    ("lower", "upper", "count", "expected"),
    [
        (None, None, 5, ["a0", "a1", "a2", "a3", "a4"]),
        ("a4", None, 10, ["a5", "a6", "a7", "a8", "a9", "aA", "aB", "aC", "aD", "aE"]),
        (None, "a0", 5, ["Zv", "Zw", "Zx", "Zy", "Zz"]),
        (
            "a0",
            "a2",
            20,
            [
                "a04",
                "a08",
                "a0G",
                "a0K",
                "a0O",
                "a0V",
                "a0Z",
                "a0d",
                "a0l",
                "a0t",
                "a1",
                "a14",
                "a18",
                "a1G",
                "a1O",
                "a1V",
                "a1Z",
                "a1d",
                "a1l",
                "a1t",
            ],
        ),
        ("a0", "a1", 1, ["a0V"]),
        ("a0", "a1", 0, []),
    ],
)
def test_n_keys_between_two_neighbours_are_the_ones_the_reference_algorithm_gives(
    lower: str | None, upper: str | None, count: int, expected: list[str]
):
    assert generate_n_keys_between(lower, upper, count) == expected


def test_n_keys_between_random_neighbours_are_distinct_ascending_and_inside_the_gap():
    for seed in range(300):
        rng = random.Random(seed)
        keys = generate_n_keys_between(None, None, rng.randint(0, 12))
        index = rng.randint(0, len(keys))
        lower = keys[index - 1] if index else None
        upper = keys[index] if index < len(keys) else None
        count = rng.randint(0, 40)

        block = generate_n_keys_between(lower, upper, count)

        assert len(block) == count
        assert block == sorted(set(block))
        assert all(sorts_between(lower, key, upper) for key in block), (seed, lower, upper)


def test_a_rebalanced_column_gets_short_ascending_keys_for_every_ticket_it_may_hold():
    keys = generate_n_keys_between(None, None, 5_000)

    assert len(keys) == len(set(keys)) == 5_000
    assert keys == sorted(keys)
    assert not any(needs_rebalance(key) for key in keys)


def test_a_key_needs_a_rebalance_only_past_the_threshold():
    assert not needs_rebalance("a" * POSITION_REBALANCE_LENGTH)
    assert needs_rebalance("a" * (POSITION_REBALANCE_LENGTH + 1))


def test_filling_one_gap_from_the_same_side_outgrows_the_threshold_one_character_at_a_time():
    lower, upper = "a0", "a1"
    for _ in range(1000):
        key = generate_key_between(lower, upper)
        assert sorts_between(lower, key, upper)
        if needs_rebalance(key):
            assert len(key) == POSITION_REBALANCE_LENGTH + 1
            return
        upper = key
    pytest.fail("the keys of one gap never outgrew the rebalance threshold")
