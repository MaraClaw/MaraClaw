import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import pytest
from cryptography.exceptions import InvalidTag
from fastapi import HTTPException
from psycopg_pool import PoolTimeout
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.test_whatsapp_personal_diagnostics import connection
from tests.test_whatsapp_personal_integration import connected, target_for

from app.config import get_settings
from app.dao.user_dao import user_dao
from app.dao.whatsapp_personal_auth_dao import AuthMutation, write_auth
from app.dao.whatsapp_personal_dao import candidates, claim, get_personal, reaped
from app.dao.whatsapp_personal_runtime_dao import RETRY_DELAYS, runtime_for
from app.db.errors import DbError, PoolCheckoutTimeoutError, QueryCanceledError
from app.db.pool import close_pool, init_pool
from app.db.session import transaction
from app.records.outbound_plan import OutboundChunk
from app.records.whatsapp_personal import PersonalConnection, PersonalRuntime
from app.services.channels import (
    whatsapp_personal_child as child_module,
    whatsapp_personal_events as events,
    whatsapp_personal_journal as journal,
    whatsapp_personal_media_reader as media_reader,
)
from app.services.channels.whatsapp_personal_child import run_child, spawn_child
from app.services.channels.whatsapp_personal_control import disconnect, start
from app.services.channels.whatsapp_personal_events import handle_frame
from app.services.channels.whatsapp_personal_journal import PersonalSendPendingError
from app.services.channels.whatsapp_personal_protocol import Closed

__all__ = ["channel_db", "connection", "receipt_db"]

_LEAKS = (
    "DATABASE_URL",
    "JWT_SECRET_KEY",
    "PLATFORM_ADMIN_PASSWORD",
    "OPENAI_API_KEY",
    "NODE_OPTIONS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "MARACLAW_CANARY",
    "HOME",
)


async def test_child_process_receives_only_executable_lookup_environment(monkeypatch):
    # Given engine secrets and runtime-altering variables in the parent process environment.
    for name in _LEAKS:
        monkeypatch.setenv(name, "leak")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    # When the real spawn seam starts a process that reports its actual environment.
    with anyio.fail_after(10):
        process = await spawn_child((sys.executable, "-c", "import json,os;print(json.dumps(dict(os.environ)))"))
        async with process:
            assert process.stdout is not None
            raw = b""
            try:
                while True:
                    raw += await process.stdout.receive()
            except anyio.EndOfStream:
                pass
            await process.wait()
    child_env = json.loads(raw)
    # Then only the executable search path crosses the boundary.
    assert child_env["PATH"] == "/usr/bin:/bin"
    assert not set(_LEAKS) & set(child_env)


async def test_child_process_receives_the_worker_heap_ceiling_as_a_flag(monkeypatch):
    # Given an operator-chosen heap ceiling.
    monkeypatch.setattr(get_settings(), "WHATSAPP_PERSONAL_WORKER_HEAP_MB", 96)
    # When the real spawn seam starts a process that reports its arguments.
    script = "import json,sys;print(json.dumps(sys.argv[1:]))"
    with anyio.fail_after(10):
        process = await spawn_child((sys.executable, "-c", script))
        async with process:
            assert process.stdout is not None
            raw = b""
            try:
                while True:
                    raw += await process.stdout.receive()
            except anyio.EndOfStream:
                pass
            await process.wait()
    # Then the bridge learns its ceiling from one flag; the environment boundary stays with the test above.
    assert json.loads(raw) == ["--worker-heap-mb=96"]


async def test_non_ascii_child_token_fails_closed_without_crashing_supervisor(channel_db):
    # Given a claimed connection whose child answers with a non-ASCII token.
    f = channel_db
    async with transaction(f.db.first):
        await start(f.config.agent_id, f.db.user.id, None)
        owner = await claim(f.config.id)
        assert owner is not None
    script = (
        "import json,sys\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'type':'ready','id':'r','token':'t\\u00f6ken'}),flush=True)\n"
    )
    # When run_child consumes the malformed frame.
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with anyio.fail_after(10):
            await run_child(owner, (sys.executable, "-u", "-c", script))
    finally:
        await close_pool()
    # Then only that connection fails closed and the exception never reaches the manager.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        assert row is not None
        assert row.state == "failed"
        assert row.error_code == "transport_failed"
        assert row.claim_token is None
        assert not row.desired


async def test_stale_child_closed_does_not_cancel_queued_relink(channel_db):
    # Given a claimed child whose connection was relinked while it was still alive.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await start(owner.agent_id, f.db.user.id, owner.generation, relink=True)
        relinked = await get_personal(owner.agent_id)
        assert relinked is not None
        assert relinked.generation != owner.generation
        assert relinked.desired
    # When the old child reports that it was logged out.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed(type="closed", id="closed", token="test", reason="logged_out"))
    # Then the queued relink keeps its generation and desire, and the exact reap still restarts it.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        assert row is not None
        assert row.desired
        assert row.generation == relinked.generation
        assert row.error_code is None
        assert await reaped(owner)
        row = await get_personal(owner.agent_id)
        assert row is not None
        assert row.state == "pending"
        assert row.claim_token is None


