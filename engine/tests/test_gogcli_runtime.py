import json
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from uuid import uuid4

import pytest

from app.services import gogcli_runtime
from app.services.gogcli_runtime import (
    GOG_HOME,
    GOG_KEYRING_BACKEND,
    GOGCLI_SECRET_MOUNT_PATH,
    gogcli_docker_extras,
    gogcli_secret_file,
    write_gogcli_keyring_secret,
)


@dataclass(frozen=True, slots=True)
class FakeAgent:
    id: str
    gogcli_enabled: bool


def configure_runtime(monkeypatch, local_root: Path, *, enabled: bool) -> None:
    monkeypatch.setattr(gogcli_runtime, "GOGCLI_ENABLED", enabled, raising=False)
    monkeypatch.setattr(gogcli_runtime.settings, "GOGCLI_ENABLED", enabled, raising=False)
    monkeypatch.setattr(gogcli_runtime.settings, "STORAGE_LOCAL_ROOT", str(local_root))
    monkeypatch.setattr(gogcli_runtime.settings, "AGENT_DATA_DIR", str(local_root / "agent-data"))


def test_docker_extras_are_empty_when_global_flag_is_disabled(monkeypatch, tmp_path: Path) -> None:
    # Given
    local_root = tmp_path / "backend-local"
    agent_dir = tmp_path / "agent-workspace"
    agent = FakeAgent(id=str(uuid4()), gogcli_enabled=True)
    configure_runtime(monkeypatch, local_root, enabled=False)

    # When
    env, volumes = gogcli_docker_extras(agent, agent_dir)

    # Then
    assert env == {}
    assert volumes == []
    assert not agent_dir.exists()
    assert not local_root.exists()


def test_docker_extras_are_empty_when_agent_flag_is_disabled(monkeypatch, tmp_path: Path) -> None:
    # Given
    local_root = tmp_path / "backend-local"
    agent_dir = tmp_path / "agent-workspace"
    agent = FakeAgent(id=str(uuid4()), gogcli_enabled=False)
    configure_runtime(monkeypatch, local_root, enabled=True)

    # When
    env, volumes = gogcli_docker_extras(agent, agent_dir)

    # Then
    assert env == {}
    assert volumes == []


def test_docker_extras_use_file_keyring_without_secret(monkeypatch, tmp_path: Path) -> None:
    # Given
    local_root = tmp_path / "backend-local"
    agent_dir = tmp_path / "agent-workspace"
    agent = FakeAgent(id=str(uuid4()), gogcli_enabled=True)
    configure_runtime(monkeypatch, local_root, enabled=True)

    # When
    env, volumes = gogcli_docker_extras(agent, agent_dir)

    # Then
    assert GOG_HOME == "/home/node/custom-state/gogcli"
    assert GOG_KEYRING_BACKEND == "file"
    assert env == {
        "GOG_HOME": GOG_HOME,
        "GOG_KEYRING_BACKEND": GOG_KEYRING_BACKEND,
    }
    assert "GOG_KEYRING_PASSWORD" not in env
    assert "GOG_KEYRING_PASSWORD_FILE" not in env
    assert volumes == []


def test_docker_extras_mount_existing_secret_read_only(monkeypatch, tmp_path: Path) -> None:
    # Given
    local_root = tmp_path / "backend-local"
    agent_dir = tmp_path / "agent-workspace"
    agent = FakeAgent(id=str(uuid4()), gogcli_enabled=True)
    configure_runtime(monkeypatch, local_root, enabled=True)
    secret_file = gogcli_secret_file(agent.id)
    secret_file.parent.mkdir(parents=True)
    secret_file.write_text("correct horse battery staple", encoding="utf-8")

    # When
    env, volumes = gogcli_docker_extras(agent, agent_dir)

    # Then
    assert env["GOG_KEYRING_PASSWORD_FILE"] == GOGCLI_SECRET_MOUNT_PATH
    assert "GOG_KEYRING_PASSWORD" not in env
    assert volumes == [(str(secret_file), GOGCLI_SECRET_MOUNT_PATH, "ro")]
    assert GOGCLI_SECRET_MOUNT_PATH == "/run/secrets/gogcli_keyring_password"
    assert all(container_path != "/run/secrets" for _, container_path, _ in volumes)
    assert secret_file.is_relative_to(local_root)
    assert not secret_file.is_relative_to(agent_dir)


