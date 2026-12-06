import json
import sqlite3
import sys
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from pywhales import DockerClient
from pywhales.exceptions import DockerException, DockerTimeout, NoSuchContainer

from app.config import Settings, get_settings
from app.core.domain.agents import AgentStatus
from app.core.json_types import JsonObject
from app.dao.agent_mcp_dao import agent_mcp_server_dao
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services import agent_manager as agent_manager_module, enterprise_llm, guest_identity
from app.services.agent_manager import (
    OPENAI_OAUTH_PROFILE_ID,
    XAI_OAUTH_PROFILE_ID,
    AgentManager,
)
from app.services.guest_admission import GuestStartPreflightError
from app.services.guest_identity import (
    AGENT_LABEL,
    GUEST_STOP_TIMEOUT_SECONDS,
    OAUTH_DOCTOR_LABEL,
    oauth_doctor_container_name,
)
from app.services.guest_limits import GuestLimits
from app.services.tavily.tokens import parse_proxy_token


@pytest.fixture(autouse=True)
def fake_token_preparation(monkeypatch):
    monkeypatch.setattr(AgentManager, "_prepare_tavily_proxy_token", AsyncMock())
    monkeypatch.setattr(agent_mcp_server_dao, "list_for_agent", AsyncMock(return_value=[]))


class RecordingContainerApi:
    def __init__(self, inspect_result=None, inspect_error=None, stop_error=None, remove_error=None, force_removals=()):
        self.inspect_result = inspect_result
        self.inspect_error = inspect_error
        self.stop_error = stop_error
        self.remove_error = remove_error
        self.inspect_calls = []
        self.stop_calls = []
        self.remove_calls = []
        # Forced removals (the OAuth doctor's) answer from this queue, then succeed.
        self.force_removals = list(force_removals)
        self.force_remove_calls = []

    def inspect(self, container_id):
        self.inspect_calls.append(container_id)
        if self.inspect_error is not None:
            raise self.inspect_error
        if self.inspect_result is None:
            raise NoSuchContainer(["docker", "inspect", container_id], 1)
        if hasattr(self.inspect_result, "id") and container_id not in (
            self.inspect_result.id,
            self.inspect_result.name,
        ):
            raise NoSuchContainer(["docker", "inspect", container_id], 1)
        return self.inspect_result

    def stop(self, container_id, **kwargs):
        self.stop_calls.append((container_id, kwargs))
        if self.stop_error is not None:
            raise self.stop_error

    def remove(self, containers, *, force=False):
        if force:
            self.force_remove_calls.append(containers)
            if self.force_removals:
                raise self.force_removals.pop(0)
            return
        self.remove_calls.append(containers)
        if self.remove_error is not None:
            raise self.remove_error


class RecordingImageApi:
    def exists(self, _reference):
        return True


class RecordingDockerClient:
    def __init__(
        self,
        inspect_result=None,
        inspect_error=None,
        stop_error=None,
        remove_error=None,
        run_error=None,
        force_removals=(),
    ):
        self.container = RecordingContainerApi(
            inspect_result=inspect_result,
            inspect_error=inspect_error,
            stop_error=stop_error,
            remove_error=remove_error,
            force_removals=force_removals,
        )
        self.image = RecordingImageApi()
        self.system = SimpleNamespace(info=lambda: SimpleNamespace(logging_driver="json-file"))
        self.run_error = run_error
        self.run_args = None
        self.run_kwargs = None
        self.run_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def run(self, *args, **kwargs):
        self.run_calls.append((args, kwargs))
        if kwargs.get("detach"):
            self.run_args = args
            self.run_kwargs = kwargs
        if self.run_error is not None:
            raise self.run_error
        return SimpleNamespace(id="container-1234567890") if kwargs.get("detach") else ""


class GuestSettings:
    def __init__(self, wrapped_settings: Settings, storage_root: str | None = None):
        self.wrapped_settings = wrapped_settings
        self.STORAGE_LOCAL_ROOT = storage_root if storage_root is not None else wrapped_settings.STORAGE_LOCAL_ROOT

    def __getattr__(self, name: str):
        return getattr(self.wrapped_settings, name)


SKILL_WORKSHOP_PINNED: JsonObject = {"config": {"autonomous": {"mode": "off"}}}


def test_generate_openclaw_config_leaves_the_memory_plugin_to_the_guest_image(monkeypatch, tmp_path):
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    manager = AgentManager.__new__(AgentManager)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Memory Agent", creator_id=uuid.uuid4(), primary_model_id=None)

    # When
    config: dict[str, Any] = manager._generate_openclaw_config(agent, model=None)

    # Then
    assert "memory" not in config
    assert config["plugins"] == {"entries": {"skill-workshop": SKILL_WORKSHOP_PINNED}}
    assert config["meta"] == {"migrations": {"skillWorkshopPlugin": True}}
    assert "memorySearch" not in config["agents"]["defaults"]


def test_generate_openclaw_config_confines_session_tools_to_the_current_conversation(monkeypatch, tmp_path):
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    manager = AgentManager.__new__(AgentManager)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Session Agent", creator_id=uuid.uuid4(), primary_model_id=None)

    # When
    config: dict[str, Any] = manager._generate_openclaw_config(agent, model=None)

    # Then
    assert config["tools"] == {
        "deny": ["web_search", "web_fetch", "skill_workshop", "automations", "sessions_create"],
        "web": {"search": {"enabled": False}, "fetch": {"enabled": False}},
        "sessions": {"visibility": "self"},
        "toolSearch": {
            "exclude": [
                {"source": "openclaw", "name": "knowledge_remember"},
                {"source": "openclaw", "name": "knowledge_grep"},
                {"source": "openclaw", "name": "knowledge_lookup"},
                {"source": "openclaw", "name": "knowledge_record"},
                {"source": "openclaw", "name": "deep_research"},
            ]
        },
        "codeMode": False,
    }


CONTROL_UI = {"enabled": False, "allowedOrigins": ["http://localhost:18789", "http://127.0.0.1:18789"]}