async def test_current_child_closed_logged_out_revokes_and_purges(channel_db):
    # Given the current claimed child for the current generation.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
    # When that child reports a server-side logout.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed(type="closed", id="closed", token="test", reason="logged_out"))
    # Then the connection is revoked with the logged-out reason pending the physical reap.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        assert row is not None
        assert not row.desired
        assert row.generation != owner.generation
        assert row.purge_requested
        assert row.error_code == "logged_out"
        assert row.state == "disconnecting"


_CRASH = "import sys\nsys.stdin.readline()\nsys.exit(3)\n"
# What the bridge does when its SDK worker runs out of memory: a failure diagnostic, then a failing exit status.
_WORKER_OOM = (
    "import json,sys\n"
    "token=json.loads(sys.stdin.readline())['token']\n"
    "print(json.dumps({'type':'diagnostic','id':'oom','token':token,'stage':'worker_exit','event':'failure'}),flush=True)\n"
    "sys.exit(1)\n"
)
_MALFORMED = (
    "import sys\n"
    "sys.stdin.readline()\n"
    "print('{not json', flush=True)\n"
    "for line in sys.stdin:\n"
    "    if '\"shutdown\"' in line:\n"
    "        break\n"
)


@pytest.mark.parametrize(
    "script", [_CRASH, _MALFORMED, _WORKER_OOM], ids=["nonzero_exit", "malformed_frame", "worker_oom"]
)
async def test_transient_child_failure_keeps_paired_credentials_and_waits_for_retry(channel_db, script):
    # Given a paired, claimed connection with stored credentials.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    # When the real bridge process dies with a non-zero exit or writes a malformed frame.
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with anyio.fail_after(10):
            await run_child(owner, (sys.executable, "-u", "-c", script))
    finally:
        await close_pool()
    # Then credentials and desire survive, the connection waits in reconnecting, and no claim beats retry_at.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        waiting = {candidate.config_id for candidate in await candidates()}
        reclaimed = await claim(owner.config_id)
    assert row is not None
    assert row.state == "reconnecting"
    assert row.desired
    assert row.claim_token is None
    assert row.generation == owner.generation
    assert row.account_id == owner.account_id
    assert row.error_code is None
    assert stored == 1
    assert runtime.reconnect_attempts == 1
    assert runtime.retry_at is not None
    assert runtime.retry_at > datetime.now(UTC)
    assert owner.config_id not in waiting
    assert reclaimed is None


async def test_repeated_worker_oom_is_paced_by_the_durable_budget_and_never_revokes_credentials(channel_db):
    # Given a paired, claimed connection with stored credentials whose bridge worker keeps running out of memory.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    current = owner
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        for attempt, delay in enumerate(RETRY_DELAYS, start=1):
            before = datetime.now(UTC)
            with anyio.fail_after(10):
                await run_child(current, (sys.executable, "-u", "-c", _WORKER_OOM))
            async with transaction(f.db.second):
                runtime = await runtime_for(owner.config_id)
                waiting = {candidate.config_id for candidate in await candidates()}
                stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
                gated = await claim(owner.config_id)
                # Then each death is charged once with its escalating delay, and nothing respawns before it passes.
                assert runtime.reconnect_attempts == attempt
                assert runtime.retry_at is not None
                assert delay <= (runtime.retry_at - before).total_seconds() < delay + 5
                assert owner.config_id not in waiting
                assert gated is None
                assert stored == 1
                await f.db.second.execute(
                    "UPDATE channel_configs SET extra_config=jsonb_set(extra_config::jsonb,"
                    "'{whatsapp_runtime,retry_at}',to_jsonb(now()-interval '1 second'))::json"
                )
                reclaimed = await claim(owner.config_id)
            assert reclaimed is not None
            current = reclaimed
        # When the budget is spent and the next worker dies the same way.
        with anyio.fail_after(10):
            await run_child(current, (sys.executable, "-u", "-c", _WORKER_OOM))
    finally:
        await close_pool()
    # Then the connection pauses with its credentials kept for the owner's explicit restart, never purged.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        waiting = await candidates()
    assert row is not None
    assert not row.desired
    assert row.state == "paused"
    assert row.error_code == "transport_failed"
    assert row.account_id == owner.account_id
    assert stored == 1
    assert waiting == []


async def test_bridge_transport_close_keeps_credentials_and_claim_until_reap(channel_db):
    # Given a paired, claimed connection with stored credentials.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    # When the bridge spends its in-process reconnects and reports a transport close.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed(type="closed", id="closed", token="test", reason="transport_failed"))
    # Then the generation, desire and credentials survive and the exact reap leaves a gated reconnect.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        assert await reaped(owner)
        reaped_row = await get_personal(owner.agent_id)
        reclaimed = await claim(owner.config_id)
        runtime = await runtime_for(owner.config_id)
    assert row is not None
    assert row.state == "reconnecting"
    assert row.claim_token == owner.claim_token
    assert row.generation == owner.generation
    assert row.desired
    assert not row.purge_requested
    assert row.error_code is None
    assert stored == 1
    assert reaped_row is not None
    assert reaped_row.state == "reconnecting"
    assert reaped_row.claim_token is None
    assert reclaimed is None
    assert runtime.reconnect_attempts == 1


