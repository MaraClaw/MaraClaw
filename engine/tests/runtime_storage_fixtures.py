"""The storage figures a company runtime inventory row carries and the deployment modes its tests need."""

import pytest

from app.config import get_settings

__all__ = ["figures", "local_storage", "managed"]


def figures(**named: int) -> dict[str, int]:
    """The five figures of ``managed_storage`` as the inventory sends them, zero unless named."""
    return {"charged_bytes": 0, "pending_keys": 0, "pending_bytes": 0, "unknown_keys": 0, "unknown_bytes": 0} | named


@pytest.fixture(autouse=True)
def local_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every inventory test starts on local storage, whatever the developer's environment says."""
    monkeypatch.setattr(get_settings(), "STORAGE_BACKEND", "local")


@pytest.fixture
def managed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent keys live in S3 and are metered by the ledger."""
    monkeypatch.setattr(get_settings(), "STORAGE_BACKEND", "s3")
