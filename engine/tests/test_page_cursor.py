"""A page position is valid only for the view that returned it."""

from uuid import UUID

import pytest
from fastapi import HTTPException
from pydantic import BaseModel

from app.services.page_cursor import decode_cursor, encode_cursor


class Position(BaseModel):
    name: str
    id: UUID


def test_only_an_omitted_cursor_starts_the_list() -> None:
    assert decode_cursor(None, "department:1", Position) is None
    last = Position(name="Nguyễn", id=UUID(int=7))
    cursor = encode_cursor("department:1", last)
    assert decode_cursor(cursor, "department:1", Position) == last

    for value, scope in (
        (cursor, "department:2"),
        (cursor, "tools:1"),
        ("", "department:1"),
        ("not a position", "department:1"),
        (cursor + "!", "department:1"),
        (cursor[:12] + ("A" if cursor[12] != "A" else "B") + cursor[13:], "department:1"),
    ):
        with pytest.raises(HTTPException) as rejected:
            decode_cursor(value, scope, Position)
        assert rejected.value.status_code == 400