async def test_lost_owner_authorization_transport_close_is_never_retried(channel_db):
    # Given a paired, claimed connection whose owner is then deactivated.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    async with transaction(f.db.second):
        user = await user_dao.get_with_identity(owner.owner_id, fresh=True)
        assert user is not None
        await user_dao.update(db_obj=user, obj_in={"is_active": False})
    # When the bridge reports a transport close for that owner.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed(type="closed", id="closed", token="test", reason="transport_failed"))
    # Then the shared code still takes today's terminal path: revoked, paused on reap, no retry budget charged.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
    assert row is not None
    assert not row.desired
    assert row.generation != owner.generation
    assert row.state == "disconnecting"
    assert row.error_code == "transport_failed"
    assert runtime == PersonalRuntime()


@pytest.mark.parametrize(
    ("error", "paired", "consulted", "purged"),
    [
        (RuntimeError("unclassified"), True, False, False),
        # Malformed frames are a bridge defect or version skew, never proof the account is gone: retried.
        (ValueError("malformed frame"), True, True, False),
        (BrokenPipeError("broken pipe"), True, True, False),
        # An unpaired attempt has nothing to keep, so a transient cause still fails it.
        (ValueError("malformed frame"), False, True, True),
        # Lost owner authorization shares transport_failed but is classified by its cause and never retried.
        (HTTPException(401), True, False, True),
    ],
    ids=["unclassified", "malformed_paired", "broken_pipe_paired", "malformed_unpaired", "owner_lost"],
)
async def test_child_errors_are_classified_by_cause(monkeypatch, error, paired, consulted, purged):
    # Given a claimed connection whose initial credential read raises.
    connection = PersonalConnection(
        config_id=uuid4(),
        agent_id=uuid4(),
        tenant_id=uuid4(),
        owner_id=uuid4(),
        auth_epoch=uuid4(),
        generation=uuid4(),
        attempt_id=uuid4(),
        revision=1,
        state="pending",
        desired=True,
        created_at=datetime.now(UTC),
    )
    fail_connection = AsyncMock()
    interrupted = AsyncMock(return_value=paired)
    monkeypatch.setattr(child_module, "fail_connection", fail_connection)
    monkeypatch.setattr(child_module, "interrupted", interrupted)
    monkeypatch.setattr(child_module, "reaped", AsyncMock(return_value=True))
    monkeypatch.setattr(child_module, "read_auth", AsyncMock(side_effect=error))
    # When run_child handles it.
    if isinstance(error, RuntimeError):
        with pytest.raises(RuntimeError, match="unclassified"):
            await run_child(connection, ("unused",))
    else:
        await run_child(connection, ("unused",))
    # Then transient causes consult the durable retry budget, and only terminal outcomes purge credentials.
    if consulted:
        interrupted.assert_awaited_once_with(connection)
    else:
        interrupted.assert_not_awaited()
    if purged:
        fail_connection.assert_awaited_once_with(connection, "transport_failed")
    else:
        fail_connection.assert_not_awaited()


def _bridge(
    *frames: Mapping[str, object], then: Sequence[Mapping[str, object]] = (), exit_code: int | None = None
) -> str:
    """A scripted bridge: ``frames`` leave in one write, ``then`` once the parent has answered a request, then it ends."""

    def send(batch: Sequence[Mapping[str, object]], indent: str = "") -> str:
        code = f"sys.stdout.write(''.join(json.dumps({{**f, 'token': token}}) + chr(10) for f in {list(batch)!r}))"
        return f"{indent}{code}\n{indent}sys.stdout.flush()\n"

    script = "import json,sys\ntoken=json.loads(sys.stdin.readline())['token']\n" + (send(frames) if frames else "")
    if then:
        script += "for line in sys.stdin:\n    if '\"result\"' in line:\n" + send(then, "        ") + "        break\n"
    return script + (
        f"sys.exit({exit_code})\n"
        if exit_code is not None
        else "for line in sys.stdin:\n    if '\"shutdown\"' in line:\n        break\n"
    )


_GET = {"type": "auth_get", "id": "read-1", "category": "session", "ids": ["canary-key-id"]}
_LIST = {"type": "auth_list_ids", "id": "list-1", "category": "message-secret", "after": None, "limit": 64}
_SET = {"type": "auth_set", "id": "write-1", "batches": [{"category": "lid-mapping", "values": {"a": "1@lid"}}]}
_READ_OUTAGE_CLOSE = {
    "type": "closed",
    "id": "closed",
    "reason": "auth_read_unavailable",
    "operation": "auth_get",
    "request_id": "read-1",
}
_WRITE_CLOSE = {
    "type": "closed",
    "id": "closed",
    "reason": "auth_store_failed",
    "operation": "auth_set",
    "request_id": "write-1",
}
_TRANSPORT_CLOSE = {"type": "closed", "id": "closed", "reason": "transport_failed"}


def _outage_close(read: Mapping[str, object]) -> dict[str, object]:
    """The close a real bridge sends once the parent refuses, or never answers, this read."""
    return {**_READ_OUTAGE_CLOSE, "operation": read["type"], "request_id": read["id"]}


