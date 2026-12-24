import time

import pytest

from app.services.chat_side_command import parse_side_question


@pytest.mark.parametrize(
    ("text", "question"),
    [
        ("/btw why?", "why?"),
        ("/side why?", "why?"),
        ("/BTW why?", "why?"),
        ("/Side: why?", "why?"),
        ("/btw:why?", "why?"),
        ("/btw@MyBot why?", "why?"),
        ("/side@MyBot: why?", "why?"),
        ("  \n/btw why?", "why?"),
        ("<at>Bot</at> /btw why?", "why?"),
        ("@bot <@U123> /side why?", "why?"),
        ("/btw first line\nsecond line", "first line\nsecond line"),
        ("/btw   padded  ", "padded"),
        ("/btw /goal status?", "/goal status?"),
        ("/btw", ""),
        ("/side   ", ""),
        ("/btw:", ""),
    ],
)
def test_side_question_text(text, question):
    assert parse_side_question(text) == question


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "btw why?",
        "/btwx why?",
        "/sideways",
        "/btw@",
        "/ btw why?",
        "please /btw why?",
        "hi\n/btw why?",
        "/goal x",
        "@bot",
    ],
)
def test_text_that_is_not_a_side_question(text):
    assert parse_side_question(text) is None


@pytest.mark.parametrize("text", ["@" * 50_000, "/btw" + " " * 200_000 + "x", "/btw " + ":" * 200_000])
def test_parse_stays_linear_on_long_input(text):
    started = time.perf_counter()
    _ = parse_side_question(text)
    assert time.perf_counter() - started < 0.5