def test_generate_openclaw_config_seeds_exact_control_ui_origins_and_keeps_token(monkeypatch, tmp_path):
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    manager = AgentManager.__new__(AgentManager)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Origins Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    (agent_dir / ".openclaw-gateway-token").write_text("persisted-gateway-token", encoding="utf-8")

    # When
    config: dict[str, Any] = manager._generate_openclaw_config(agent, model=None)

    # Then
    assert config["gateway"] == {
        "mode": "local",
        "bind": "lan",
        "port": 18789,
        "auth": {"mode": "token", "token": "persisted-gateway-token"},
        "controlUi": CONTROL_UI,
    }


def test_write_guest_config_adds_control_ui_origins_to_legacy_config_without_rotating_token(monkeypatch, tmp_path):
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "_guest_config_fingerprints", {})
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid.uuid4(), name="Legacy Agent", creator_id=uuid.uuid4())
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    (agent_dir / ".openclaw-gateway-token").write_text("legacy-gateway-token", encoding="utf-8")
    config_path = agent_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "gateway": {
                    "mode": "local",
                    "bind": "lan",
                    "port": 18789,
                    "auth": {"mode": "token", "token": "legacy-gateway-token"},
                }
            }
        ),
        encoding="utf-8",
    )

    # When
    manager.write_guest_config(agent, primary=None)

    # Then
    gateway = json.loads(config_path.read_text(encoding="utf-8"))["gateway"]
    assert gateway["controlUi"] == CONTROL_UI
    assert gateway["auth"] == {"mode": "token", "token": "legacy-gateway-token"}
    assert (gateway["bind"], gateway["port"]) == ("lan", 18789)


def test_write_guest_config_rewrites_a_guest_cached_under_the_previous_fingerprint(monkeypatch, tmp_path):
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "_guest_config_fingerprints", {})
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid.uuid4(), name="Upgraded Agent", creator_id=uuid.uuid4())
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    config_path = agent_dir / "openclaw.json"
    config_path.write_text("{}", encoding="utf-8")
    current = manager._guest_config_fingerprint(primary=None, fallback=None)
    agent_manager_module._guest_config_fingerprints[str(agent.id)] = "|".join(
        ["native-gateway-rpc-v1", *current.split("|")[1:]]
    )

    # When
    manager.write_guest_config(agent, primary=None)

    # Then
    stored = json.loads(config_path.read_text(encoding="utf-8"))
    assert stored["tools"]["sessions"] == {"visibility": "self"}


def test_write_guest_config_leaves_native_transport_files_to_the_turn_path(monkeypatch, tmp_path):
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module, "_guest_config_fingerprints", {})
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid.uuid4(), name="Cached Agent", creator_id=uuid.uuid4())
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    legacy = agent_dir / ".maraclaw-poll.mjs"
    legacy.write_text("modified legacy script", encoding="utf-8")

    for _ in range(2):
        config_path = manager.write_guest_config(agent, primary=None)
        assert config_path is not None

    # `execute_gateway_turn` stages the adapter and retires legacy assets; the config write does neither.
    assert not (agent_dir / ".maraclaw-rpc.mjs").exists()
    assert legacy.read_text(encoding="utf-8") == "modified legacy script"


def test_generate_openclaw_config_maps_grok_subscription_to_xai_plugin(monkeypatch):
    settings = GuestSettings(agent_manager_module.settings)
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    manager = AgentManager.__new__(AgentManager)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Grok Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    primary: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="grok",
        model="grok-4.8",
        api_key_encrypted="xai-sub-access-token",
        auth_kind="grok_subscription",
        label="Grok SuperGrok",
    )
    fallback: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="xai",
        model="grok-4.5",
        api_key_encrypted="xai-fallback-token",
        base_url=None,
        auth_kind="api_key",
        label="Grok fallback",
    )

    config: dict[str, Any] = manager._generate_openclaw_config(agent, primary, fallback=fallback)

    assert "agent" not in config
    assert config["agents"]["defaults"]["model"]["primary"] == "xai/grok-4.8"
    assert config["agents"]["defaults"]["model"]["fallbacks"] == ["xai/grok-4.5"]
    assert config["agents"]["defaults"]["models"]["xai/grok-4.8"] == {"alias": "primary"}
    assert config["env"]["vars"]["XAI_API_KEY"] == "xai-fallback-token"
    assert "GROK_API_KEY" not in config["env"]["vars"]
    assert config["auth"]["profiles"][XAI_OAUTH_PROFILE_ID] == {"provider": "xai", "mode": "oauth"}
    assert config["auth"]["order"]["xai"] == [XAI_OAUTH_PROFILE_ID]
    assert "hooks" not in config
    assert config["gateway"]["mode"] == "local"
    assert config["gateway"]["bind"] == "lan"
    assert "heartbeat" not in config["agents"]["defaults"]
    assert "memory" not in config
    assert "memorySearch" not in config["agents"]["defaults"]
    assert config["env"]["vars"]["MARACLAW_API_BASE"] == "http://maraclaw-engine:8000"


def test_generate_openclaw_config_omits_invalid_xai_console_key(monkeypatch):
    settings = GuestSettings(agent_manager_module.settings)
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    manager = AgentManager.__new__(AgentManager)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Grok Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    primary: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="grok",
        model="grok-4.8",
        api_key_encrypted="hgklshglsjgh-not-a-key",
        base_url=None,
        auth_kind="api_key",
        label="Grok 4.6",
    )

    config: dict[str, Any] = manager._generate_openclaw_config(agent, primary)

    assert "XAI_API_KEY" not in config["env"]["vars"]
    assert "auth" not in config


