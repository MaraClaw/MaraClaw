import time

import pytest

from app.services.chat_goal_command import GoalCommand, GoalCommandKind, parse_goal_command


@pytest.mark.parametrize(
    ("text", "objective"),
    [
        ("/goal x", "x"),
        ("/Goal x", "x"),
        ("/GOAL x", "x"),
        ("/goal@MyBot x", "x"),
        ("  /goal x", "x"),
        ("\n\t/goal x", "x"),
        ("<at>Bot</at> /goal x", "x"),
        ("@bot /goal x", "x"),
        ("<@U123> /goal x", "x"),
        ("<@!123> /goal x", "x"),
        ("@_user_1 /goal x", "x"),
        ("<at>Bot</at> @bot <@U123> /goal x", "x"),
        ("@bot\u2005/goal x", "x"),
        ("/goal  write the report  ", "write the report"),
        ("/goal first line\nsecond line\n\nthird line", "first line\nsecond line\n\nthird line"),
        ("/goal start first line\nsecond line", "first line\nsecond line"),
        ("/goal pause all emails", "pause all emails"),
        ("/goal status of the migration", "status of the migration"),
        ("/goal start pause", "pause"),
        ("/goal start status", "status"),
        ("/goal start x y", "x y"),
        ("/goal START x", "x"),
        ("/goal start start x", "start x"),
        ("/goal start", ""),
        ("/goal Create a file x", "Create a file x"),
        ("/goal CREATE report", "CREATE report"),
        ("/goal set up the digest", "set up the digest"),
        ("/goal set x", "set x"),
        ("/goal create x", "create x"),
        ("/goal create   ", "create"),
    ],
)
def test_goal_start_forms(text, objective):
    assert parse_goal_command(text) == GoalCommand(GoalCommandKind.START, objective)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("/goal", GoalCommandKind.STATUS),
        ("/GOAL", GoalCommandKind.STATUS),
        ("  /goal  ", GoalCommandKind.STATUS),
        ("/goal status", GoalCommandKind.STATUS),
        ("/goal STATUS", GoalCommandKind.STATUS),
        ("/goal@MyBot", GoalCommandKind.STATUS),
        ("/goal@MyBot status", GoalCommandKind.STATUS),
        ("<at>Bot</at> /goal", GoalCommandKind.STATUS),
        ("/goal pause", GoalCommandKind.PAUSE),
        ("/Goal Pause", GoalCommandKind.PAUSE),
        ("/goal@MyBot pause", GoalCommandKind.PAUSE),
        ("@bot /goal pause  ", GoalCommandKind.PAUSE),
    ],
)
def test_goal_status_and_pause_carry_no_objective(text, kind):
    assert parse_goal_command(text) == GoalCommand(kind, "")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "\n\t",
        "/goalpost x",
        "/goals",
        "/goal@",
        "/ goal x",
        "goal x",
        "please /goal x",
        "hello\n/goal x",
        "/start /goal x",
        "@bot",
        "@bot hello /goal x",
        "<at>Bot</at>",
        "<at>Bot /goal x",
        "@bot/goal x",
    ],
)
def test_text_that_is_not_a_goal_command(text):
    assert parse_goal_command(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/goal " + "x" * 200_000, GoalCommand(GoalCommandKind.START, "x" * 200_000)),
        ("@" * 50_000, None),
    ],
    ids=["long-objective", "long-mention-run"],
)
def test_parse_stays_linear_on_long_input(text, expected):
    started = time.perf_counter()
    parsed = parse_goal_command(text)
    elapsed = time.perf_counter() - started
    assert parsed == expected
    assert elapsed < 0.5
