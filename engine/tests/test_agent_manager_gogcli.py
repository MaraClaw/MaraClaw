import uuid
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import AsyncMock

import pytest
from pywhales.exceptions import DockerException, DockerTimeout, NoSuchContainer

from app.dao.agent_mcp_dao import agent_mcp_server_dao
from app.services import agent_manager as agent_manager_module, gogcli_oauth, gogcli_runtime
from app.services.agent_manager import AgentManager


@pytest.fixture(autouse=True)
def fake_token_preparation(monkeypatch):
    monkeypatch.setattr(AgentManager, "_prepare_tavily_proxy_token", AsyncMock())
    monkeypatch.setattr(agent_mcp_server_dao, "list_for_agent", AsyncMock(return_value=[]))


class _RecordingContainerAPI:
    def inspect(self, reference: str) -> None:
        raise NoSuchContainer(["docker", "inspect", reference], 1)

    def stop(self, _ref: str, time: int = 10) -> None:
        del time

    def remove(self, _refs: list[str]) -> None:
        return None


class _RecordingImageAPI:
    def exists(self, _reference: str) -> bool:
        return True


class RecordingDockerClient:
    def __init__(self) -> None:
        self.run_args = None
        self.run_kwargs = None
        self.execute_calls = []
        self.execute_output = (
            "auth_url\thttps://accounts.google.com/o/oauth2/auth?client_id=public-client\nstate_reused\tfalse\n"
        )
        self.container = _RecordingContainerAPI()
        self.image = _RecordingImageAPI()
        self.system = SimpleNamespace(info=lambda: SimpleNamespace(logging_driver="json-file"))

    def run(self, *args, **kwargs):
        self.run_args = args
        self.run_kwargs = kwargs
        return SimpleNamespace(id="container-1234567890")

    def execute(self, container_id, command, *, stream=False):
        self.execute_calls.append((container_id, command, stream))
        return self.execute_output


class NonZeroDockerClient(RecordingDockerClient):
    @override
    def execute(self, container_id, command, *, stream=False):
        self.execute_calls.append((container_id, command, stream))
        raise DockerException(["docker", "exec"], 1, b"not logged in", b"raw-gog-stderr-should-not-leak")


class VanishedContainerDockerClient(RecordingDockerClient):
    @override
    def execute(self, container_id, command, *, stream=False):
        self.execute_calls.append((container_id, command, stream))
        raise NoSuchContainer(["docker", "exec", container_id], 1)


class FailingExecuteDockerClient(RecordingDockerClient):
    def __init__(self, error: DockerException) -> None:
        super().__init__()
        self.error = error

    @override
    def execute(self, container_id, command, *, stream=False):
        self.execute_calls.append((container_id, command, stream))
        raise self.error


class VanishedContainerAgent:
    container_id: str = "container-vanished"


def assert_secret_wrapped_gog_command(execute_call, expected_container_id, expected_gog_args) -> None:
    container_id, command, stream = execute_call
    assert container_id == expected_container_id
    assert stream is False
    assert command[0] == "sh"
    assert command[1] == "-c"
    assert command[3] == "gogcli-secret-env"
    assert command[4:] == expected_gog_args
    script = command[2]
    assert 'GOG_KEYRING_PASSWORD=$(cat "$GOG_KEYRING_PASSWORD_FILE")' in script
    assert "export GOG_KEYRING_PASSWORD" in script
    assert 'exec "$@"' in script
    assert "correct horse battery staple" not in " ".join(command)


class GogcliSettings:
    def __init__(self, wrapped_settings, *, enabled: bool) -> None:
        self.wrapped_settings = wrapped_settings
        self.GOGCLI_ENABLED = enabled

    def __getattr__(self, name: str):
        return getattr(self.wrapped_settings, name)


def _enable_gogcli(monkeypatch, tmp_path, *, enabled: bool) -> None:
    settings = GogcliSettings(agent_manager_module.settings, enabled=enabled)
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(gogcli_runtime, "GOGCLI_ENABLED", enabled)
    monkeypatch.setattr(gogcli_runtime.settings, "GOGCLI_ENABLED", enabled, raising=False)
    monkeypatch.setattr(gogcli_runtime.settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "local-root"))
    monkeypatch.setattr(gogcli_runtime.settings, "AGENT_DATA_DIR", str(tmp_path / "agent-data"))