def test_write_guest_config_keeps_the_guest_memory_plugin_with_empty_process_cache(monkeypatch, tmp_path) -> None:
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "_guest_config_fingerprints", {})
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid.uuid4(), name="Memory Agent", creator_id=uuid.uuid4())
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    config_path = agent_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "memory": {"search": {"enabled": False, "provider": "auto"}},
                "plugins": {
                    "slots": {"memory": "knowledge"},
                    "entries": {
                        "custom": {"enabled": True, "config": {"keep": "custom-value"}},
                        "knowledge": {"enabled": True},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # When
    path = manager.write_guest_config(agent, primary=None)

    # Then
    assert path == config_path
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert "memory" not in config
    assert "memorySearch" not in config["agents"]["defaults"]
    assert config["plugins"] == {
        "slots": {"memory": "knowledge"},
        "entries": {
            "custom": {"enabled": True, "config": {"keep": "custom-value"}},
            "knowledge": {"enabled": True},
            "skill-workshop": SKILL_WORKSHOP_PINNED,
        },
    }


def test_xai_oauth_profile_is_declared_live_and_stored_only_by_the_creation_path(monkeypatch, tmp_path) -> None:
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    monkeypatch.setattr(agent_manager_module, "decrypt_data", lambda raw, _key: raw)
    manager = AgentManager.__new__(AgentManager)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    agent: Any = SimpleNamespace(
        id=agent_id, name="Grok Agent", creator_id=uuid.uuid4(), primary_model_id=None, gogcli_enabled=False
    )
    expires = datetime.now(UTC) + timedelta(hours=2)
    primary: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="grok",
        model="grok-4.8",
        api_key_encrypted="xai-sub-access-token",
        refresh_token_encrypted="xai-sub-refresh-token",
        token_expires_at=expires,
        auth_kind="grok_subscription",
        label="Grok SuperGrok",
    )

    path = manager.write_guest_config(agent, primary=primary, selected=primary)

    assert path is not None
    assert path == agent_dir / "openclaw.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert "XAI_API_KEY" not in config["env"]["vars"]
    assert config["auth"]["profiles"][XAI_OAUTH_PROFILE_ID]["mode"] == "oauth"
    assert not (agent_dir / "agents/main/agent/auth-profiles.json").exists()
    assert not (agent_dir / "credentials/oauth.json").exists()

    manager._prepare_guest_state(agent, agent_manager_module._GuestModels(primary, None), agent_dir)

    profiles = json.loads((agent_dir / "agents" / "main" / "agent" / "auth-profiles.json").read_text(encoding="utf-8"))
    cred = profiles["profiles"][XAI_OAUTH_PROFILE_ID]
    assert cred["type"] == "oauth"
    assert cred["provider"] == "xai"
    assert cred["access"] == "xai-sub-access-token"
    assert cred["refresh"] == "xai-sub-refresh-token"
    assert cred["expires"] == int(expires.timestamp() * 1000)
    legacy = json.loads((agent_dir / "credentials" / "oauth.json").read_text(encoding="utf-8"))
    assert legacy["xai"]["access"] == "xai-sub-access-token"


def test_generate_openclaw_config_maps_chatgpt_subscription_to_openai_oauth(monkeypatch):
    settings = GuestSettings(agent_manager_module.settings)
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    manager = AgentManager.__new__(AgentManager)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="ChatGPT Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    primary: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model="gpt-5.4",
        api_key_encrypted="sk-not-used",
        auth_kind="chatgpt_subscription",
        label="ChatGPT",
    )
    fallback: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model="gpt-6.2-sol",
        api_key_encrypted="sk-openai-key",
        base_url=None,
        auth_kind="api_key",
        label="GPT API",
    )

    config: dict[str, Any] = manager._generate_openclaw_config(agent, primary, fallback=fallback)

    assert config["agents"]["defaults"]["model"]["primary"] == "openai/gpt-5.4"
    assert config["env"]["vars"]["OPENAI_API_KEY"] == "sk-openai-key"
    assert config["auth"]["profiles"][OPENAI_OAUTH_PROFILE_ID] == {"provider": "openai", "mode": "oauth"}
    assert config["auth"]["order"]["openai"] == [OPENAI_OAUTH_PROFILE_ID]


def test_openai_oauth_profile_is_declared_live_and_stored_only_by_the_creation_path(monkeypatch, tmp_path) -> None:
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    monkeypatch.setattr(agent_manager_module, "decrypt_data", lambda raw, _key: raw)
    manager = AgentManager.__new__(AgentManager)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    agent: Any = SimpleNamespace(
        id=agent_id, name="ChatGPT Agent", creator_id=uuid.uuid4(), primary_model_id=None, gogcli_enabled=False
    )
    expires = datetime.now(UTC) + timedelta(hours=2)
    access = "eyJhbGciOiJub25lIn0.eyJjaGF0Z3B0X2FjY291bnRfaWQiOiJhY2N0LWxpdmUifQ.sig"
    primary: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model="gpt-5.4",
        api_key_encrypted=access,
        refresh_token_encrypted="oa-sub-refresh-token",
        token_expires_at=expires,
        auth_kind="chatgpt_subscription",
        label="ChatGPT",
        oauth_account_id="acct-from-row",
    )

    path = manager.write_guest_config(agent, primary=primary, selected=primary)

    assert path is not None
    assert path == agent_dir / "openclaw.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert "OPENAI_API_KEY" not in config["env"]["vars"]
    assert config["auth"]["profiles"][OPENAI_OAUTH_PROFILE_ID]["mode"] == "oauth"
    assert not (agent_dir / "agents/main/agent/auth-profiles.json").exists()
    assert not (agent_dir / "credentials/oauth.json").exists()

    manager._prepare_guest_state(agent, agent_manager_module._GuestModels(primary, None), agent_dir)

    profiles = json.loads((agent_dir / "agents" / "main" / "agent" / "auth-profiles.json").read_text(encoding="utf-8"))
    cred = profiles["profiles"][OPENAI_OAUTH_PROFILE_ID]
    assert cred["type"] == "oauth"
    assert cred["provider"] == "openai"
    assert cred["access"] == access
    assert cred["refresh"] == "oa-sub-refresh-token"
    assert cred["accountId"] == "acct-from-row"
    assert cred["expires"] == int(expires.timestamp() * 1000)
    legacy = json.loads((agent_dir / "credentials" / "oauth.json").read_text(encoding="utf-8"))
    assert legacy["openai"]["access"] == access
    assert legacy["openai"]["accountId"] == "acct-from-row"


