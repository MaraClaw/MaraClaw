"""Copies of a company's keys in texts, which a process of their own looks for."""

from collections.abc import Callable, Sequence
from typing import Final

import pytest

from app.services.guest_secret_spellings import SpelledSecrets
from app.services.guest_secret_texts import clean_texts
from app.services.isolated_calls import IsolatedCalls, LostCallError
from secret_copy_fakes import hidden, make_key

KEY: Final = make_key("uuid")
SECRETS: Final = SpelledSecrets([KEY])
TEXTS: Final = {"clean": "Ghi chú", "dirty": f"Khóa là {KEY}.", "empty": "", "long": "Hết.\n" * 1_000 + KEY}


def test_another_process_takes_the_copies_out(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an engine that is not to look for a copy itself, since nothing else runs in it meanwhile.
    def refuse(*_arguments: object) -> None:
        raise AssertionError("the engine looked for a copy itself")

    monkeypatch.setattr(SpelledSecrets, "masked", refuse)
    # When texts are cleaned.
    with IsolatedCalls() as calls:
        changed, left = clean_texts(TEXTS, SECRETS, calls)
    # Then those that had one are answered without it.
    assert changed == {"dirty": f"Khóa là {hidden(KEY)}.", "long": "Hết.\n" * 1_000 + hidden(KEY)}
    assert left == []


@pytest.mark.parametrize("texts", [{}, {"clean": "Ghi chú"}])
def test_nothing_is_answered_when_no_text_has_a_copy(texts: dict[str, str]) -> None:
    with IsolatedCalls() as calls:
        assert clean_texts(texts, SECRETS, calls) == ({}, [])


@pytest.mark.parametrize(
    ("dying", "times", "left"),
    [((), 0, []), (("dirty",), 1, []), (("dirty",), 2, ["dirty"]), (("clean", "long"), 9, ["clean", "long"])],
)
def test_a_text_that_costs_two_processes_is_left(
    monkeypatch: pytest.MonkeyPatch, dying: Sequence[str], times: int, left: list[str]
) -> None:
    # Given texts that cost the process which looks at them, some of them only once.
    costs = [TEXTS[name] for name in dying]
    calls: list[int] = []
    lost: list[int] = []

    def call[T](
        _self: IsolatedCalls,
        seconds: float,
        function: Callable[[Sequence[str], SpelledSecrets], T],
        texts: Sequence[str],
        secrets: SpelledSecrets,
    ) -> T:
        calls.append(len(texts))
        assert seconds > 0
        if len(lost) < times and any(text in costs for text in texts):
            lost.append(len(texts))
            raise LostCallError("its process ended with -9")
        return function(texts, secrets)

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When all are cleaned.
    changed, kept = clean_texts(TEXTS, SECRETS, IsolatedCalls())
    # Then each of the others is clean, and no text costs more than one process of its own.
    assert sorted(kept) == left
    assert changed.keys() == {"dirty", "long"} - set(left)
    assert all(KEY not in text for text in changed.values())
    assert calls == ([4] if not dying else [4, 1, 1, 1, 1])


def test_a_text_for_which_there_is_no_memory_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    def call(*_arguments: object) -> None:
        raise MemoryError

    monkeypatch.setattr(IsolatedCalls, "call", call)
    assert clean_texts({"dirty": KEY}, SECRETS, IsolatedCalls()) == ({}, ["dirty"])
