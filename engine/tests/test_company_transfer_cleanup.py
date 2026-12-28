import fcntl
import os
import threading
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import override
from uuid import UUID, uuid4

import anyio
import pytest
from botocore.exceptions import ClientError

from app.config import get_settings
from app.core.security import encrypt_data
from app.core.stored_credentials import seal_credential
from app.dao.credential_contexts import model_key_context
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.company_transfer import TransferChoice
from app.records.company_transfer_cleanup import TransferCleanupRecord
from app.records.llm import LLMModelRecord
from app.runtime.tasks import LoopProgress
from app.services import company_transfer_cleanup as service, openclaw_release_backoff as backoff, workspace_mirror
from app.services.agent_runtime_loss import recovery_snapshot_id
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.agent_state_snapshot import SnapshotBusyError, SnapshotDeleteError, agent_prefix
from app.services.docker_capacity import DockerBusyError
from app.services.guest_secret_copies import MARKER, SecretCopies
from app.services.isolated_calls import IsolatedCalls
from app.services.llm import get_model_api_key
from app.services.openclaw_native_capacity import LaneKey
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError
from app.services.openclaw_update_snapshot import snapshot_path
from app.services.storage_runtime.quota_errors import StorageAccountingUnavailableError
from app.services.storage_runtime.skill_journal import SkillReplacementBlockedError
from im_token_cache_fakes import captured_app_log
from state_snapshot_fakes import MemoryStore
from test_openclaw_release_backoff import Clock

type Settlement = tuple[str, UUID, UUID] | tuple[str, UUID, UUID, str]