def test_a_chatgpt_row_never_fills_the_xai_profile(monkeypatch, tmp_path) -> None:
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(agent_manager_module.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    monkeypatch.setattr(agent_manager_module, "decrypt_data", lambda raw, _key: raw)
    manager = AgentManager.__new__(AgentManager)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    agent: Any = SimpleNamespace(
        id=agent_id, name="ChatGPT Agent", creator_id=uuid.uuid4(), primary_model_id=None, gogcli_enabled=False
    )
    access = ".".join(("a" * 30, "b" * 30, "c" * 30))
    primary: Any = SimpleNamespace(
        id=uuid.uuid4(),
        provider="openai",
        model="gpt-5.6-terra",
        api_key_encrypted=access,
        refresh_token_encrypted="oa-sub-refresh-token",
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="chatgpt_subscription",
        label="ChatGPT",
    )

    manager._prepare_guest_state(agent, agent_manager_module._GuestModels(primary, None), agent_dir)

    profiles = json.loads((agent_dir / "agents" / "main" / "agent" / "auth-profiles.json").read_text(encoding="utf-8"))
    assert set(profiles["profiles"]) == {OPENAI_OAUTH_PROFILE_ID}
    legacy = json.loads((agent_dir / "credentials" / "oauth.json").read_text(encoding="utf-8"))
    assert set(legacy) == {"openai"}


def _grok_subscription_model(tenant_id: uuid.UUID | None = None) -> LLMModelRecord:
    return LLMModelRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        provider="grok",
        model="grok-4.8",
        label="SuperGrok",
        api_key_encrypted="engine-test-access",
        refresh_token_encrypted="engine-test-refresh",
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="grok_subscription",
    )


def test_write_guest_config_does_not_recreate_migrated_oauth_files(monkeypatch, tmp_path) -> None:
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    monkeypatch.setattr(agent_manager_module, "decrypt_data", lambda raw, _key: raw)
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid.uuid4(), name="Grok Agent", creator_id=uuid.uuid4())
    agent_dir = tmp_path / str(agent.id)
    db_path = agent_dir / "state" / "openclaw.sqlite"
    db_path.parent.mkdir(parents=True)
    store = {"version": 1, "profiles": {XAI_OAUTH_PROFILE_ID: {"type": "oauth", "provider": "xai"}}}
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        conn.execute("INSERT INTO config_machine_state VALUES ('authProfiles.store', ?)", (json.dumps(store),))
    original_db = db_path.read_bytes()

    assert manager.write_guest_config(agent, primary=_grok_subscription_model()) == agent_dir / "openclaw.json"

    assert not (agent_dir / "agents/main/agent/auth-profiles.json").exists()
    assert not (agent_dir / "credentials/oauth.json").exists()
    assert db_path.read_bytes() == original_db


def _chatgpt_subscription_model(tenant_id: uuid.UUID | None = None) -> LLMModelRecord:
    return LLMModelRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        provider="openai",
        model="gpt-5.6-terra",
        label="ChatGPT",
        api_key_encrypted="engine-test-access",
        refresh_token_encrypted="engine-test-refresh",
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="chatgpt_subscription",
        oauth_account_id="acct-test",
    )


def _store_oauth_profiles(agent_dir, *profile_ids: str) -> None:
    db_path = agent_dir / "state" / "openclaw.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = {"version": 1, "profiles": {profile_id: {"type": "oauth"} for profile_id in profile_ids}}
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        conn.execute("INSERT INTO config_machine_state VALUES ('authProfiles.store', ?)", (json.dumps(store),))


@pytest.mark.parametrize(
    ("primary", "fallback", "stored", "leftover", "needed"),
    [
        pytest.param("api", None, (), None, False, id="no subscription slot"),
        pytest.param("grok", None, (XAI_OAUTH_PROFILE_ID,), None, False, id="slot present and profile stored"),
        pytest.param("grok", None, (), None, True, id="slot present and profile missing"),
        pytest.param("chatgpt", None, (OPENAI_OAUTH_PROFILE_ID,), None, False, id="chatgpt slot and profile stored"),
        pytest.param("chatgpt", None, (XAI_OAUTH_PROFILE_ID,), None, True, id="chatgpt profile missing, xai stored"),
        pytest.param("grok", "chatgpt", (XAI_OAUTH_PROFILE_ID,), None, True, id="fallback profile missing"),
        pytest.param("api", None, (), "agents/main/agent/auth-profiles.json", True, id="leftover profile store only"),
        pytest.param("api", None, (), "credentials/oauth.json", True, id="leftover credentials file only"),
        pytest.param("grok", None, (XAI_OAUTH_PROFILE_ID,), "credentials/oauth.json", True, id="stored and leftover"),
        pytest.param("grok-without-credential", None, (), None, False, id="row without a credential"),
    ],
)
def test_oauth_import_needed_follows_the_selected_logins_and_the_files_left_behind(
    monkeypatch, tmp_path, primary, fallback, stored, leftover, needed
) -> None:
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    monkeypatch.setattr(agent_manager_module, "decrypt_data", lambda raw, _key: raw)
    refresh = AsyncMock()
    monkeypatch.setattr(agent_manager_module, "ensure_fresh_access_token", refresh)
    manager = AgentManager.__new__(AgentManager)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    if stored:
        _store_oauth_profiles(agent_dir, *stored)
    if leftover is not None:
        (agent_dir / leftover).parent.mkdir(parents=True, exist_ok=True)
        (agent_dir / leftover).write_text("{}", encoding="utf-8")
    rows = {
        "api": LLMModelRecord(
            id=uuid.uuid4(), provider="anthropic", model="opus", label="Opus", api_key_encrypted="sk-test"
        ),
        "grok": _grok_subscription_model(),
        "grok-without-credential": replace(_grok_subscription_model(), api_key_encrypted=""),
        "chatgpt": _chatgpt_subscription_model(),
    }

    result = manager.oauth_import_needed(agent_id, rows[primary], rows[fallback] if fallback else None)

    assert result is needed
    refresh.assert_not_awaited()


HAND_OFF_FILES = ("agents/main/agent/auth-profiles.json", "credentials/oauth.json")


