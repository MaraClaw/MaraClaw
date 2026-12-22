"""Avatars for tests without a database: nobody has one, unless the test says so through ``return_value``."""

from unittest.mock import AsyncMock

import pytest

from app.dao.avatar_dao import AvatarUrls, avatar_dao


@pytest.fixture
def avatar_urls(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The page-level avatar read, observed: one call per page of names."""
    urls_for = AsyncMock(return_value=AvatarUrls({}, {}))
    monkeypatch.setattr(avatar_dao, "urls_for", urls_for)
    return urls_for
