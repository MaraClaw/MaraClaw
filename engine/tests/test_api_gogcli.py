import uuid
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from starlette.types import ExceptionHandler

from app.api import gogcli as gogcli_api
from app.api.gogcli import GogcliKeyringSecretRequest, set_gogcli_keyring_secret
from app.core.domain.users import UserRole
from app.core.security import get_current_user
from app.main import docker_busy
from app.records.user import UserRecord
from app.services import gogcli_oauth, gogcli_runtime
from app.services.docker_capacity import DockerBusyError, DockerPriority
from docker_lane_fakes import BusyLane
from thread_lane_fixtures import forbid_shared_threads


def _user(role: str = "member") -> UserRecord:
    return UserRecord(id=uuid.uuid4(), role=UserRole(role), tenant_id=uuid.uuid4(), display_name="Test User")


def _agent(*, enabled: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), gogcli_enabled=enabled)


def _configure_runtime(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(gogcli_runtime.settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "local-root"))
    monkeypatch.setattr(gogcli_runtime.settings, "AGENT_DATA_DIR", str(tmp_path / "agent-data"))


async def test_keyring_secret_endpoint_writes_secret_for_manager(monkeypatch, tmp_path) -> None:
    # Given
    _configure_runtime(monkeypatch, tmp_path)
    agent = _agent(enabled=True)

    async def check_access(_current_user, agent_id):
        assert agent_id == agent.id
        return agent, "manage"

    persist_calls = []

    async def persist_secret(agent_id, password):
        persist_calls.append((agent_id, password))

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "upsert_gogcli_keyring_password", persist_secret)

    # When
    result = await set_gogcli_keyring_secret(
        agent.id,
        GogcliKeyringSecretRequest(password=SecretStr("correct horse battery staple")),
        _user(),
    )

    # Then
    secret_file = gogcli_runtime.gogcli_secret_file(agent.id)
    assert result is None
    assert secret_file.read_text(encoding="utf-8") == "correct horse battery staple"
    assert persist_calls == [(agent.id, "correct horse battery staple")]


async def test_keyring_secret_endpoint_offloads_blocking_write(monkeypatch, tmp_path) -> None:
    # Given
    _configure_runtime(monkeypatch, tmp_path)
    agent = _agent(enabled=True)
    offload_calls = []

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    def blocking_write(_agent_id, _password):
        msg = "write_gogcli_keyring_secret must be offloaded through anyio.to_thread.run_sync"
        raise AssertionError(msg)

    async def run_sync(function, *args):
        offload_calls.append((function, args))
        return tmp_path / "stored-secret"

    async def persist_secret(_agent_id, _password):
        return None

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "write_gogcli_keyring_secret", blocking_write)
    monkeypatch.setattr(gogcli_api, "run_sync", run_sync)
    monkeypatch.setattr(gogcli_api, "upsert_gogcli_keyring_password", persist_secret)

    # When
    result = await set_gogcli_keyring_secret(
        agent.id,
        GogcliKeyringSecretRequest(password=SecretStr("correct horse battery staple")),
        _user(),
    )

    # Then
    assert result is None
    assert offload_calls == [(blocking_write, (agent.id, "correct horse battery staple"))]


async def test_keyring_secret_endpoint_requires_manage_access(monkeypatch, tmp_path) -> None:
    # Given
    _configure_runtime(monkeypatch, tmp_path)
    agent = _agent(enabled=True)

    async def check_access(_current_user, _agent_id):
        return agent, "use"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await set_gogcli_keyring_secret(
            agent.id,
            GogcliKeyringSecretRequest(password=SecretStr("secret")),
            _user(),
        )
    assert exc_info.value.status_code == 403


async def test_keyring_secret_endpoint_rejects_non_gogcli_agent(monkeypatch, tmp_path) -> None:
    # Given
    _configure_runtime(monkeypatch, tmp_path)
    agent = _agent(enabled=False)

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await set_gogcli_keyring_secret(
            agent.id,
            GogcliKeyringSecretRequest(password=SecretStr("secret")),
            _user(),
        )
    assert exc_info.value.status_code == 400


async def test_start_auth_endpoint_requires_manage_access(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)

    async def check_access(_current_user, _agent_id):
        return agent, "use"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    start_auth = gogcli_api.start_gogcli_auth
    start_request = gogcli_api.GogcliAuthStartRequest

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await start_auth(agent.id, start_request(account_email="maraclaw@example.com"), _user())
    assert exc_info.value.status_code == 403