def _grok_creation_world(monkeypatch, tmp_path, docker_client):
    """A manager that creates the guest of an agent assigned a Grok subscription its state does not hold yet."""
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    monkeypatch.setattr(agent_manager_module, "get_model_api_key", lambda row: row.api_key_encrypted)
    monkeypatch.setattr(agent_manager_module, "decrypt_data", lambda raw, _key: raw)
    manager = AgentManager.__new__(AgentManager)
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    tenant_id = uuid.uuid4()
    primary = _grok_subscription_model(tenant_id)
    agent = AgentRecord(
        id=uuid.uuid4(), name="Grok Agent", creator_id=uuid.uuid4(), tenant_id=tenant_id, primary_model_id=primary.id
    )
    agent_dir = tmp_path / str(agent.id)
    agent_dir.mkdir()
    monkeypatch.setattr(manager, "_materialize_agent_dir", AsyncMock(return_value=agent_dir))
    monkeypatch.setattr(enterprise_llm, "ensure_agent_company_models", AsyncMock(return_value=agent))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", AsyncMock(return_value=()))
    monkeypatch.setattr(agent_manager_module.llm_model_dao, "get_many", AsyncMock(return_value=[primary]))
    monkeypatch.setattr(agent_manager_module, "ensure_fresh_access_token", AsyncMock(return_value=primary))
    limits = GuestLimits(memory_bytes=5 * 1024**3, cpus=2.5, cpu_shares=None, pids_limit=512, tier=None)
    monkeypatch.setattr(agent_manager_module, "resolve_guest_limits", AsyncMock(return_value=limits))
    return manager, agent, agent_dir, limits


async def test_replace_container_migrates_xai_oauth_before_gateway(monkeypatch, tmp_path) -> None:
    docker_client = RecordingDockerClient()
    manager, agent, agent_dir, limits = _grok_creation_world(monkeypatch, tmp_path, docker_client)
    image = agent_manager_module.settings.MARACLAW_OPENCLAW_IMAGE

    assert await manager.replace_container(agent) == "container-1234567890"

    (doctor_args, doctor_kwargs), (gateway_args, gateway_kwargs) = docker_client.run_calls
    assert doctor_args == (image, ["openclaw", "doctor", "--fix", "--non-interactive"])
    assert gateway_args == (image, ["openclaw", "gateway"])
    assert doctor_kwargs == {
        "pull": "never",
        "remove": True,
        "name": oauth_doctor_container_name(agent.id),
        "labels": {OAUTH_DOCTOR_LABEL: str(agent.id)},
        "volumes": gateway_kwargs["volumes"],
        "envs": gateway_kwargs["envs"],
        "memory": limits.memory_bytes,
        "memory_swap": limits.memory_bytes,
        "cpus": limits.cpus,
        "pids_limit": limits.pids_limit,
    }
    assert not (agent_dir / "state/openclaw.sqlite").exists()
    assert not (agent_dir / "agents/main/agent/openclaw-agent.sqlite").exists()


async def test_the_oauth_doctor_has_its_own_name_and_a_label_no_ownership_reader_matches(monkeypatch, tmp_path) -> None:
    # Given a creation that runs the doctor.
    docker_client = RecordingDockerClient()
    manager, agent, _agent_dir, _limits = _grok_creation_world(monkeypatch, tmp_path, docker_client)
    _ = await manager.replace_container(agent)
    # Then the doctor's name is derived from the agent and is not the guest's, and any old doctor of that name was
    # force-removed before the run.
    (_doctor_args, doctor_kwargs), _gateway = docker_client.run_calls
    name = oauth_doctor_container_name(agent.id)
    assert doctor_kwargs["name"] == name != guest_identity.guest_container_name(agent.id)
    assert docker_client.container.force_remove_calls == [[name]]
    # And the engine's reader of the guest label sees no owner on it, so no guest scan counts it as the agent's guest.
    labels = doctor_kwargs["labels"]
    assert isinstance(labels, dict)
    assert AGENT_LABEL not in labels
    doctor = SimpleNamespace(id="doctor-1", name=name, config=SimpleNamespace(labels=labels), host_config=None)
    client: Any = SimpleNamespace(container=SimpleNamespace(inspect=lambda _reference: doctor))
    identity = guest_identity._inspect(client, name)
    assert identity is not None
    assert identity.agent_id is None


async def test_replace_container_removes_the_hand_off_files_a_doctor_leaves_behind(monkeypatch, tmp_path) -> None:
    # Given a doctor that exits 0 without importing, so it archives nothing.
    docker_client = RecordingDockerClient()
    manager, agent, agent_dir, _limits = _grok_creation_world(monkeypatch, tmp_path, docker_client)
    files_when_run: list[list[bool]] = []
    run = docker_client.run

    def run_recording_the_files(image, command, **kwargs):
        if command[1] == "doctor":
            files_when_run.append([(agent_dir / name).exists() for name in HAND_OFF_FILES])
        return run(image, command, **kwargs)

    monkeypatch.setattr(docker_client, "run", run_recording_the_files)
    # When the guest is created.
    assert await manager.replace_container(agent) == "container-1234567890"
    # Then the files were there for the doctor, and none is left beside the new gateway.
    assert files_when_run == [[True, True]]
    assert [(agent_dir / name).exists() for name in HAND_OFF_FILES] == [False, False]