@pytest.fixture(autouse=True)
def connector_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a connector owner tears a free transfer down; a test that needs another role sets it itself."""
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", "connector")


@pytest.fixture(autouse=True)
def woken(monkeypatch: pytest.MonkeyPatch) -> list[AgentRecord]:
    """The agents a finished cleanup wakes; the real wake would start the native dispatcher."""
    agents: list[AgentRecord] = []
    monkeypatch.setattr(service, "wake_agent_lanes", agents.append)
    return agents


@pytest.fixture
def settlements(monkeypatch: pytest.MonkeyPatch) -> list[Settlement]:
    """The calls that settle an intent, in order: complete, retry (with its error) or defer."""
    calls: list[Settlement] = []

    async def complete(agent_id: UUID, request_id: UUID) -> None:
        calls.append(("complete", agent_id, request_id))

    async def retry(agent_id: UUID, request_id: UUID, error: str) -> None:
        calls.append(("retry", agent_id, request_id, error))

    async def defer(agent_id: UUID, request_id: UUID) -> None:
        calls.append(("defer", agent_id, request_id))

    monkeypatch.setattr(service.cleanup, "complete", complete)
    monkeypatch.setattr(service.cleanup, "retry", retry)
    monkeypatch.setattr(service.cleanup, "defer", defer)
    return calls


def queued(monkeypatch: pytest.MonkeyPatch, *items: TransferCleanupRecord) -> list[bool]:
    """Serve ``items`` as the due queue; the result records the ``connector`` flag of every read."""
    reads: list[bool] = []

    async def due(*, connector: bool) -> list[TransferCleanupRecord]:
        reads.append(connector)
        return list(items)

    monkeypatch.setattr(service.cleanup, "due", due)
    return reads


@pytest.mark.parametrize(
    ("outcome", "settled"),
    [
        ("container_removal_failed", ("retry", "container_removal_failed")),
        ("connector_cleanup_pending", ("retry", "connector_cleanup_pending")),
        (SnapshotDeleteError("storage failed"), ("retry", "snapshot_delete_failed")),
        (OSError("disk failed"), ("retry", "OSError")),
        (MemoryError(), ("retry", "MemoryError")),
        (ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2"), ("retry", "ClientError")),
        (StorageAccountingUnavailableError(), ("retry", "StorageAccountingUnavailableError")),
        (SkillReplacementBlockedError("it is in use"), ("retry", "SkillReplacementBlockedError")),
        ("docker_unavailable", ("defer",)),
        (WorkspaceLockTimeoutError("workspace busy"), ("defer",)),
        (DockerBusyError(), ("defer",)),
        (SnapshotBusyError("snapshot busy"), ("defer",)),
        (OpenClawUpdateInProgressError(), ("defer",)),
    ],
)
async def test_contention_defers_an_intent_and_a_failure_retries_it(
    monkeypatch: pytest.MonkeyPatch, settlements: list[Settlement], outcome: str | Exception, settled: tuple[str, ...]
) -> None:
    # Given a due item whose attempt ends one way.
    item = TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.FREE)
    _ = queued(monkeypatch, item)

    async def attempt(_item: TransferCleanupRecord) -> str | None:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(service, "complete_cleanup", attempt)
    # When the pass settles it.
    assert await service.reconcile_transfer_cleanup() is True
    # Then contention waits without spending an attempt, while a real failure counts and backs off.
    kind, *error = settled
    assert settlements == [(kind, item.agent_id, item.transfer_request_id, *error)]


async def test_missing_docker_cannot_complete_recorded_container_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.FREE)
    agent = AgentRecord(id=item.agent_id, name="Retained", creator_id=uuid4(), container_id="owned-container")

    async def claimable(_agent_id: object, _request_id: object) -> bool:
        return True

    async def allowed(_id: object) -> None:
        return None

    async def get(_id: object) -> AgentRecord:
        return agent

    monkeypatch.setattr(service.agent_manager, "_agent_dir", lambda _id: tmp_path / str(item.agent_id))
    monkeypatch.setattr(service.agent_manager, "docker_client", None)
    monkeypatch.setattr(service.cleanup, "claimable", claimable)
    monkeypatch.setattr(service, "assert_no_active_run", allowed)
    monkeypatch.setattr(service.agent_dao, "get", get)
    assert await service.complete_cleanup(item) == "docker_unavailable"


@pytest.mark.parametrize(
    "failure", [DbError("database failed"), RuntimeError("runtime failed"), LookupError("nobody expected this one")]
)
async def test_item_and_settlement_failures_do_not_abort_remaining_items(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    # Given two queued items, with a failed first operation and failed settlement persistence.
    items = [TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.FREE) for _ in range(2)]
    visited: list[TransferCleanupRecord] = []
    attempts: list[object] = []
    _ = queued(monkeypatch, *items)

    async def complete(item: TransferCleanupRecord) -> str | None:
        visited.append(item)
        if item == items[0]:
            raise failure
        return None

    async def retry(agent_id: object, _request_id: object, _error: str) -> None:
        attempts.append(agent_id)
        raise failure

    monkeypatch.setattr(service, "complete_cleanup", complete)
    monkeypatch.setattr(service.cleanup, "retry", retry)
    # When the heartbeat reconciles this batch.
    assert await service.reconcile_transfer_cleanup() is True
    # Then the second item is still reached despite both first-item failures.
    assert visited == items
    assert attempts == [items[0].agent_id]


async def test_unavailable_queue_does_not_abort_heartbeat_or_count_as_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a temporarily unavailable cleanup queue.
    async def unavailable(*, connector: bool) -> list[TransferCleanupRecord]:
        raise DbError("queue unavailable")

    monkeypatch.setattr(service.cleanup, "due", unavailable)
    # When the heartbeat reaches cleanup, Then it returns normally, without claiming a finished pass.
    assert await service.reconcile_transfer_cleanup() is False


async def test_contended_workspace_is_deferred_without_waiting_or_spending_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settlements: list[Settlement]
) -> None:
    # Given a real flock held by an in-flight workspace writer.
    item = TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.FREE)
    locks = tmp_path / "_setup_locks"
    locks.mkdir()
    _ = queued(monkeypatch, item)
    monkeypatch.setattr(service.agent_manager, "_agent_dir", lambda _id: tmp_path / str(item.agent_id))
    with (locks / f"{item.agent_id}.lock").open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # When cleanup encounters the busy workspace.
        with anyio.fail_after(1):
            await service.reconcile_transfer_cleanup()
    # Then the item waits for a later pass instead of blocking the batch or spending an attempt.
    assert settlements == [("defer", item.agent_id, item.transfer_request_id)]


class RecordingStore(MemoryStore):
    """An S3 primary that records a finished prefix deletion among the cleanup's other steps."""

    def __init__(self, events: list[object], objects: Mapping[str, bytes]) -> None:
        super().__init__(objects)
        self.events: list[object] = events

    @override
    async def delete_tree(self, key: str) -> None:
        await super().delete_tree(key)
        self.events.append("delete snapshots")