async def test_start_auth_endpoint_rejects_non_gogcli_agent(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=False)

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    start_auth = gogcli_api.start_gogcli_auth
    start_request = gogcli_api.GogcliAuthStartRequest

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await start_auth(agent.id, start_request(account_email="maraclaw@example.com"), _user())
    assert exc_info.value.status_code == 400


async def test_start_auth_endpoint_reports_missing_container_without_raw_output(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)
    agent.container_id = None
    raw_output = "raw-gog-stdout-should-not-leak"

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    async def failing_start(_docker_client, _agent, _account_email):
        return SimpleNamespace(started=False, auth_url=None, detail=raw_output, raw_stdout=raw_output)

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "start_gogcli_auth_handoff", failing_start)
    start_auth = gogcli_api.start_gogcli_auth
    start_request = gogcli_api.GogcliAuthStartRequest

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await start_auth(agent.id, start_request(account_email="maraclaw@example.com"), _user())
    assert exc_info.value.status_code == 409
    assert raw_output not in str(exc_info.value.detail)


async def test_start_auth_endpoint_returns_sanitized_auth_url(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)
    agent.container_id = "container-oauth"
    raw_output = "raw-gog-stdout-should-not-leak"

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    async def starting_auth(_docker_client, _agent, _account_email):
        return SimpleNamespace(
            started=True,
            auth_url="https://accounts.google.com/o/oauth2/v2/auth?client_id=public-client",
            detail="Open the authorization URL in a browser",
            raw_stdout=raw_output,
            raw_stderr=raw_output,
        )

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "start_gogcli_auth_handoff", starting_auth)
    start_auth = gogcli_api.start_gogcli_auth
    start_request = gogcli_api.GogcliAuthStartRequest

    # When
    response = await start_auth(agent.id, start_request(account_email="maraclaw@example.com"), _user())

    # Then
    payload = response.model_dump()
    assert payload == {
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?client_id=public-client",
        "detail": "Open the authorization URL in a browser",
    }
    assert raw_output not in repr(payload)


async def test_auth_status_endpoint_requires_manage_access(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)

    async def check_access(_current_user, _agent_id):
        return agent, "use"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    get_status = gogcli_api.get_gogcli_auth_status

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await get_status(agent.id, _user())
    assert exc_info.value.status_code == 403


async def test_auth_status_endpoint_rejects_non_gogcli_agent(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=False)

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    get_status = gogcli_api.get_gogcli_auth_status

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await get_status(agent.id, _user())
    assert exc_info.value.status_code == 400


async def test_auth_status_endpoint_reports_missing_container_without_raw_output(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)
    agent.container_id = None
    raw_output = "raw-gog-stderr-should-not-leak"

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    async def missing_container_status(_docker_client, _agent):
        return SimpleNamespace(authenticated=False, account_hint=None, detail=raw_output, raw_stderr=raw_output)

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "read_gogcli_auth_status", missing_container_status)
    get_status = gogcli_api.get_gogcli_auth_status

    # When / Then
    with pytest.raises(HTTPException) as exc_info:
        await get_status(agent.id, _user())
    assert exc_info.value.status_code == 409
    assert raw_output not in str(exc_info.value.detail)


async def test_auth_status_endpoint_returns_sanitized_status(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)
    agent.container_id = "container-oauth"
    raw_output = "raw-gog-status-output-should-not-leak"

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    async def authenticated_status(_docker_client, _agent):
        return SimpleNamespace(
            authenticated=True,
            account_hint="maraclaw@example.com",
            detail="Authenticated",
            raw_stdout=raw_output,
            raw_stderr=raw_output,
        )

    capture_calls = []

    async def capture_state(agent_id, _agent_dir, status):
        capture_calls.append((agent_id, status.authenticated, status.account_hint))

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "read_gogcli_auth_status", authenticated_status)
    monkeypatch.setattr(gogcli_api, "capture_authenticated_gogcli_state", capture_state)
    get_status = gogcli_api.get_gogcli_auth_status

    # When
    response = await get_status(agent.id, _user())

    # Then
    payload = response.model_dump()
    assert payload == {
        "authenticated": True,
        "account_hint": "maraclaw@example.com",
        "detail": "Authenticated",
    }
    assert raw_output not in repr(payload)
    assert capture_calls == [(agent.id, True, "maraclaw@example.com")]