@pytest.mark.parametrize("state", ["no subscription slot", "login stored"])
async def test_replace_container_deletes_leftover_hand_off_files_without_running_a_doctor(
    monkeypatch, tmp_path, state
) -> None:
    # Given a guest with leftover hand-off files and no login to import: no subscription slot, or its login stored.
    docker_client = RecordingDockerClient()
    manager, agent, agent_dir, _limits = _grok_creation_world(monkeypatch, tmp_path, docker_client)
    if state == "login stored":
        _store_oauth_profiles(agent_dir, XAI_OAUTH_PROFILE_ID)
    else:
        agent.primary_model_id = None
    for name in HAND_OFF_FILES:
        (agent_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (agent_dir / name).write_text("{}", encoding="utf-8")
    # When the guest is created.
    assert await manager.replace_container(agent) == "container-1234567890"
    # Then only the gateway ran, with no doctor of any name, and none of the files is left beside it.
    ((gateway_args, _gateway_kwargs),) = docker_client.run_calls
    assert gateway_args[1] == ["openclaw", "gateway"]
    assert docker_client.container.force_remove_calls == []
    assert [(agent_dir / name).exists() for name in HAND_OFF_FILES] == [False, False]


@pytest.mark.parametrize(
    ("failure", "exit_code"),
    [
        pytest.param(
            DockerException(["docker", "run", "-e", "TOKEN=argv-secret"], 125, b"stdout-secret", b"stderr-secret"),
            125,
            id="daemon error with captured output",
        ),
        pytest.param(
            DockerTimeout(["docker", "run", "-e", "TOKEN=argv-secret"], -9, b"stdout-secret", b"stderr-secret"),
            -9,
            id="timeout",
        ),
        pytest.param(RuntimeError("secret detail"), None, id="an error without an exit code"),
    ],
)
def test_a_failed_doctor_logs_its_exit_code_and_nothing_the_cli_captured(
    monkeypatch, failure: Exception, exit_code: int | None
) -> None:
    # Given a doctor whose CLI ends with an error, and an error log to read.
    client: Any = RecordingDockerClient(run_error=failure)
    log = MagicMock()
    monkeypatch.setattr(agent_manager_module, "logger", log)
    limits = GuestLimits(memory_bytes=5 * 1024**3, cpus=2.5, cpu_shares=None, pids_limit=512, tier=None)
    # When the migration runs.
    with pytest.raises(type(failure)):
        AgentManager._migrate_guest_oauth(
            client, uuid.uuid4(), "image:1", ("/state", "/state-in-guest", "rw"), {}, limits
        )
    # Then the error line carries the exit code when the failure has one, and nothing it captured.
    message, *args = log.error.call_args.args
    assert f"exit_code={exit_code}" in message.format(*args)
    assert "secret" not in repr(log.mock_calls)


FAILED_DOCTOR_RUNS = pytest.mark.parametrize(
    "run_error",
    [DockerTimeout(["docker", "run"], -9), DockerException(["docker", "run"], 125)],
    ids=["timeout", "daemon-error"],
)


@FAILED_DOCTOR_RUNS
async def test_replace_container_force_removes_a_failed_doctor_and_starts_no_gateway(
    monkeypatch, tmp_path, run_error
) -> None:
    # Given a doctor whose local CLI ended with an error.
    docker_client = RecordingDockerClient(run_error=run_error)
    manager, agent, _agent_dir, _limits = _grok_creation_world(monkeypatch, tmp_path, docker_client)
    # When the guest is created.
    container_id = await manager.replace_container(agent)
    # Then the named doctor was force-removed before the run and again after the failure, and the start failed.
    name = oauth_doctor_container_name(agent.id)
    assert docker_client.container.force_remove_calls == [[name], [name]]
    assert container_id is None
    assert len(docker_client.run_calls) == 1


@FAILED_DOCTOR_RUNS
async def test_replace_container_refuses_to_start_beside_a_failed_doctor_it_cannot_remove(
    monkeypatch, tmp_path, run_error
) -> None:
    # Given a doctor whose CLI ended with an error and whose removal fails (the first removal finds no old doctor).
    docker_client = RecordingDockerClient(
        run_error=run_error,
        force_removals=[NoSuchContainer(["docker", "rm"], 1), DockerException(["docker", "rm"], 1)],
    )
    manager, agent, _agent_dir, _limits = _grok_creation_world(monkeypatch, tmp_path, docker_client)
    # When the guest is created.
    with pytest.raises(GuestStartPreflightError) as refused:
        _ = await manager.replace_container(agent)
    # Then the start fails as a runtime failure and no gateway was run.
    assert refused.value.code == "runtime_failed"
    assert len(docker_client.run_calls) == 1


@pytest.mark.parametrize(
    ("enabled", "proxy_base", "expected_base"),
    [
        (True, " https://proxy.example/tavily/// ", "https://proxy.example/tavily"),
        (True, " ", "http://maraclaw-engine:8000/api/tavily"),
        (False, "https://proxy.example/tavily", None),
    ],
)
async def test_start_container_writes_openclaw_config_at_state_root_and_passes_env(
    monkeypatch, tmp_path, enabled, proxy_base, expected_base
):
    # Given
    monkeypatch.setattr(agent_manager_module, "settings", get_settings())
    monkeypatch.setattr(agent_manager_module.settings, "SECRET_KEY", "creation-test-secret")
    monkeypatch.setattr(agent_manager_module.settings, "OPENCLAW_ENGINE_BASE_URL", "http://maraclaw-engine:8000")
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(settings, "TAVILY_PROXY_ENABLED", enabled)
    monkeypatch.setattr(settings, "TAVILY_PROXY_BASE_URL", proxy_base)
    monkeypatch.setattr(settings, "TAVILY_API_KEY", "lk_upstream_secret_must_not_leak")
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient(
        inspect_result=SimpleNamespace(
            id="stale-container",
            name=f"maraclaw-agent-{str(agent_id)[:8]}",
            config=SimpleNamespace(labels={"maraclaw.agent_id": str(agent_id)}),
            host_config=SimpleNamespace(port_bindings={}),
        )
    )
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)

    async def materialize_agent_dir(requested_agent_id, *, restored=frozenset()):
        assert requested_agent_id == agent_id
        return agent_dir

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize_agent_dir)
    agent: Any = SimpleNamespace(
        id=agent_id,
        name="Memory Agent",
        creator_id=uuid.uuid4(),
        primary_model_id=None,
        gogcli_enabled=False,
        setup_pending=False,
        tenant_id=None,
        is_system=False,
    )

    # When
    container_id = await manager.replace_container(agent=agent)

    # Then
    assert container_id == "container-1234567890"
    host_config_path = agent_dir / "openclaw.json"
    assert host_config_path.exists()
    assert not (agent_dir / ".openclaw" / "openclaw.json").exists()
    config = json.loads(host_config_path.read_text(encoding="utf-8"))
    assert config["plugins"] == {"entries": {"skill-workshop": SKILL_WORKSHOP_PINNED}}
    assert (agent_dir / ".maraclaw-rpc.mjs").is_file()

    run_kwargs = docker_client.run_kwargs
    assert run_kwargs is not None
    assert docker_client.run_args == (
        settings.MARACLAW_OPENCLAW_IMAGE,
        ["openclaw", "gateway"],
    )
    assert len(docker_client.run_calls) == 1
    assert "entrypoint" not in run_kwargs
    assert docker_client.container.stop_calls
    assert docker_client.container.remove_calls
    assert run_kwargs["detach"] is True
    assert run_kwargs["name"] == f"maraclaw-agent-{agent.id}"
    assert run_kwargs["volumes"] == [(str(agent_dir), "/home/node/custom-state", "rw")]
    assert run_kwargs["envs"]["HOME"] == "/home/node"
    assert run_kwargs["envs"]["OPENCLAW_HOME"] == "/home/node"
    assert run_kwargs["envs"]["OPENCLAW_STATE_DIR"] == "/home/node/custom-state"
    assert run_kwargs["envs"]["OPENCLAW_CONFIG_PATH"] == "/home/node/custom-state/openclaw.json"
    assert config["agents"]["defaults"]["workspace"] == "${OPENCLAW_STATE_DIR}/workspace"
    assert config["skills"]["load"]["extraDirs"] == ["/home/node/.openclaw/skills"]
    assert run_kwargs["envs"]["OPENCLAW_GATEWAY_TOKEN"] == config["gateway"]["auth"]["token"]
    assert config["gateway"]["controlUi"] == CONTROL_UI
    assert run_kwargs["envs"]["MARACLAW_API_BASE"] == "http://maraclaw-engine:8000"
    envs = run_kwargs["envs"]
    assert "lk_upstream_secret_must_not_leak" not in envs.values()
    if enabled:
        assert envs["TAVILY_API_BASE"] == expected_base
        assert parse_proxy_token(envs["TAVILY_API_KEY"], secret="creation-test-secret") == agent_id
        assert config["skills"]["entries"]["tavily-search"]["env"] == {
            "TAVILY_API_BASE": envs["TAVILY_API_BASE"],
            "TAVILY_API_KEY": envs["TAVILY_API_KEY"],
        }
    else:
        assert "TAVILY_API_BASE" not in envs
        assert "TAVILY_API_KEY" not in envs
    assert run_kwargs["networks"] == [settings.DOCKER_NETWORK]
    assert run_kwargs["publish"] == [(f"127.0.0.1:{agent.container_port}", settings.OPENCLAW_GATEWAY_PORT)]
    assert run_kwargs["restart"] == "unless-stopped"
    assert run_kwargs["stop_timeout"] == GUEST_STOP_TIMEOUT_SECONDS
    assert run_kwargs["labels"] == {
        "maraclaw.agent_id": str(agent.id),
        "maraclaw.agent_name": agent.name,
    }


