"""Seams for the guest-config lane tests: a detector of blocking calls, a guest root, and models to write."""

import asyncio
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.core.json_types import JsonObject
from app.core.security import encrypt_data
from app.core.stored_credentials import seal_credential
from app.core.thread_lanes import ThreadLane
from app.dao.credential_contexts import model_key_context
from app.records.llm import LLMModelRecord
from app.services import agent_manager as manager_module, enterprise_llm
from app.services.agent_manager import AgentManager

LANE_THREAD_PREFIX = "guest-config-lane"
BLOCKING_CALLS = frozenset({"_atomic_write_json", "sqlite3.connect"})


@dataclass(slots=True)
class BlockingCalls:
    """Each blocking call a guest configuration write makes, and whether a running event loop shared its thread."""

    on_loop: list[str] = field(default_factory=list)
    threads: list[tuple[str, str]] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    written: list[Path] = field(default_factory=list)

    def note(self, call: str, target: Path | None = None) -> None:
        if target is not None:
            self.written.append(target)
        try:
            _ = asyncio.get_running_loop()
        except RuntimeError:
            self.threads.append((call, threading.current_thread().name))
        else:
            self.on_loop.append(call)
        self.order.append(call)

    def reset(self) -> None:
        self.on_loop.clear()
        self.threads.clear()
        self.order.clear()
        self.written.clear()

    def assert_off_the_loop(self) -> None:
        """Fails when a call ran beside a running loop, off the lane, or when none ran at all."""
        assert self.on_loop == []
        assert self.threads
        assert all(thread.startswith(LANE_THREAD_PREFIX) for _, thread in self.threads)

    def assert_only_on_the_lane(self) -> None:
        """Also fails when `_atomic_write_json` or `sqlite3.connect` never ran."""
        self.assert_off_the_loop()
        assert {call for call, _ in self.threads} == BLOCKING_CALLS


@pytest.fixture
def blocking(monkeypatch: pytest.MonkeyPatch) -> BlockingCalls:
    calls = BlockingCalls()
    write = AgentManager._atomic_write_json
    connect = sqlite3.connect

    def watched_write(self: AgentManager, path: Path, data: JsonObject) -> bool:
        calls.note("_atomic_write_json", path)
        return write(self, path, data)

    def watched_connect(database: str, *, uri: bool = False) -> sqlite3.Connection:
        calls.note("sqlite3.connect")
        return connect(database, uri=uri)

    monkeypatch.setattr(AgentManager, "_atomic_write_json", watched_write)
    monkeypatch.setattr(sqlite3, "connect", watched_connect)
    return calls


@pytest.fixture
def guest_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One directory per agent id under `tmp_path`, as the real manager lays them out, no stale fingerprints, no catalog."""
    monkeypatch.setattr(manager_module.agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", AsyncMock(return_value=()))
    manager_module._guest_config_fingerprints.clear()
    return tmp_path


@dataclass(slots=True)
class Saturation:
    """Every thread and queue place of a lane taken by callers that stay parked until `release`."""

    parked: threading.Event
    callers: list[asyncio.Task[None]]

    async def release(self) -> None:
        self.parked.set()
        _ = await asyncio.gather(*self.callers)


def saturate(lane: ThreadLane, places: int) -> Saturation:
    """Park `places` callers on `lane`; eager tasks reach their thread or queue place before this returns."""
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    parked = threading.Event()

    def stay() -> None:
        assert parked.wait(10)

    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        return Saturation(parked, [asyncio.create_task(lane.run(stay)) for _ in range(places)])
    finally:
        loop.set_task_factory(previous)


def guest_dir(root: Path, agent_id: UUID) -> Path:
    path = root / str(agent_id)
    path.mkdir(exist_ok=True)
    return path


def api_key_model(name: str, tenant_id: UUID | None = None) -> LLMModelRecord:
    model_id = uuid4()
    return LLMModelRecord(
        model_id, "anthropic", name, seal_credential("sk-test", model_key_context(tenant_id, model_id)), name, tenant_id
    )


def subscription_model(tenant_id: UUID | None = None) -> LLMModelRecord:
    """A Grok subscription row: its write also reads the guest's OAuth store (SQLite) and writes the profile files."""
    model_id = uuid4()
    return LLMModelRecord(
        model_id,
        "grok",
        "grok-4.8",
        encrypt_data("xai-access-token", get_settings().SECRET_KEY),
        "SuperGrok",
        tenant_id,
        refresh_token_encrypted=encrypt_data("refresh-token", get_settings().SECRET_KEY),
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="grok_subscription",
    )
