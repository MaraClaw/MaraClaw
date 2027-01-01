import time
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.records.agent import AgentRecord
from app.records.chat_side_question import ChatSideQuestionRecord
from app.services import chat_side_question
from app.services.chat_side_command import parse_side_question
from app.services.openclaw_gateway_rpc import SideAnswer
from im_token_cache_fakes import captured_app_log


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


async def test_what_a_guest_says_about_a_failed_side_question_is_not_logged():
    # Given a question whose answer failed with a text that carries a marker
    now = datetime.now(UTC)
    agent = AgentRecord(uuid4(), "Main", uuid4())
    record = ChatSideQuestionRecord(
        uuid4(), agent.id, uuid4(), uuid4(), uuid4(), None, uuid4(), "marker-42?", now, None, now
    )
    # When the answer is turned into a notice
    with captured_app_log() as log:
        notice = await chat_side_question._answer_text(
            record, agent, SideAnswer("No key for marker-42.", "side_failed")
        )
    # Then the log has the question by its id, and the code
    (line,) = log
    assert "marker-42" not in notice + line
    assert [fact for fact in (str(record.id), "side_failed") if fact not in line] == []