async def test_start_container_refreshes_native_memory_config(monkeypatch, tmp_path):
    # Given
    settings = GuestSettings(agent_manager_module.settings, storage_root=str(tmp_path))
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    (agent_dir / "openclaw.json").write_text(
        json.dumps({"memory": {"search": {"enabled": False, "provider": "auto"}}}),
        encoding="utf-8",
    )
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient()
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)

    async def materialize_agent_dir(requested_agent_id, *, restored=frozenset()):
        assert requested_agent_id == agent_id
        return agent_dir

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize_agent_dir)
    agent: Any = SimpleNamespace(
        id=agent_id,
        name="Memory Agent",
        creator_id=uuid.uuid4(),
        primary_model_id=None,
        gogcli_enabled=False,
        setup_pending=False,
        tenant_id=None,
        is_system=False,
    )

    # When
    container_id = await manager.replace_container(agent=agent)

    # Then
    assert container_id == "container-1234567890"
    config = json.loads((agent_dir / "openclaw.json").read_text(encoding="utf-8"))
    assert "memory" not in config
    assert "memorySearch" not in config["agents"]["defaults"]
    assert config["plugins"] == {"entries": {"skill-workshop": SKILL_WORKSHOP_PINNED}}


async def test_start_container_returns_none_when_pywhales_client_is_missing(monkeypatch, tmp_path):
    # Given
    class FakeClientNotFoundError(Exception):
        pass

    monkeypatch.setattr(agent_manager_module, "ClientNotFoundError", FakeClientNotFoundError, raising=False)
    settings = GuestSettings(agent_manager_module.settings)
    monkeypatch.setattr(agent_manager_module, "settings", settings)
    agent_id = uuid.uuid4()
    agent_dir = tmp_path / str(agent_id)
    agent_dir.mkdir()
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient(run_error=FakeClientNotFoundError("docker cli missing"))
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)

    async def materialize_agent_dir(requested_agent_id, *, restored=frozenset()):
        assert requested_agent_id == agent_id
        return agent_dir

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize_agent_dir)
    agent: Any = SimpleNamespace(
        id=agent_id,
        name="Missing Docker Agent",
        creator_id=uuid.uuid4(),
        primary_model_id=None,
        gogcli_enabled=False,
        setup_pending=False,
        tenant_id=None,
        is_system=False,
    )

    # When
    container_id = await manager.replace_container(agent=agent)

    # Then
    assert container_id is None
    assert agent.status == "error"
    assert docker_client.run_args is not None
    assert docker_client.run_args[0] == settings.MARACLAW_OPENCLAW_IMAGE