type SnapshotTransfer = tuple[TransferCleanupRecord, list[object], RecordingStore, Path]


@pytest.fixture
def snapshot_transfer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SnapshotTransfer:
    """A free transfer's queued cleanup that reaches the credential scrub; each later step is recorded in order."""
    item = TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.FREE)
    agent = AgentRecord(id=item.agent_id, name="Moved", creator_id=uuid4())
    agent_dir = tmp_path / "agents" / str(item.agent_id)
    events: list[object] = []
    store = RecordingStore(events, {f"{agent_prefix(agent.id)}snapshot": b"archive", f"{uuid4()}/AGENTS.md": b"kept"})

    async def claimable(_agent_id: object, _request_id: object) -> bool:
        return True

    async def allowed(_id: object) -> None:
        return None

    async def get(_id: object) -> AgentRecord:
        return agent

    async def removed(_agent: AgentRecord) -> bool:
        return True

    async def transfer_row(_id: object) -> SimpleNamespace:
        return SimpleNamespace(source_tenant_id=uuid4())

    @asynccontextmanager
    async def no_tools() -> AsyncGenerator[SimpleNamespace]:
        async def fetchall(_query: str, _params: object) -> list[object]:
            return []

        yield SimpleNamespace(fetchall=fetchall)

    def scrub(_agent_dir: Path, *, source_secrets: SecretCopies, **_options: object) -> None:
        events.append("scrub")

    async def no_rows(_agent_id: object, _agent_dir: Path, _store: object) -> None:
        return None

    async def no_models(*, tenant_id: object) -> list[LLMModelRecord]:
        return []

    async def detach(*, db_obj: AgentRecord, obj_in: object) -> AgentRecord:
        events.append("detach")
        return db_obj

    async def complete(_agent_id: object, _request_id: object) -> None:
        events.append("complete")

    async def retry(_agent_id: object, _request_id: object, error: str) -> None:
        events.append(("retry", error))

    async def defer(_agent_id: object, _request_id: object) -> None:
        events.append("defer")

    _ = queued(monkeypatch, item)
    monkeypatch.setattr(service.agent_manager, "_agent_dir", lambda _id: agent_dir)
    monkeypatch.setattr(service.agent_manager, "remove_container", removed)
    monkeypatch.setattr(service.cleanup, "claimable", claimable)
    monkeypatch.setattr(service.cleanup, "complete", complete)
    monkeypatch.setattr(service.cleanup, "retry", retry)
    monkeypatch.setattr(service.cleanup, "defer", defer)
    monkeypatch.setattr(service, "assert_no_active_run", allowed)
    monkeypatch.setattr(service.agent_dao, "get", get)
    monkeypatch.setattr(service.agent_dao, "update", detach)
    monkeypatch.setattr(service.company_transfer_dao, "get", transfer_row)
    monkeypatch.setattr(service, "connection_ctx", no_tools)
    monkeypatch.setattr(service.llm_model_dao, "list_readable", no_models)
    monkeypatch.setattr(service, "stop_free_transfer_connectors", allowed)
    monkeypatch.setattr(service, "scrub_credentials", scrub)
    monkeypatch.setattr(service, "record_own_changes", no_rows)
    monkeypatch.setattr(service, "invalidate_agent_context", allowed)
    monkeypatch.setattr(workspace_mirror, "get_storage_backend", lambda: store)
    return item, events, store, agent_dir


async def test_transfer_cleanup_deletes_the_agents_snapshots_after_the_scrub(
    snapshot_transfer: SnapshotTransfer,
) -> None:
    # Given a queued transfer cleanup and the agent's snapshots of its old tenant.
    item, events, store, _agent_dir = snapshot_transfer
    # When the cleanup runs.
    _ = await service.reconcile_transfer_cleanup()
    # Then the snapshots go after the credentials are scrubbed and before the agent is detached and the item done.
    assert events == ["scrub", "delete snapshots", "detach", "complete"]
    assert not any(key.startswith(agent_prefix(item.agent_id)) for key in store.objects)
    assert len(store.objects) == 1


