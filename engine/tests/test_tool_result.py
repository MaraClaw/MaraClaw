import re

import pytest

from app.services.llm.tool_result import TOOL_RESULT_MAX_CHARS, clip_tool_result


def numbered(chars: int) -> str:
    """Text of ``chars`` characters (a multiple of ten) in which every ten say where they are."""
    return "".join(f"{number:09}\n" for number in range(chars // 10))


@pytest.mark.parametrize("tool_name", ["read_webpage", "search_files"])
def test_a_text_at_the_limit_is_unchanged(tool_name: str) -> None:
    text = numbered(TOOL_RESULT_MAX_CHARS)

    assert TOOL_RESULT_MAX_CHARS == 60_000
    assert clip_tool_result(tool_name, text) == text


@pytest.mark.parametrize("text", [numbered(60_000) + "!", numbered(1_000_000)], ids=["one_over", "a_million"])
def test_a_longer_text_keeps_both_ends_and_counts_what_is_left_out(text: str) -> None:
    clipped = clip_tool_result("read_webpage", text)

    assert len(clipped) <= TOOL_RESULT_MAX_CHARS
    head, omitted, tail = re.split(r"\n\n\[\.\.\. (\d+) [^\]]*\]\n\n", clipped)
    assert (len(tail), text.startswith(head), text.endswith(tail)) == (10_000, True, True)
    assert len(head) + int(omitted) + len(tail) == len(text)


def test_the_last_line_of_a_search_stays_whole_on_top_of_the_limit() -> None:
    body = numbered(100_000).rstrip("\n")
    cursor_line = "c" * 100_000

    clipped, separator, last_line = clip_tool_result("search_files", f"{body}\n{cursor_line}").rpartition("\n")

    assert (separator, last_line == cursor_line) == ("\n", True)
    assert len(clipped) <= TOOL_RESULT_MAX_CHARS
    assert (clipped[:1_000], clipped[-1_000:]) == (body[:1_000], body[-1_000:])


def test_a_long_cursor_line_alone_leaves_a_search_unchanged() -> None:
    text = "🔍 Found 1+ match(es)\nnotes.md:1: needle\n" + "c" * 100_000

    assert clip_tool_result("search_files", text) == text


@pytest.mark.parametrize("tool_name", ["read_webpage", "`search_files`"])
def test_any_other_tool_name_is_clipped_to_the_limit_whatever_the_text_says(tool_name: str) -> None:
    text = numbered(100_000) + "c" * 100_000

    assert len(clip_tool_result(tool_name, text)) <= TOOL_RESULT_MAX_CHARS