async def test_stop_container_clears_status_and_container_id_when_container_missing(monkeypatch):
    # Given
    class FakeNoSuchContainerError(Exception):
        pass

    monkeypatch.setattr(agent_manager_module, "NoSuchContainer", FakeNoSuchContainerError, raising=False)
    manager = AgentManager.__new__(AgentManager)
    agent_id = uuid.uuid4()
    docker_client = RecordingDockerClient(
        inspect_result=SimpleNamespace(
            id="missing-container",
            name="legacy-name",
            config=SimpleNamespace(labels={"maraclaw.agent_id": str(agent_id)}),
            host_config=SimpleNamespace(port_bindings={}),
        ),
        stop_error=FakeNoSuchContainerError("missing"),
    )
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    agent: Any = SimpleNamespace(id=agent_id, name="Missing Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "missing-container"
    agent.status = AgentStatus.RUNNING

    # When
    stopped = await manager.stop_container(agent)

    # Then
    assert stopped is True
    assert agent.status == "stopped"
    assert agent.container_id is None
    assert docker_client.container.stop_calls == [("missing-container", {"time": GUEST_STOP_TIMEOUT_SECONDS})]


async def test_remove_container_clears_only_container_id_when_container_missing(monkeypatch):
    # Given
    class FakeNoSuchContainerError(Exception):
        pass

    monkeypatch.setattr(agent_manager_module, "NoSuchContainer", FakeNoSuchContainerError, raising=False)
    manager = AgentManager.__new__(AgentManager)
    agent_id = uuid.uuid4()
    docker_client = RecordingDockerClient(
        inspect_result=SimpleNamespace(
            id="missing-container",
            name="legacy-name",
            config=SimpleNamespace(labels={"maraclaw.agent_id": str(agent_id)}),
            host_config=SimpleNamespace(port_bindings={}),
        ),
        stop_error=FakeNoSuchContainerError("missing"),
    )
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    agent: Any = SimpleNamespace(id=agent_id, name="Missing Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "missing-container"
    agent.container_port = 19876
    agent.status = AgentStatus.RUNNING

    # When
    removed = await manager.remove_container(agent)

    # Then
    assert removed is True
    assert agent.container_id is None
    assert agent.container_port == 19876
    assert docker_client.container.stop_calls == [("missing-container", {"time": GUEST_STOP_TIMEOUT_SECONDS})]


async def test_stop_and_remove_container_use_pywhales_api_stop_time_and_remove(monkeypatch):
    # Given
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid.uuid4(), name="Running Agent", creator_id=uuid.uuid4())
    docker_client = RecordingDockerClient(
        inspect_result=SimpleNamespace(
            id="running-container",
            name="legacy-name",
            config=SimpleNamespace(labels={"maraclaw.agent_id": str(agent.id)}),
            host_config=SimpleNamespace(port_bindings={}),
        )
    )
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    agent.container_id = "running-container"
    agent.container_port = 19876
    agent.status = AgentStatus.RUNNING

    # When
    stopped = await manager.stop_container(agent)
    agent.container_id = "running-container"
    removed = await manager.remove_container(agent)

    # Then
    assert stopped is True
    assert removed is True
    assert docker_client.container.stop_calls == [
        ("running-container", {"time": GUEST_STOP_TIMEOUT_SECONDS}),
        ("running-container", {"time": GUEST_STOP_TIMEOUT_SECONDS}),
    ]
    assert docker_client.container.remove_calls == [["running-container"]]
    assert agent.status == "stopped"
    assert agent.container_id is None
    assert agent.container_port is None


def test_get_container_status_reads_pywhales_fields(monkeypatch):
    # Given
    manager = AgentManager.__new__(AgentManager)
    inspected_container = SimpleNamespace(
        state=SimpleNamespace(running=True, status="running"),
        network_settings=SimpleNamespace(ports={"18789/tcp": [{"HostPort": "19876"}]}),
        created="2026-01-02T03:04:05Z",
    )
    docker_client = RecordingDockerClient(inspect_result=inspected_container)
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Status Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "status-container"
    agent.status = "running"

    # When
    status = manager.get_container_status(agent)

    # Then
    assert status == {
        "running": True,
        "status": "running",
        "ports": {"18789/tcp": [{"HostPort": "19876"}]},
        "created": "2026-01-02T03:04:05Z",
    }
    assert docker_client.container.inspect_calls == ["status-container"]


def test_get_container_status_returns_not_found_when_pywhales_inspect_misses(monkeypatch):
    # Given
    class FakeNoSuchContainerError(Exception):
        pass

    monkeypatch.setattr(agent_manager_module, "NoSuchContainer", FakeNoSuchContainerError, raising=False)
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient(inspect_error=FakeNoSuchContainerError("missing"))
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    agent: Any = SimpleNamespace(id=uuid.uuid4(), name="Missing Agent", creator_id=uuid.uuid4(), primary_model_id=None)
    agent.container_id = "missing-container"
    agent.status = "running"

    # When
    status = manager.get_container_status(agent)

    # Then
    assert status == {"running": False, "status": "not_found"}
    assert docker_client.container.inspect_calls == ["missing-container"]


async def test_lifecycle_methods_treat_missing_pywhales_client_as_docker_error(monkeypatch):
    # Given
    class FakeClientNotFoundError(Exception):
        pass

    monkeypatch.setattr(agent_manager_module, "ClientNotFoundError", FakeClientNotFoundError, raising=False)
    manager = AgentManager.__new__(AgentManager)
    docker_client = RecordingDockerClient(
        inspect_error=FakeClientNotFoundError("docker cli missing"),
        stop_error=FakeClientNotFoundError("docker cli missing"),
    )
    monkeypatch.setattr(manager, "docker_client", docker_client, raising=False)
    agent: Any = SimpleNamespace(
        id=uuid.uuid4(), name="Missing Docker Agent", creator_id=uuid.uuid4(), primary_model_id=None
    )
    agent.container_id = "container-without-cli"
    agent.container_port = 19876
    agent.status = "running"

    # When
    stopped = await manager.stop_container(agent)
    removed = await manager.remove_container(agent)
    status = manager.get_container_status(agent)

    # Then
    assert stopped is False
    assert removed is False
    assert status == {"running": False, "status": "error"}
    assert agent.container_id == "container-without-cli"
    assert agent.container_port == 19876


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS", "inf"),
        ("OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS", "nan"),
        ("OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS", -1),
        ("OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS", 0),
        ("OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS", "inf"),
    ],
)
def test_docker_deadline_settings_reject_values_the_client_cannot_take(name, value):
    # Given a deadline the Docker client would refuse while the engine imports its manager.
    # When settings load it.
    with pytest.raises(ValidationError) as rejected:
        Settings(**{name: value})
    # Then startup fails at configuration instead, on that field and not on an unrelated local value.
    assert (name,) in [error["loc"] for error in rejected.value.errors()]


@pytest.mark.parametrize(("deadline", "seconds", "expected"), [(0.5, 30, "error"), (0, 1, "not_found")])
def test_docker_cli_launches_end_at_the_configured_deadline(monkeypatch, deadline, seconds, expected):
    # Given a Docker CLI that answers "no such container" only after sleeping.
    script = f"import sys, time; time.sleep({seconds}); sys.exit('Error: No such container: guest')"
    monkeypatch.setattr(
        agent_manager_module, "DockerClient", partial(DockerClient, client_call=[sys.executable, "-c", script])
    )
    monkeypatch.setattr(agent_manager_module.settings, "OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS", deadline)
    manager = AgentManager()
    agent: Any = SimpleNamespace(container_id="guest", status="running")
    # When status is read through the manager's own client.
    started = monotonic()
    status = manager.get_container_status(agent)
    # Then a launch past the deadline is killed and reported, while a zero deadline lets it finish.
    assert status == {"running": False, "status": expected}
    assert monotonic() - started < 15