def _reconnected(log: Path) -> str:
    return (
        "import json,sys\n"
        "init=json.loads(sys.stdin.readline())\n"
        f"log=open({str(log)!r},'w')\n"
        "log.write(json.dumps({'type':'init','creds':init['creds']})+chr(10))\n"
        "log.flush()\n"
        "print(json.dumps({'type':'identity','id':'identity','token':init['token'],"
        "'account_id':'15550001@s.whatsapp.net','pn_jid':'15550001@s.whatsapp.net','lid_jid':'999@lid'}),flush=True)\n"
        "for line in sys.stdin:\n"
        "    frame=json.loads(line)\n"
        "    if frame['type']=='send':\n"
        "        log.write(json.dumps({'type':'send','command_id':frame['command_id']})+chr(10))\n"
        "        log.flush()\n"
        "        break\n"
    )


def _failing(error):
    async def fail(*_args):
        raise error

    return fail


async def _lapse_retry_gate(db):
    await db.execute(
        "UPDATE channel_configs SET extra_config=jsonb_set(extra_config::jsonb,"
        "'{whatsapp_runtime,retry_at}',to_jsonb(now()-interval '1 second'))::json"
    )


@pytest.mark.parametrize(
    ("frame", "patched"), [(_GET, "read_auth"), (_LIST, "list_auth_ids")], ids=["lookup", "enumeration"]
)
@pytest.mark.parametrize(
    "error", [PoolTimeout("pool busy"), QueryCanceledError()], ids=["pool_busy", "statement_timeout"]
)
async def test_temporary_key_read_failure_keeps_the_pairing_and_waits_for_a_durable_retry(
    channel_db, monkeypatch, frame, patched, error
):
    # Given a paired, claimed connection with stored credentials and a queued send.
    f = channel_db
    chunk = OutboundChunk(text="synthetic", key=uuid4())
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
        with pytest.raises(PersonalSendPendingError):
            await journal.enqueue(target_for(owner), chunk)
    monkeypatch.setattr(events, patched, _failing(error))
    monkeypatch.setattr(child_module, "has_pending", AsyncMock(return_value=False))
    # When the real bridge process asks for keys and the database cannot answer.
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with anyio.fail_after(10):
            await run_child(owner, (sys.executable, "-u", "-c", _bridge(frame, then=[_outage_close(frame)])))
    finally:
        await close_pool()
    # Then the pairing, its keys and the queued send survive and the connection waits out one charged retry.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        send = await f.db.second.fetchval(
            "SELECT state FROM whatsapp_personal_sends WHERE command_id=%(id)s", {"id": chunk.key}
        )
        waiting = {candidate.config_id for candidate in await candidates()}
        reclaimed = await claim(owner.config_id)
    assert row is not None
    assert row.state == "reconnecting"
    assert row.desired
    assert row.claim_token is None
    assert row.generation == owner.generation
    assert row.account_id == owner.account_id
    assert row.error_code is None
    assert stored == 1
    assert send == "pending"
    assert runtime.reconnect_attempts == 1
    assert runtime.retry_at is not None
    assert runtime.retry_at > datetime.now(UTC)
    assert owner.config_id not in waiting
    assert reclaimed is None


async def test_reconnect_after_a_key_read_outage_hands_the_same_credentials_to_a_new_bridge_and_delivers_the_send(
    channel_db, monkeypatch, tmp_path
):
    # Given a connection that was interrupted by a key lookup outage with a send still queued.
    f = channel_db
    chunk = OutboundChunk(text="synthetic", key=uuid4())
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
        with pytest.raises(PersonalSendPendingError):
            await journal.enqueue(target_for(owner), chunk)
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with monkeypatch.context() as outage:
            outage.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
            outage.setattr(child_module, "has_pending", AsyncMock(return_value=False))
            with anyio.fail_after(10):
                await run_child(owner, (sys.executable, "-u", "-c", _bridge(_GET, then=[_READ_OUTAGE_CLOSE])))
        async with transaction(f.db.second):
            await _lapse_retry_gate(f.db.second)
            current = await claim(owner.config_id)
        assert current is not None
        log = tmp_path / "bridge.jsonl"
        # When the retry gate opens and a new bridge connects with the stored credentials.
        with anyio.fail_after(10):
            await run_child(current, (sys.executable, "-u", "-c", _reconnected(log)))
    finally:
        await close_pool()
    # Then it receives the same credentials and the send that waited through the outage.
    assert [json.loads(line) for line in log.read_text().splitlines()] == [
        {"type": "init", "creds": "secret"},
        {"type": "send", "command_id": str(chunk.key)},
    ]


async def test_bridge_read_outage_close_keeps_credentials_and_claim_until_reap(channel_db):
    # Given a paired, claimed connection with stored credentials.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    # When the bridge reports that a key read got no answer.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed.model_validate({**_READ_OUTAGE_CLOSE, "token": "test"}))
    # Then the generation, desire and credentials survive and the exact reap leaves one charged, gated reconnect.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        assert await reaped(owner)
        reaped_row = await get_personal(owner.agent_id)
        reclaimed = await claim(owner.config_id)
        runtime = await runtime_for(owner.config_id)
    assert row is not None
    assert row.state == "reconnecting"
    assert row.claim_token == owner.claim_token
    assert row.generation == owner.generation
    assert row.desired
    assert not row.purge_requested
    assert row.error_code is None
    assert stored == 1
    assert reaped_row is not None
    assert reaped_row.state == "reconnecting"
    assert reaped_row.claim_token is None
    assert reclaimed is None
    assert runtime.reconnect_attempts == 1