async def test_start_container_adds_gogcli_secret_mount_when_secret_exists(monkeypatch, tmp_path) -> None:
    # Given
    _enable_gogcli(monkeypatch, tmp_path, enabled=True)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / "agent-workspace"
    agent_dir.mkdir()
    gogcli_runtime.write_gogcli_keyring_secret(agent_id, "correct horse battery staple")
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient()
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)

    async def materialize_agent_dir(requested_agent_id, *, restored=frozenset()):
        assert requested_agent_id == agent_id
        return agent_dir

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize_agent_dir)
    restore_calls = []

    async def restore_state(requested_agent_id, restored_agent_dir):
        restore_calls.append(
            (requested_agent_id, restored_agent_dir, gogcli_runtime.gogcli_secret_file(agent_id).exists())
        )

    monkeypatch.setattr(agent_manager_module, "restore_gogcli_state", restore_state)
    agent: Any = SimpleNamespace(
        id=agent_id,
        name="Gog Agent",
        creator_id=uuid.uuid4(),
        primary_model_id=None,
        api_key_hash=None,
        setup_pending=False,
        tenant_id=None,
        is_system=False,
    )
    agent.gogcli_enabled = True

    # When
    await manager.replace_container(agent=agent)

    # Then
    assert docker_client.run_kwargs is not None
    envs = docker_client.run_kwargs["envs"]
    assert envs["GOG_HOME"] == "/home/node/custom-state/gogcli"
    assert envs["GOG_KEYRING_BACKEND"] == "file"
    assert envs["GOG_KEYRING_PASSWORD_FILE"] == "/run/secrets/gogcli_keyring_password"
    assert "GOG_KEYRING_PASSWORD" not in envs
    assert (
        str(gogcli_runtime.gogcli_secret_file(agent_id)),
        "/run/secrets/gogcli_keyring_password",
        "ro",
    ) in docker_client.run_kwargs["volumes"]
    assert (str(agent_dir), "/home/node/custom-state", "rw") in docker_client.run_kwargs["volumes"]
    assert restore_calls == [(agent_id, agent_dir, True)]


async def test_start_container_restores_gogcli_state_before_docker_extras(monkeypatch, tmp_path) -> None:
    # Given
    _enable_gogcli(monkeypatch, tmp_path, enabled=True)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / "agent-workspace"
    agent_dir.mkdir()
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient()
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)

    async def materialize_agent_dir(_requested_agent_id, *, restored=frozenset()):
        return agent_dir

    async def restore_state(requested_agent_id, restored_agent_dir):
        assert requested_agent_id == agent_id
        gogcli_runtime.write_gogcli_keyring_secret(requested_agent_id, "restored password")
        assert restored_agent_dir == agent_dir

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize_agent_dir)
    monkeypatch.setattr(agent_manager_module, "restore_gogcli_state", restore_state)
    agent: Any = SimpleNamespace(
        id=agent_id,
        name="Gog Agent",
        creator_id=uuid.uuid4(),
        primary_model_id=None,
        api_key_hash=None,
        setup_pending=False,
        tenant_id=None,
        is_system=False,
    )
    agent.gogcli_enabled = True

    # When
    await manager.replace_container(agent=agent)

    # Then
    assert docker_client.run_kwargs is not None
    assert docker_client.run_kwargs["envs"]["GOG_KEYRING_PASSWORD_FILE"] == "/run/secrets/gogcli_keyring_password"
    assert (
        str(gogcli_runtime.gogcli_secret_file(agent_id)),
        "/run/secrets/gogcli_keyring_password",
        "ro",
    ) in docker_client.run_kwargs["volumes"]