async def test_no_copy_of_the_whole_folder_is_left_that_the_engine_would_put_back(
    snapshot_transfer: SnapshotTransfer,
) -> None:
    # Given the folder as it was before the agent got a new container, with one in it that the guest has closed, and
    # what a failed upgrade has left for a person.
    item, events, _store, agent_dir = snapshot_transfer
    recovery, upgrade = (snapshot_path(agent_dir, run_id) for run_id in (recovery_snapshot_id(item.agent_id), uuid4()))
    for snapshot in (recovery, upgrade):
        (snapshot / "workspace").mkdir(parents=True)
        _ = (snapshot / "workspace/notes.md").write_text("a key")
        (snapshot / "workspace").chmod(0o500)
    # When the cleanup runs.
    _ = await service.reconcile_transfer_cleanup()
    # Then only the one that a later start could put back is gone.
    assert (recovery.exists(), upgrade.exists()) == (False, True)
    assert events[-1] == "complete"


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks into any folder")
async def test_a_copy_of_the_whole_folder_that_nobody_can_look_for_leaves_the_transfer_cleanup_pending(
    snapshot_transfer: SnapshotTransfer,
) -> None:
    # Given a folder for these copies that the engine may not look into.
    item, events, _store, agent_dir = snapshot_transfer
    snapshots = snapshot_path(agent_dir, recovery_snapshot_id(item.agent_id)).parent
    snapshots.mkdir(mode=0, parents=True)
    # When the cleanup runs, Then it does not take that for a folder without one.
    _ = await service.reconcile_transfer_cleanup()
    snapshots.chmod(0o700)
    assert events == ["scrub", ("retry", "PermissionError")]