def test_write_keyring_secret_uses_backend_local_secret_root(monkeypatch, tmp_path: Path) -> None:
    # Given
    local_root = tmp_path / "backend-local"
    agent_dir = tmp_path / "agent-workspace"
    agent_id = str(uuid4())
    configure_runtime(monkeypatch, local_root, enabled=True)

    # When
    written_file = write_gogcli_keyring_secret(agent_id, "correct horse battery staple")

    # Then
    assert written_file == gogcli_secret_file(agent_id)
    assert written_file.read_text(encoding="utf-8") == "correct horse battery staple"
    assert written_file.is_relative_to(local_root)
    assert not written_file.is_relative_to(agent_dir)
    assert written_file.parent.name == agent_id
    assert S_IMODE(written_file.parent.stat().st_mode) == 0o700
    assert S_IMODE(written_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("path", ["auth", "v2/auth"])
def test_extract_auth_url_returns_only_oauth_consent_url(path: str) -> None:
    """gogcli prints Google's unversioned endpoint after a label and a tab; other lines stay out of the result."""
    # Given
    auth_url = (
        f"https://accounts.google.com/o/oauth2/{path}?access_type=offline&client_id=public-client"
        "&login_hint=user%40example.com&prompt=select_account&scope=email+openid&state=public-state"
    )
    stdout = f"auth_url\t{auth_url}\nstate_reused\tfalse\nraw diagnostic line: should-not-leak\n"

    # When / Then
    assert gogcli_runtime.extract_gogcli_auth_url(stdout) == auth_url


@pytest.mark.parametrize(
    "stdout",
    [
        "auth_url\thttps://accounts.google.com.example.test/o/oauth2/auth?client_id=x\n",
        "auth_url\thttps://accounts.google.com/o/oauth2/token?client_id=x\n",
        "auth_url\thttp://accounts.google.com/o/oauth2/auth?client_id=x\n",
    ],
)
def test_extract_auth_url_refuses_anything_but_googles_consent_page(stdout: str) -> None:
    assert gogcli_runtime.extract_gogcli_auth_url(stdout) is None


def _listed(email: str, **checked: object) -> dict[str, object]:
    return {"email": email, "client": "default", "services": ["gmail"], "auth": "oauth", **checked}


def test_parse_auth_status_sanitizes_raw_gog_output() -> None:
    # Given
    stdout = json.dumps({"accounts": [_listed("maraclaw@example.com", valid=True, note="should-not-leak")]}, indent=2)
    stderr = "debug trace: should-not-leak"

    # When
    status = gogcli_runtime.parse_gogcli_auth_status(stdout=stdout, stderr=stderr, exit_code=0)

    # Then
    assert status.authenticated is True
    assert status.account_hint == "maraclaw@example.com"
    assert status.detail == "Authenticated"
    serialized = status.model_dump()
    assert "stdout" not in serialized
    assert "stderr" not in serialized
    assert "should-not-leak" not in repr(serialized)


def test_parse_auth_status_names_the_account_whose_token_works() -> None:
    stdout = json.dumps(
        {
            "accounts": [
                _listed("revoked@example.com", valid=False, error="invalid_grant"),
                _listed("works@example.com", valid=True),
            ]
        }
    )

    status = gogcli_runtime.parse_gogcli_auth_status(stdout=stdout, stderr="", exit_code=0)

    assert status.authenticated is True
    assert status.account_hint == "works@example.com"


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps({"accounts": [_listed("user@example.com", valid=False, error="invalid_grant")]}),
        json.dumps({"accounts": [_listed("user@example.com")]}),
        json.dumps({"accounts": []}),
        "Logged in as user@example.com",
    ],
    ids=["refused-token", "unchecked", "no-account", "not-json"],
)
def test_parse_auth_status_needs_a_token_that_gog_checked(stdout: str) -> None:
    """`gog auth list --check` exits 0 and still names the account when its token or keyring entry is refused."""
    status = gogcli_runtime.parse_gogcli_auth_status(stdout=stdout, stderr="", exit_code=0)

    assert status.authenticated is False
    assert status.account_hint is None
    assert status.detail == "Not authenticated"


def test_parse_auth_status_handles_unauthenticated_output_safely() -> None:
    # Given
    stdout = "not logged in; run gog auth login"
    stderr = "debug trace: should-not-leak"
    parse_auth_status = gogcli_runtime.parse_gogcli_auth_status

    # When
    status = parse_auth_status(stdout=stdout, stderr=stderr, exit_code=1)

    # Then
    assert status.authenticated is False
    assert status.account_hint is None
    assert status.detail == "Not authenticated"
    assert "should-not-leak" not in repr(status.model_dump())