async def test_lost_owner_authorization_read_outage_close_keeps_the_store_failure_path(channel_db):
    # Given a paired, claimed connection whose owner is then deactivated.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    async with transaction(f.db.second):
        user = await user_dao.get_with_identity(owner.owner_id, fresh=True)
        assert user is not None
        await user_dao.update(db_obj=user, obj_in={"is_active": False})
    # When the bridge reports a read outage for that owner.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed.model_validate({**_READ_OUTAGE_CLOSE, "token": "test"}))
    # Then it is never retried: revoked and purged as an auth store failure, with no retry budget charged.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
    assert row is not None
    assert not row.desired
    assert row.generation != owner.generation
    assert row.state == "disconnecting"
    assert row.error_code == "auth_store_failed"
    assert row.purge_requested
    assert runtime == PersonalRuntime()


async def test_unpaired_attempt_read_outage_close_keeps_the_store_failure_path(channel_db):
    # Given a claimed attempt that never paired.
    f = channel_db
    async with transaction(f.db.first):
        await start(f.config.agent_id, f.db.user.id, None)
        owner = await claim(f.config.id)
        assert owner is not None
    # When the bridge reports a read outage.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed.model_validate({**_READ_OUTAGE_CLOSE, "token": "test"}))
    # Then there is nothing to keep: the attempt is revoked as an auth store failure and no retry is charged.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
    assert row is not None
    assert not row.desired
    assert row.error_code == "auth_store_failed"
    assert runtime == PersonalRuntime()


async def test_failed_key_write_stays_terminal_even_when_the_bridge_then_dies(channel_db, monkeypatch):
    # Given a paired, claimed connection whose key write fails while the bridge dies right after sending it.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    monkeypatch.setattr(events, "write_auth_batch", _failing(DbError("write failed")))
    # When the run ends with both the write failure and the dead bridge.
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with anyio.fail_after(10):
            await run_child(owner, (sys.executable, "-u", "-c", _bridge(_SET, exit_code=3)))
    finally:
        await close_pool()
    # Then the failure stays terminal: purged as an auth store failure, never revived as a transport retry.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        waiting = await candidates()
    assert row is not None
    assert row.state == "failed"
    assert row.error_code == "auth_store_failed"
    assert not row.desired
    assert stored == 0
    assert runtime == PersonalRuntime()
    assert waiting == []


async def test_owner_disconnect_racing_a_read_outage_is_never_revived(channel_db, monkeypatch):
    # Given a paired, claimed connection whose owner disconnects at the moment its key lookup fails.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))

    async def disconnect_then_fail(*_args):
        async with transaction(f.db.second):
            await disconnect(owner.agent_id, owner.owner_id, owner.generation)
        raise PoolTimeout("pool busy")

    monkeypatch.setattr(events, "read_auth", disconnect_then_fail)
    # When the outage reaches the child supervisor.
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with anyio.fail_after(10):
            await run_child(owner, (sys.executable, "-u", "-c", _bridge(_GET, then=[_READ_OUTAGE_CLOSE])))
    finally:
        await close_pool()
    # Then the revocation stands: nothing is retried, charged or left to reclaim.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
        waiting = await candidates()
    assert row is not None
    assert not row.desired
    assert row.generation != owner.generation
    assert row.state == "disconnected"
    assert runtime == PersonalRuntime()
    assert waiting == []


async def test_repeated_read_outages_walk_the_durable_budget_and_pause_with_the_credentials_kept(
    channel_db, monkeypatch
):
    # Given a paired, claimed connection with stored credentials whose key lookups keep failing.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
    current = owner
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        for attempt, delay in enumerate(RETRY_DELAYS, start=1):
            before = datetime.now(UTC)
            with anyio.fail_after(10):
                await run_child(current, (sys.executable, "-u", "-c", _bridge(_GET, then=[_READ_OUTAGE_CLOSE])))
            async with transaction(f.db.second):
                runtime = await runtime_for(owner.config_id)
                assert runtime.reconnect_attempts == attempt
                assert runtime.retry_at is not None
                assert delay <= (runtime.retry_at - before).total_seconds() < delay + 5
                assert await claim(owner.config_id) is None
                await _lapse_retry_gate(f.db.second)
                reclaimed = await claim(owner.config_id)
            assert reclaimed is not None
            current = reclaimed
        # When the budget is spent and the next lookup fails the same way.
        with anyio.fail_after(10):
            await run_child(current, (sys.executable, "-u", "-c", _bridge(_GET, then=[_READ_OUTAGE_CLOSE])))
    finally:
        await close_pool()
    # Then the connection pauses with its credentials kept for the owner's explicit restart, never purged.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        stored = await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth")
        waiting = await candidates()
    assert row is not None
    assert not row.desired
    assert row.state == "paused"
    assert row.error_code == "transport_failed"
    assert row.account_id == owner.account_id
    assert stored == 1
    assert waiting == []