async def test_start_container_omits_gogcli_env_when_agent_flag_is_false(monkeypatch, tmp_path) -> None:
    # Given
    _enable_gogcli(monkeypatch, tmp_path, enabled=True)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / "agent-workspace"
    agent_dir.mkdir()
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient()
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)

    async def materialize_agent_dir(requested_agent_id, *, restored=frozenset()):
        assert requested_agent_id == agent_id
        return agent_dir

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize_agent_dir)

    async def restore_state(_requested_agent_id, _restored_agent_dir):
        msg = "disabled gogcli agents must not restore gogcli credential state"
        raise AssertionError(msg)

    monkeypatch.setattr(agent_manager_module, "restore_gogcli_state", restore_state)
    agent: Any = SimpleNamespace(
        id=agent_id,
        name="Plain Agent",
        creator_id=uuid.uuid4(),
        primary_model_id=None,
        api_key_hash=None,
        setup_pending=False,
        tenant_id=None,
        is_system=False,
    )
    agent.gogcli_enabled = False

    # When
    await manager.replace_container(agent=agent)

    # Then
    assert docker_client.run_kwargs is not None
    envs = docker_client.run_kwargs["envs"]
    assert "GOG_HOME" not in envs
    assert "GOG_KEYRING_BACKEND" not in envs
    assert "GOG_KEYRING_PASSWORD_FILE" not in envs
    assert "GOG_KEYRING_PASSWORD" not in envs
    assert all(
        container_path != "/run/secrets/gogcli_keyring_password"
        for _, container_path, _ in docker_client.run_kwargs["volumes"]
    )


async def test_start_gogcli_auth_executes_gogcli_with_argv_sequence() -> None:
    # Given
    docker_client = RecordingDockerClient()
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Gog Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "container-oauth"

    # When
    result = await gogcli_oauth.start_gogcli_auth(docker_client, agent, "maraclaw@example.com")

    # Then
    assert result.auth_url == "https://accounts.google.com/o/oauth2/auth?client_id=public-client"
    assert len(docker_client.execute_calls) == 1
    assert_secret_wrapped_gog_command(
        docker_client.execute_calls[0],
        "container-oauth",
        [
            "gog",
            "auth",
            "add",
            "maraclaw@example.com",
            "--services",
            "all-user",
            "--remote",
            "--step",
            "1",
            "--plain",
            "--no-input",
        ],
    )


async def test_start_gogcli_auth_fails_safely_without_docker_client() -> None:
    # Given
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Gog Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "container-oauth"

    # When
    result = await gogcli_oauth.start_gogcli_auth(None, agent, "maraclaw@example.com")

    # Then
    assert result.started is False
    assert result.auth_url is None
    assert result.detail == "Agent container is not available"


async def test_start_gogcli_auth_fails_safely_without_container_id() -> None:
    # Given
    docker_client = RecordingDockerClient()
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Gog Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = None

    # When
    result = await gogcli_oauth.start_gogcli_auth(docker_client, agent, "maraclaw@example.com")

    # Then
    assert result.started is False
    assert result.auth_url is None
    assert result.detail == "Agent container is not running"
    assert docker_client.execute_calls == []


async def test_start_gogcli_auth_reports_unavailable_when_container_vanished() -> None:
    # Given a recorded container that Docker no longer knows
    docker_client = VanishedContainerDockerClient()
    agent = VanishedContainerAgent()

    # When
    result = await gogcli_oauth.start_gogcli_auth(docker_client, agent, "maraclaw@example.com")

    # Then the exec failure is not parsed as a command result
    assert len(docker_client.execute_calls) == 1
    assert result == gogcli_oauth.GogcliAuthStartResult(
        started=False, auth_url=None, detail="Agent container is not available"
    )


async def test_start_gogcli_auth_reports_not_running_when_the_daemon_refuses_the_exec() -> None:
    # Given a recorded container that the daemon will not exec into because it is stopped
    refusal = DockerException(["docker", "exec"], 1, b"", b"Error response from daemon: container x is not running\n")
    docker_client = FailingExecuteDockerClient(refusal)
    agent = VanishedContainerAgent()

    # When
    result = await gogcli_oauth.start_gogcli_auth(docker_client, agent, "maraclaw@example.com")

    # Then the refusal is not parsed as a command result
    assert len(docker_client.execute_calls) == 1
    assert result == gogcli_oauth.GogcliAuthStartResult(
        started=False, auth_url=None, detail="Agent container is not running"
    )