async def test_auth_status_endpoint_marks_snapshotted_state_needs_reauth(monkeypatch) -> None:
    # Given
    agent = _agent(enabled=True)
    agent.container_id = "container-oauth"

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    async def unauthenticated_status(_docker_client, _agent):
        return SimpleNamespace(authenticated=False, account_hint=None, detail="Not authenticated")

    async def mark_needs_reauth(agent_id):
        assert agent_id == agent.id
        return True

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "read_gogcli_auth_status", unauthenticated_status)
    monkeypatch.setattr(gogcli_api, "mark_gogcli_needs_reauth_if_snapshot_exists", mark_needs_reauth)

    # When
    response = await gogcli_api.get_gogcli_auth_status(agent.id, _user())

    # Then
    assert response.model_dump() == {
        "authenticated": False,
        "account_hint": None,
        "detail": "Needs re-authentication",
    }


@pytest.mark.parametrize("detail", ["Agent container is not available", "Agent container is not running"])
async def test_auth_status_endpoint_leaves_stored_state_alone_when_the_container_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, detail: str
) -> None:
    # Given an agent whose container cannot answer, so gogcli never reported anything
    agent = _agent(enabled=True)
    agent.container_id = "container-oauth"
    mark_calls = []

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    async def unanswered_status(_docker_client, _agent):
        return SimpleNamespace(authenticated=False, account_hint=None, detail=detail)

    async def mark_needs_reauth(agent_id):
        mark_calls.append(agent_id)
        return True

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api, "read_gogcli_auth_status", unanswered_status)
    monkeypatch.setattr(gogcli_api, "mark_gogcli_needs_reauth_if_snapshot_exists", mark_needs_reauth)

    # When
    response = await gogcli_api.get_gogcli_auth_status(agent.id, _user())

    # Then the member sees the true reason and the stored state is not marked
    assert response.model_dump() == {"authenticated": False, "account_hint": None, "detail": detail}
    assert mark_calls == []


class _GogCli:
    """The gog exec seam: records each exec and answers with no output."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def execute(self, container_id: str, command: Sequence[str], /, *, stream: bool = False) -> str:
        assert stream is False
        self.calls.append((container_id, tuple(command)))
        return ""


def _running_agent() -> Any:
    agent = _agent(enabled=True)
    agent.container_id = "container-oauth"
    return agent


@pytest.mark.parametrize("operation", ["start", "status"])
async def test_a_gogcli_exec_takes_one_interactive_lane_slot_and_no_shared_thread(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    # Given the lane the exec must reach and a guest that answers.
    cli = _GogCli()
    lane = BusyLane(monkeypatch, gogcli_oauth)
    agent = _running_agent()
    # When a request-driven OAuth start or status check runs with anyio's worker threads forbidden.
    with forbid_shared_threads(monkeypatch):
        if operation == "start":
            _ = await gogcli_oauth.start_gogcli_auth(cli, agent, "maraclaw@example.com")
        else:
            _ = await gogcli_oauth.get_gogcli_auth_status(cli, agent)
    # Then the exec was admitted once, at interactive priority.
    assert lane.admitted == [("execute", DockerPriority.INTERACTIVE)]
    assert len(cli.calls) == 1


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [("POST", "auth/start", {"account_email": "maraclaw@example.com"}), ("GET", "auth/status", None)],
)
async def test_a_busy_docker_lane_answers_the_gogcli_routes_with_503_and_never_runs_the_exec(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, body: dict[str, str] | None
) -> None:
    # Given the lane refuses the exec because its queue is full.
    agent = _running_agent()
    cli = _GogCli()

    async def check_access(_current_user, _agent_id):
        return agent, "manage"

    monkeypatch.setattr(gogcli_api, "check_agent_access", check_access)
    monkeypatch.setattr(gogcli_api.agent_manager, "docker_client", SimpleNamespace(container=cli))
    BusyLane(monkeypatch, gogcli_oauth).refuse_first(1)
    app = FastAPI()
    app.include_router(gogcli_api.router)
    app.add_exception_handler(DockerBusyError, cast("ExceptionHandler", docker_busy))
    app.dependency_overrides[get_current_user] = lambda: _user()
    # When the user calls the route.
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, f"/agents/{agent.id}/gogcli/{path}", json=body)
    # Then the request is retryable: 503 with Retry-After, and no exec reached the guest.
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json()["detail"]["code"] == "docker_busy"
    assert cli.calls == []
