import pytest

from app.services.okr_outreach_plan import MAX_KEY_RESULTS, TITLE_CHARS, expected_key_results


@pytest.mark.parametrize(
    ("reply", "titles"),
    [
        ("Grow; KRs: ship and hire", ("ship", "hire")),
        ("Objective: Grow; KRs: ship, hire, and train", ("ship", "hire", "train")),
        ("KR: ship the beta; KR: hire two", ("ship the beta", "hire two")),
        ("Grow our community. KR: ship 3 events.", ("ship 3 events",)),
        (
            "Objective: Grow\nKR1: Cut cost and time, again\nKR 2: Reach 1,000 users",
            ("Cut cost and time, again", "Reach 1,000 users"),
        ),
        (
            "Objective: Grow\nKey Results:\n- Ship the beta\n- Hire two\n2) Run R&D\nThanks!",
            ("Ship the beta", "Hire two", "Run R&D"),
        ),
        ("**KR1:** Ship it", ("Ship it",)),
        ("KRs: Ship and ship AND SHIP", ("Ship",)),
        ("OKR: Grow; Objective: Grow", ()),
        ("I will grow and hire", ()),
        ("", ()),
    ],
)
def test_a_reply_promises_the_key_results_it_labels(reply: str, titles: tuple[str, ...]):
    # Given a reply, when the key results it promises are read, then exactly the labelled ones come out, in order.
    assert expected_key_results(reply) == titles


def test_a_promise_is_bounded_in_count_and_in_title_length():
    # Given a reply promising more key results than may be recorded, and one with an enormous title.
    many = "; ".join(f"KR: item {number}" for number in range(MAX_KEY_RESULTS + 5))
    long = "KR: " + "x" * (TITLE_CHARS * 3)

    # When the promises are read.
    # Then no more than the limit come out, and a title is cut to its limit.
    assert len(expected_key_results(many)) == MAX_KEY_RESULTS
    assert [len(title) for title in expected_key_results(long)] == [TITLE_CHARS]
