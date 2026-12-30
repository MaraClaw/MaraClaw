import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from tests.membership_generation_fixtures import pin_membership_generation

from app.api import file_previews, files as files_api
from app.core import security
from app.records.identity import IdentityRecord
from app.records.user import UserRecord
from app.services.storage_runtime import local_snapshot
from app.services.storage_runtime.local import LocalStorageBackend


@dataclass(frozen=True, slots=True)
class PreviewContext:
    client: httpx.AsyncClient
    user: UserRecord
    agent_id: uuid.UUID
    root: Path
    storage: LocalStorageBackend
    token: str
    access: AsyncMock
    generation: AsyncMock

    @property
    def url(self) -> str:
        return f"/api/agents/{self.agent_id}/files"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


@pytest.fixture
async def preview_context(tmp_path, monkeypatch):
    identity = IdentityRecord(id=uuid.uuid4())
    user = UserRecord(id=uuid.uuid4(), identity_id=identity.id, tenant_id=uuid.uuid4(), identity=identity)
    stale = replace(user, identity=replace(identity))
    agent_id = uuid.uuid4()
    storage = LocalStorageBackend(str(tmp_path))
    await storage.write_bytes(f"{agent_id}/workspace/report.pdf", b"%PDF-preview")

    async def load_principal(uid, *, fresh=False):
        assert uid == user.id
        return user if fresh else stale

    generation = AsyncMock(return_value=1)
    access = AsyncMock(return_value=(None, "use"))
    monkeypatch.setattr(security.user_dao, "get_with_identity", load_principal)
    monkeypatch.setattr(security.identity_dao, "get_auth_generation", generation)
    pin_membership_generation(monkeypatch)
    monkeypatch.setattr(file_previews, "check_agent_access", access)
    monkeypatch.setattr(file_previews, "get_storage_backend", lambda: storage)
    token = await security.create_access_token(str(user.id), "member", identity_id=identity.id)
    app = FastAPI()
    app.include_router(file_previews.router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield PreviewContext(client, user, agent_id, tmp_path, storage, token, access, generation)


def snapshot_reads(monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend) -> list[int]:
    """The limit of each snapshot read of a local file from now on; every other question or read fails the test."""
    limits: list[int] = []
    original = local_snapshot.read_bounded

    def counted_read(stream: BinaryIO, max_bytes: int) -> bytes:
        limits.append(max_bytes)
        return original(stream, max_bytes)

    monkeypatch.setattr(local_snapshot, "read_bounded", counted_read)
    refused = AsyncMock(side_effect=AssertionError("The snapshot is the only storage call"))
    questions = ("exists", "is_file", "is_dir", "stat", "get_version", "get_version_bounded")
    for name in (*questions, "read_bytes", "read_bytes_bounded"):
        monkeypatch.setattr(storage, name, refused)
    return limits


CONTENT_LIMIT = 16


@pytest.fixture
async def content_context(preview_context, monkeypatch):
    """The preview context with the files API reading its storage under a small content limit."""
    ctx = preview_context
    monkeypatch.setattr(files_api.settings, "WORKSPACE_FILE_CONTENT_MAX_BYTES", CONTENT_LIMIT)
    monkeypatch.setattr(files_api, "get_storage_backend", lambda: ctx.storage)
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(None, "use")))
    return ctx