async def test_start_gogcli_auth_reports_unavailable_when_the_exec_times_out() -> None:
    # Given a Docker CLI exec that outlives its deadline
    docker_client = FailingExecuteDockerClient(DockerTimeout(["docker", "exec"], -9, b"", b""))
    agent = VanishedContainerAgent()

    # When
    result = await gogcli_oauth.start_gogcli_auth(docker_client, agent, "maraclaw@example.com")

    # Then the timeout is not parsed as a command result
    assert len(docker_client.execute_calls) == 1
    assert result == gogcli_oauth.GogcliAuthStartResult(
        started=False, auth_url=None, detail="Agent container is not available"
    )


async def test_gogcli_auth_status_executes_status_with_argv_sequence() -> None:
    # Given
    docker_client = RecordingDockerClient()
    docker_client.execute_output = '{"accounts": [{"email": "maraclaw@example.com", "auth": "oauth", "valid": true}]}'
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Gog Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "container-oauth"

    # When
    status = await gogcli_oauth.get_gogcli_auth_status(docker_client, agent)

    # Then
    assert status.authenticated is True
    assert status.account_hint == "maraclaw@example.com"
    assert len(docker_client.execute_calls) == 1
    assert_secret_wrapped_gog_command(
        docker_client.execute_calls[0],
        "container-oauth",
        ["gog", "auth", "list", "--check", "--json", "--no-input"],
    )


async def test_gogcli_auth_status_parses_nonzero_exec_output_safely() -> None:
    # Given
    docker_client = NonZeroDockerClient()
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Gog Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "container-oauth"

    # When
    status = await gogcli_oauth.get_gogcli_auth_status(docker_client, agent)

    # Then
    assert status.authenticated is False
    assert status.account_hint is None
    assert status.detail == "Not authenticated"
    assert "raw-gog-stderr-should-not-leak" not in repr(status.model_dump())


async def test_gogcli_auth_status_reports_unavailable_when_container_vanished() -> None:
    # Given a recorded container that Docker no longer knows
    docker_client = VanishedContainerDockerClient()
    agent = VanishedContainerAgent()

    # When
    status = await gogcli_oauth.get_gogcli_auth_status(docker_client, agent)

    # Then the exec failure is not parsed as a command result
    assert len(docker_client.execute_calls) == 1
    assert status == gogcli_runtime.GogcliAuthStatus(
        authenticated=False, account_hint=None, detail="Agent container is not available"
    )


async def test_gogcli_auth_status_reports_not_running_when_the_daemon_refuses_the_exec() -> None:
    # Given a recorded container that the daemon will not exec into because it is stopped
    refusal = DockerException(["docker", "exec"], 1, b"", b"Error response from daemon: container x is not running\n")
    docker_client = FailingExecuteDockerClient(refusal)
    agent = VanishedContainerAgent()

    # When
    status = await gogcli_oauth.get_gogcli_auth_status(docker_client, agent)

    # Then the refusal is not parsed as a command result
    assert len(docker_client.execute_calls) == 1
    assert status == gogcli_runtime.GogcliAuthStatus(
        authenticated=False, account_hint=None, detail="Agent container is not running"
    )


async def test_gogcli_auth_status_reports_unavailable_when_the_exec_times_out() -> None:
    # Given a Docker CLI exec that outlives its deadline
    docker_client = FailingExecuteDockerClient(DockerTimeout(["docker", "exec"], -9, b"", b""))
    agent = VanishedContainerAgent()

    # When
    status = await gogcli_oauth.get_gogcli_auth_status(docker_client, agent)

    # Then the timeout is not parsed as a command result
    assert len(docker_client.execute_calls) == 1
    assert status == gogcli_runtime.GogcliAuthStatus(
        authenticated=False, account_hint=None, detail="Agent container is not available"
    )


async def test_gogcli_auth_status_keeps_not_authenticated_when_only_gogcli_stderr_mentions_the_daemon() -> None:
    # Given gogcli's own stderr that merely contains the daemon wording after its own prefix
    failure = DockerException(["docker", "exec"], 3, b"", b"gog: Error response from daemon: not running\n")
    docker_client = FailingExecuteDockerClient(failure)
    agent = VanishedContainerAgent()

    # When
    status = await gogcli_oauth.get_gogcli_auth_status(docker_client, agent)

    # Then it is still gogcli's answer, parsed as not authenticated
    assert status == gogcli_runtime.GogcliAuthStatus(
        authenticated=False, account_hint=None, detail=gogcli_runtime.NOT_AUTHENTICATED_DETAIL
    )