@pytest.mark.parametrize(
    ("error", "paired", "consulted", "failure"),
    [
        (PoolTimeout("pool busy"), True, True, None),
        (QueryCanceledError(), True, True, None),
        # An attempt that never paired has nothing to keep, so it fails as an auth store failure always did.
        (PoolTimeout("pool busy"), False, True, "auth_store_failed"),
        # Anything the database does not type as a temporary overload is never downgraded to a retry.
        (DbError("connection lost"), True, False, "auth_store_failed"),
        (InvalidTag(), True, False, "auth_store_failed"),
    ],
    ids=[
        "pool_busy_paired",
        "statement_timeout_paired",
        "pool_busy_unpaired",
        "generic_database_error",
        "corrupt_keys",
    ],
)
async def test_initial_key_read_failures_are_classified_by_proof(
    monkeypatch, connection, error, paired, consulted, failure
):
    # Given a claimed connection whose initial credential read fails.
    fail_connection = AsyncMock()
    interrupted = AsyncMock(return_value=paired)
    monkeypatch.setattr(child_module, "fail_connection", fail_connection)
    monkeypatch.setattr(child_module, "interrupted", interrupted)
    monkeypatch.setattr(child_module, "reaped", AsyncMock(return_value=True))
    monkeypatch.setattr(child_module, "read_auth", AsyncMock(side_effect=error))
    # When run_child handles it.
    await run_child(connection, ("unused",))
    # Then only a proven temporary outage consults the durable retry budget, and only a refusal purges.
    if consulted:
        interrupted.assert_awaited_once_with(connection)
    else:
        interrupted.assert_not_awaited()
    if failure is None:
        fail_connection.assert_not_awaited()
    else:
        fail_connection.assert_awaited_once_with(connection, failure)


async def test_stale_child_read_outage_close_neither_charges_nor_cancels_a_queued_relink(channel_db):
    # Given a claimed child whose connection was relinked while it was still alive.
    f = channel_db
    async with transaction(f.db.first):
        owner = await connected(f)
        await start(owner.agent_id, f.db.user.id, owner.generation, relink=True)
        relinked = await get_personal(owner.agent_id)
        assert relinked is not None
        assert relinked.generation != owner.generation
    # When the old child reports that a key read got no answer.
    async with transaction(f.db.first):
        await handle_frame(owner, Closed.model_validate({**_READ_OUTAGE_CLOSE, "token": "test"}))
    # Then the queued relink keeps its generation and desire, and no retry is charged to it.
    async with transaction(f.db.second):
        row = await get_personal(owner.agent_id)
        runtime = await runtime_for(owner.config_id)
    assert row is not None
    assert row.desired
    assert row.generation == relinked.generation
    assert row.error_code is None
    assert runtime == PersonalRuntime()


async def _paired(f):
    async with transaction(f.db.first):
        owner = await connected(f)
        await write_auth(owner, AuthMutation("creds", {"main": "secret"}))
    return owner


async def _drive(f, owner, script):
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        with anyio.fail_after(10):
            await run_child(owner, (sys.executable, "-u", "-c", script))
    finally:
        await close_pool()


async def _after(f, owner):
    async with transaction(f.db.second):
        return (
            await get_personal(owner.agent_id),
            await runtime_for(owner.config_id),
            await f.db.second.fetchval("SELECT count(*) FROM whatsapp_personal_auth"),
        )


def _store_failure(after):
    row, runtime, stored = after
    assert row is not None
    assert not row.desired
    assert row.error_code == "auth_store_failed"
    assert stored == 0
    assert runtime == PersonalRuntime()


def _retried(after, owner):
    row, runtime, stored = after
    assert row is not None
    assert (row.state, row.desired, row.claim_token, row.generation, row.error_code) == (
        "reconnecting",
        True,
        None,
        owner.generation,
        None,
    )
    assert stored == 1
    assert runtime.reconnect_attempts == 1
    assert runtime.retry_at is not None
    assert runtime.retry_at > datetime.now(UTC)


def _claim_after_reap(monkeypatch, f, owner):
    """What another connector gets by claiming the row the moment this child releases it."""
    claimed = []
    release = child_module.reaped

    async def reap(connection):
        released = await release(connection)
        async with transaction(f.db.second):
            claimed.append(await claim(owner.config_id))
        return released

    monkeypatch.setattr(child_module, "reaped", reap)
    return claimed


def _flaky(real, error, before=None):
    """``real``, except that its first call fails with ``error`` (after ``before``), as when it meets the same overload."""
    failed = []

    async def flaky(*args):
        if failed:
            return await real(*args)
        failed.append(args)
        if before is not None:
            await before()
        raise error

    return flaky


def _revoked(after, owner):
    row, runtime, _ = after
    assert row is not None
    assert (row.state, row.desired) == ("disconnected", False)
    assert row.generation != owner.generation
    assert runtime == PersonalRuntime()