async def test_a_prompt_has_no_text_from_before_the_scrub(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent whose files were read for a prompt a moment ago.
    item, events, _store, _agent_dir = snapshot_transfer

    async def forget(agent_id: UUID) -> None:
        events.append(("forget", agent_id))

    monkeypatch.setattr(service, "invalidate_agent_context", forget)
    # When the cleanup runs, Then the next prompt reads them again, as they are after the scrub.
    _ = await service.reconcile_transfer_cleanup()
    assert events[:2] == ["scrub", ("forget", item.agent_id)]


@pytest.mark.parametrize(("attempts", "is_patient"), [(0, True), (7, True), (8, False), (100, False)])
async def test_only_the_first_attempts_wait_for_what_may_pass(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch, attempts: int, is_patient: bool
) -> None:
    # Given a cleanup that has already failed some times.
    item, _events, _store, _agent_dir = snapshot_transfer
    _ = queued(monkeypatch, replace(item, attempts=attempts))
    patience: list[bool] = []

    def scrub(
        _agent_dir: Path,
        *,
        source_secrets: SecretCopies,
        elsewhere: Callable[[SecretCopies, IsolatedCalls], None],
        **_options: object,
    ) -> None:
        elsewhere(source_secrets, IsolatedCalls())

    def clean(*_arguments: object, is_patient: bool) -> None:
        patience.append(is_patient)

    monkeypatch.setattr(service, "scrub_credentials", scrub)
    monkeypatch.setattr(service, "clean_elsewhere", clean)
    # When the cleanup runs again.
    _ = await service.reconcile_transfer_cleanup()
    # Then it is no longer patient after eight failures, which is some 20 minutes.
    assert patience == [is_patient]


async def test_a_long_scrub_does_not_make_the_loop_look_stuck(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a guest with a database so large that its scrub outlasts the budget of a pass.
    _item, events, _store, _agent_dir = snapshot_transfer
    now = [0.0]
    progress = LoopProgress(service.PROGRESS_BUDGET_SECONDS, lambda: now[0])
    stale: list[bool] = []

    def scrub(_agent_dir: Path, *, source_secrets: SecretCopies, **_options: object) -> None:
        now[0] += 2 * service.PROGRESS_BUDGET_SECONDS
        stale.append(progress.stale())

    monkeypatch.setattr(service, "loop_progress", lambda: progress)
    monkeypatch.setattr(service, "scrub_credentials", scrub)
    # When the cleanup runs.
    _ = await service.reconcile_transfer_cleanup()
    # Then readiness never sees the loop as stale, neither during the scrub nor right after it.
    assert (stale, progress.stale()) == ([False], False)
    assert events[-1] == "complete"


@pytest.mark.parametrize("choice", TransferChoice)
async def test_the_scrub_gets_the_keys_of_the_source_company(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch, choice: TransferChoice
) -> None:
    # Given a source company with an API key, a subscription, a row it turned off and one that no longer opens.
    item, events, _store, _agent_dir = snapshot_transfer
    source, target, box = uuid4(), uuid4(), get_settings().SECRET_KEY
    _ = queued(monkeypatch, replace(item, choice=choice))
    keys = ["sk-the-key-of-the-company", "xai-the-token-of-the-company", "sk-the-key-that-is-turned-off"]

    def row(sealed: str, auth_kind: str, *, enabled: bool = True) -> LLMModelRecord:
        return LLMModelRecord(uuid4(), "xai", "m", sealed, "m", source, auth_kind=auth_kind, enabled=enabled)

    def keyed(key: str, *, enabled: bool = True) -> LLMModelRecord:
        model = row("", "api_key", enabled=enabled)
        return replace(model, api_key_encrypted=seal_credential(key, model_key_context(source, model.id)))

    rows = [
        row("no-ciphertext", "grok_subscription"),
        row("no-ciphertext", "api_key"),
        row("", "api_key"),
        keyed(keys[0]),
        row(encrypt_data(keys[1], box), "chatgpt_subscription"),
        keyed(keys[2], enabled=False),
    ]

    async def transfer_row(_id: object) -> SimpleNamespace:
        return SimpleNamespace(source_tenant_id=source, target_tenant_id=target)

    async def readable(*, tenant_id: object) -> list[LLMModelRecord]:
        assert tenant_id == source
        return rows

    async def enabled(*, tenant_id: object) -> list[LLMModelRecord]:
        assert tenant_id == target
        return []

    def scrub(_agent_dir: Path, *, source_secrets: SecretCopies, **_options: object) -> None:
        events.append(source_secrets.without(" ".join([*keys, "sk-the-key-of-another"])))

    def read(model: LLMModelRecord) -> str:
        read_in.add(threading.get_ident())
        return get_model_api_key(model)

    read_in: set[int] = set()
    monkeypatch.setattr(service, "get_model_api_key", read)
    monkeypatch.setattr(service.company_transfer_dao, "get", transfer_row)
    monkeypatch.setattr(service.llm_model_dao, "list_readable", readable)
    monkeypatch.setattr(service.llm_model_dao, "list_enabled", enabled)
    monkeypatch.setattr(service.agent_manager, "write_guest_config", lambda _agent, **_config: None)
    monkeypatch.setattr(service, "scrub_credentials", scrub)
    # When the cleanup runs.
    with captured_app_log() as log:
        _ = await service.reconcile_transfer_cleanup()
    # Then the scrub knows each key that can be read, the cleanup is done, and no key is in the log.
    assert events[0] == f"{MARKER} {MARKER} {MARKER} sk-the-key-of-another"
    assert events[-1] == "complete"
    assert [place for place, key in enumerate(keys) if key in "".join(log)] == []
    assert str(rows[0].id) in "".join(log)
    # And the event loop did not wait for that, however long a key is.
    assert threading.get_ident() not in read_in


@pytest.mark.parametrize("role", ["worker", "connector"])
async def test_a_paid_transfer_writes_the_catalog_of_the_target_company_into_the_guest_config(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    # Given a paid transfer whose target company lists a keyed row, a keyless row and a subscription row.
    item, _events, _store, _agent_dir = snapshot_transfer
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", role)
    target = uuid4()

    def listed(auth_kind: str, key: str) -> LLMModelRecord:
        return LLMModelRecord(uuid4(), "openai", "m", key, "m", tenant_id=target, auth_kind=auth_kind)

    keyed = listed("api_key", "sealed")
    written: list[tuple[LLMModelRecord, ...]] = []
    _ = queued(monkeypatch, replace(item, choice=TransferChoice.PAID))

    async def transfer_row(_id: object) -> SimpleNamespace:
        return SimpleNamespace(source_tenant_id=uuid4(), target_tenant_id=target)

    async def enabled(*, tenant_id: object) -> list[LLMModelRecord]:
        assert tenant_id == target
        return [keyed, listed("api_key", ""), listed("chatgpt_subscription", "sealed")]

    def write(_agent: AgentRecord, *, primary: object, fallback: object, catalog: tuple[LLMModelRecord, ...]) -> None:
        written.append(catalog)

    monkeypatch.setattr(service.company_transfer_dao, "get", transfer_row)
    monkeypatch.setattr(service.llm_model_dao, "list_enabled", enabled)
    monkeypatch.setattr(service.agent_manager, "write_guest_config", write)
    # When the cleanup rewrites the guest's configuration, in a process with or without the connector role.
    _ = await service.reconcile_transfer_cleanup()
    # Then it carries the key of the keyed row only.
    assert written == [(keyed,)]


async def test_a_completed_cleanup_wakes_the_agent_after_the_workspace_lock(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a queued cleanup whose agent has a lane waiting out a release backoff.
    item, events, _store, agent_dir = snapshot_transfer
    pacing = backoff.ReleaseBackoff(Clock())
    monkeypatch.setattr(service, "release_backoff", pacing)
    lane = LaneKey(item.agent_id, "thread")
    _ = pacing.released(lane)
    detached: list[AgentRecord] = []
    wakes: list[tuple[AgentRecord, bool]] = []

    async def detach(*, db_obj: AgentRecord, obj_in: object) -> AgentRecord:
        events.append("detach")
        detached.append(replace(db_obj))
        return detached[-1]

    def wake(agent: AgentRecord) -> None:
        # flock conflicts between two opens of one file, so this succeeds only once the cleanup released the workspace.
        with (agent_dir.parent / "_setup_locks" / f"{agent_dir.name}.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wakes.append((agent, pacing.waiting(lane)))

    monkeypatch.setattr(service.agent_dao, "update", detach)
    monkeypatch.setattr(service, "wake_agent_lanes", wake)
    # When the cleanup completes.
    _ = await service.reconcile_transfer_cleanup()
    # Then the detached agent is woken once, its lanes already forgotten, with the workspace free.
    assert events == ["scrub", "delete snapshots", "detach", "complete"]
    assert [(agent is detached[0], waiting) for agent, waiting in wakes] == [(True, False)]


@pytest.mark.parametrize(("failure", "settled"), [("busy", "defer"), ("storage", ("retry", "snapshot_delete_failed"))])
async def test_a_busy_or_failed_snapshot_deletion_leaves_the_transfer_cleanup_pending(
    snapshot_transfer: SnapshotTransfer, woken: list[AgentRecord], failure: str, settled: str | tuple[str, str]
) -> None:
    # Given a snapshot of the agent in progress, or storage failing to delete.
    _item, events, store, agent_dir = snapshot_transfer
    before = dict(store.objects)
    if failure == "storage":
        store.failures["delete"] = ClientError({"Error": {"Code": "InternalError", "Message": "S3"}}, "DeleteObjects")
    lock = agent_dir.parent / "_setup_locks" / f"{agent_dir.name}.snapshot.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("a+b") as held:
        if failure == "busy":
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # When the cleanup runs.
        _ = await service.reconcile_transfer_cleanup()
    # Then the item stays pending, waiting for a later pass or backing off under its error, with the agent still
    # attached, the snapshots kept and no lane woken.
    assert events == ["scrub", settled]
    assert store.objects == before
    assert woken == []


@pytest.mark.parametrize(("role", "connector"), [("api", False), ("worker", False), ("connector", True), ("all", True)])
async def test_the_queue_read_asks_only_for_the_work_the_role_can_finish(
    monkeypatch: pytest.MonkeyPatch, role: str, connector: bool
) -> None:
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", role)
    reads = queued(monkeypatch)
    assert await service.reconcile_transfer_cleanup() is True
    assert reads == [connector]


@pytest.mark.parametrize(("role", "torn_down"), [("api", False), ("worker", False), ("connector", True), ("all", True)])
async def test_only_a_process_that_can_attest_connector_shutdown_tears_down_a_kicked_free_transfer(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch, role: str, torn_down: bool
) -> None:
    # Given a free transfer's post-commit kick in a process with this role.
    item, events, _store, agent_dir = snapshot_transfer
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", role)
    removals: list[AgentRecord] = []

    async def removed(agent: AgentRecord) -> bool:
        removals.append(agent)
        return True

    async def claimable(_agent_id: object, _request_id: object) -> bool:
        events.append("claimable")
        return True

    monkeypatch.setattr(service.agent_manager, "remove_container", removed)
    monkeypatch.setattr(service.cleanup, "claimable", claimable)
    # When the kick runs.
    assert await service.reconcile_transfer_cleanup([item]) is True
    # Then a process that cannot attest the connector owner's shutdown touches nothing: no workspace lock, no
    # database read, no Docker removal, and no attempt or deferral recorded.
    assert [agent.id for agent in removals] == ([item.agent_id] if torn_down else [])
    assert events == (["claimable", "scrub", "delete snapshots", "detach", "complete"] if torn_down else [])
    assert (agent_dir.parent / "_setup_locks").exists() == torn_down


async def test_a_kick_runs_exactly_the_intents_it_was_given_and_never_reads_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a queue holding another intent, and a kick for one that its transaction produced.
    kicked = TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.PAID)
    reads = queued(monkeypatch, TransferCleanupRecord(uuid4(), uuid4(), TransferChoice.PAID))
    visited: list[TransferCleanupRecord] = []

    async def complete(item: TransferCleanupRecord) -> str | None:
        visited.append(item)
        return None

    monkeypatch.setattr(service, "complete_cleanup", complete)
    # When the kick runs.
    assert await service.reconcile_transfer_cleanup([kicked]) is True
    # Then only its own intent was attempted.
    assert visited == [kicked]
    assert reads == []


async def test_concurrent_kick_and_queue_passes_over_one_intent_tear_it_down_once_and_spend_no_attempt(
    snapshot_transfer: SnapshotTransfer, monkeypatch: pytest.MonkeyPatch, woken: list[AgentRecord]
) -> None:
    # Given a kick and two queue passes (the heartbeat child and the connector loop) over one free intent, whose
    # winner holds the real workspace lock while its Docker work is in flight.
    item, events, _store, _agent_dir = snapshot_transfer
    entered = anyio.Event()
    release = anyio.Event()
    both_lost = anyio.Event()
    removals: list[AgentRecord] = []

    async def gated_removal(agent: AgentRecord) -> bool:
        removals.append(agent)
        entered.set()
        await release.wait()
        return True

    async def defer(_agent_id: object, _request_id: object) -> None:
        events.append("defer")
        if events.count("defer") == 2:
            both_lost.set()

    async def release_once_both_losers_deferred() -> None:
        with anyio.fail_after(5):
            await entered.wait()
            await both_lost.wait()
        release.set()

    monkeypatch.setattr(service.agent_manager, "remove_container", gated_removal)
    monkeypatch.setattr(service.cleanup, "defer", defer)
    # When the three passes run at once.
    async with anyio.create_task_group() as group:
        group.start_soon(service.reconcile_transfer_cleanup, [item])
        group.start_soon(service.reconcile_transfer_cleanup)
        group.start_soon(service.reconcile_transfer_cleanup)
        group.start_soon(release_once_both_losers_deferred)
    # Then exactly one of them tore the transfer down and completed it, and the others waited without a retry.
    assert [agent.id for agent in removals] == [item.agent_id]
    assert events.count("defer") == 2
    assert events.count("complete") == 1
    assert not [event for event in events if isinstance(event, tuple)]
    assert [agent.id for agent in woken] == [item.agent_id]