@pytest.mark.parametrize(
    ("sent", "close"),
    [
        ((), {**_READ_OUTAGE_CLOSE, "request_id": "ghost"}),
        ((_SET,), {**_READ_OUTAGE_CLOSE, "request_id": "write-1"}),
        ((_GET,), {**_READ_OUTAGE_CLOSE, "operation": "auth_list_ids"}),
    ],
    ids=["unknown_request", "write_mislabelled_as_a_read", "wrong_operation"],
)
async def test_an_outage_close_the_child_cannot_prove_is_a_store_failure_never_a_retry(channel_db, sent, close):
    # Given a paired connection whose bridge reports a read outage for a request it never made as a read.
    f = channel_db
    owner = await _paired(f)
    # When the bridge's close is handled.
    await _drive(f, owner, _bridge(*sent, close))
    # Then it takes the store failure path: purged, with nothing charged to the retry budget.
    _store_failure(await _after(f, owner))


@pytest.mark.parametrize("fails", [False, True], ids=["answered_late", "failed_late"])
async def test_a_read_the_bridge_timed_out_on_is_a_proven_outage_and_retries(channel_db, monkeypatch, fails):
    # Given a paired connection whose bridge gave up on a read the parent was slow to answer.
    f = channel_db
    owner = await _paired(f)
    if fails:
        monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
    # When the parent finally answers, or fails, and the bridge's close is read.
    await _drive(f, owner, _bridge(_GET, _READ_OUTAGE_CLOSE))
    # Then the close names a read this child made, so it is retried once.
    _retried(await _after(f, owner), owner)


@pytest.mark.parametrize(
    ("sent", "then"),
    [((_GET, _SET), ()), ((_GET,), (_SET, _WRITE_CLOSE)), ((_GET,), (_WRITE_CLOSE,))],
    ids=["write_queued_behind_the_read", "write_sent_after_the_refusal", "bridge_close_naming_a_write"],
)
async def test_a_failed_read_with_an_unsettled_write_is_never_retried_as_an_isolated_outage(
    channel_db, monkeypatch, sent, then
):
    # Given a paired connection whose key lookup fails on a busy pool while the bridge has a write in flight.
    f = channel_db
    owner = await _paired(f)
    write = AsyncMock()
    monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
    monkeypatch.setattr(events, "write_auth_batch", write)
    # When the parent handles the failure and whatever the bridge sends behind it.
    await _drive(f, owner, _bridge(*sent, then=then))
    # Then no write ever starts and the run ends as a store failure, however the write reached the parent.
    write.assert_not_awaited()
    _store_failure(await _after(f, owner))


@pytest.mark.parametrize("ending", [{"exit_code": 0}, {}], ids=["bridge_exits", "bridge_silent"])
async def test_a_failed_read_the_bridge_never_closes_on_is_retried_before_the_claim_is_released(
    channel_db, monkeypatch, ending
):
    # Given a paired connection whose key lookup fails on a busy pool and a bridge that never says why it ends.
    f = channel_db
    owner = await _paired(f)
    monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
    if not ending:
        monkeypatch.setattr(media_reader, "_VERDICT_SECONDS", 0.2)
    claimed = _claim_after_reap(monkeypatch, f, owner)
    # When the parent has waited as long as it will for the bridge's close.
    await _drive(f, owner, _bridge(_GET, **ending))
    # Then it is an ordinary outage charged while the claim was held, so nobody claimed it unthrottled.
    assert claimed == [None]
    _retried(await _after(f, owner), owner)


@pytest.mark.parametrize(
    ("frame", "failing"),
    [
        (_SET, ("write_auth_batch", PoolTimeout("pool busy"))),
        ({"type": "creds_set", "id": "write-2", "creds": "not json"}, None),
        ({"type": "auth_get", "id": "read-2", "category": "creds", "ids": ["main"]}, None),
    ],
    ids=["raw_pool_timeout_on_a_write", "malformed_credentials_write", "malformed_stored_credentials_read"],
)
async def test_a_failed_write_or_a_malformed_value_is_a_store_failure_never_a_transport_retry(
    channel_db, monkeypatch, frame, failing
):
    # Given a paired connection whose bridge sends a write that fails, or credentials that are malformed.
    f = channel_db
    owner = await _paired(f)
    if failing is not None:
        monkeypatch.setattr(events, failing[0], _failing(failing[1]))
    # When the parent handles it.
    await _drive(f, owner, _bridge(frame))
    # Then the run ends as a store failure: purged, with nothing charged to the retry budget.
    _store_failure(await _after(f, owner))


async def test_an_initial_read_outage_is_charged_before_the_claim_is_released(channel_db, monkeypatch):
    # Given a paired connection whose very first credential read fails on a busy pool.
    f = channel_db
    owner = await _paired(f)
    monkeypatch.setattr(child_module, "read_auth", _failing(PoolTimeout("pool busy")))
    claimed = _claim_after_reap(monkeypatch, f, owner)
    # When the child runs.
    await _drive(f, owner, _bridge())
    # Then the retry was charged while the claim was held, so nobody claimed it unthrottled.
    assert claimed == [None]
    _retried(await _after(f, owner), owner)


async def test_an_outage_whose_retry_cannot_be_charged_yet_is_charged_once_the_claim_is_released(
    channel_db, monkeypatch
):
    # Given a paired connection whose first credential read fails on a busy pool, and a first charge that meets it too.
    f = channel_db
    owner = await _paired(f)
    charge, busy = child_module.interrupted, [PoolCheckoutTimeoutError()]

    async def interrupted(connection):
        if busy:
            raise busy.pop()
        return await charge(connection)

    monkeypatch.setattr(child_module, "read_auth", _failing(PoolTimeout("pool busy")))
    monkeypatch.setattr(child_module, "interrupted", interrupted)
    # When the child runs.
    await _drive(f, owner, _bridge())
    # Then the busy pool never fails the pairing: the retry is charged once, after the claim is released.
    _retried(await _after(f, owner), owner)


@pytest.mark.parametrize(
    ("sent", "then", "retried"),
    [
        ((_GET,), (_READ_OUTAGE_CLOSE,), True),
        ((_GET,), (_READ_OUTAGE_CLOSE, _SET), True),
        ((_GET, _SET), (_READ_OUTAGE_CLOSE,), False),
    ],
    ids=["proven_close", "write_behind_the_close", "write_behind_the_read"],
)
async def test_a_proven_read_close_whose_backoff_meets_an_overload_is_still_an_outage(
    channel_db, monkeypatch, sent, then, retried
):
    # Given a paired connection whose key lookup fails on a busy pool, and a backoff charge that meets the overload too.
    f = channel_db
    owner = await _paired(f)
    write = AsyncMock()
    monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
    monkeypatch.setattr(events, "write_auth_batch", write)
    monkeypatch.setattr(events, "interrupted", _flaky(events.interrupted, QueryCanceledError()))
    # When the bridge's own close for that read is handled, whatever it sent beside it.
    await _drive(f, owner, _bridge(*sent, then=then))
    # Then no write ever starts; the outage is kept and charged once, unless a write queued behind the read outranks it.
    write.assert_not_awaited()
    after = await _after(f, owner)
    if retried:
        _retried(after, owner)
    else:
        _store_failure(after)


async def test_a_failed_backoff_never_revives_a_session_the_owner_disconnected(channel_db, monkeypatch):
    # Given a paired connection whose owner disconnects while the charge for a proven read outage fails on an overload.
    f = channel_db
    owner = await _paired(f)

    async def disconnect_meanwhile():
        async with transaction(f.db.second):
            await disconnect(owner.agent_id, owner.owner_id, owner.generation)

    monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
    monkeypatch.setattr(events, "interrupted", _flaky(events.interrupted, QueryCanceledError(), disconnect_meanwhile))
    # When the child settles the outage.
    await _drive(f, owner, _bridge(_GET, then=[_READ_OUTAGE_CLOSE]))
    # Then the revocation stands: nothing is retried or charged.
    _revoked(await _after(f, owner), owner)


@pytest.mark.parametrize(
    ("sent", "then", "patched", "error"),
    [
        ((_GET,), (_READ_OUTAGE_CLOSE,), "interrupted", DbError("bad data")),
        ((_TRANSPORT_CLOSE,), (), "interrupted", QueryCanceledError()),
        ((_WRITE_CLOSE,), (), "revoke_current_claim", QueryCanceledError()),
    ],
    ids=["bad_data_on_a_proven_read_close", "transport_close", "write_close"],
)
async def test_only_a_temporary_overload_on_a_proven_read_close_is_ever_recovered(
    channel_db, monkeypatch, sent, then, patched, error
):
    # Given a paired connection whose handling of a bridge close fails on a database error.
    f = channel_db
    owner = await _paired(f)
    monkeypatch.setattr(events, patched, _failing(error))
    # When the bridge's close is handled.
    await _drive(f, owner, _bridge(*sent, then=then))
    # Then it stays a store failure as it always was: purged, with nothing charged to the retry budget.
    _store_failure(await _after(f, owner))


@pytest.mark.parametrize("proven", [True, False], ids=["racing_a_proven_outage", "alone"])
async def test_a_tick_overload_is_the_outage_only_while_a_proven_one_is_being_charged(channel_db, monkeypatch, proven):
    # Given a lifecycle tick that meets an overload once the proven outage's own charge is stuck, or with no outage.
    f = channel_db
    owner = await _paired(f)
    stuck = anyio.Event()

    async def charge(_connection):
        stuck.set()
        await anyio.sleep_forever()

    async def tick(_child):
        await stuck.wait()
        raise QueryCanceledError

    if proven:
        monkeypatch.setattr(events, "read_auth", _failing(PoolTimeout("pool busy")))
        monkeypatch.setattr(events, "interrupted", charge)
    else:
        stuck.set()
    monkeypatch.setattr(child_module.PersonalChild, "tick", tick)
    # When the child runs.
    await _drive(f, owner, _bridge(_GET, then=[_READ_OUTAGE_CLOSE]) if proven else _bridge())
    # Then the proven outage is retried once, while an overload alone fails the store as it always did.
    after = await _after(f, owner)
    if proven:
        _retried(after, owner)
    else:
        _store_failure(after)
