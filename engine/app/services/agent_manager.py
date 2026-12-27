"""Agent lifecycle manager - Docker container management for OpenClaw Gateway instances."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal, TypedDict

from anyio import CancelScope
from fastapi import HTTPException
from httpx import HTTPError
from pywhales import ClientNotFoundError, Container, DockerClient
from pywhales.exceptions import DockerException, NoSuchContainer

from app.config import get_settings
from app.core.domain.agents import AgentStatus
from app.core.json_types import (
    JsonObject,
    is_str_dict,
    json_as_str_or,
    json_loads_value,
    json_object_from,
    object_call,
)
from app.core.logging import logger
from app.core.thread_slots import SlotsBusyError
from app.dao import llm_model_dao
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services import docker_cli_telemetry
from app.services.chatgpt_oauth import account_id_from_jwt
from app.services.chatgpt_subscription import (
    AUTH_KIND_CHATGPT_SUBSCRIPTION,
    ensure_fresh_access_token as ensure_chatgpt_token,
)
from app.services.docker_capacity import DockerBusyError, run_docker
from app.services.gogcli_persistence import restore_gogcli_state
from app.services.grok_oauth import XAI_OAUTH_CLIENT_ID
from app.services.grok_subscription import AUTH_KIND_GROK_SUBSCRIPTION, ensure_fresh_access_token as ensure_grok_token
from app.services.guest_admission import GuestStartPreflightError, assert_start_active, guest_admission
from app.services.guest_config_lane import GUEST_CONFIG_LANE, GUEST_CONFIG_SCOPES
from app.services.guest_environment import (
    GATEWAY_AUTH_ENV,
    GUEST_STATE_PATH,
    guest_environment,
    tavily_proxy_environment,
)
from app.services.guest_folder_copies import ContainerFate, put_back_with_container
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_identity import (
    GUEST_STOP_TIMEOUT_SECONDS,
    OAUTH_DOCTOR_LABEL,
    GuestOwnershipError,
    guest_container_name,
    guest_resolutions,
    oauth_doctor_container_name,
    owned_guest_containers,
    stop_guest_containers,
)
from app.services.guest_image import ensure_guest_image
from app.services.guest_limits import GuestLimits, resolve_guest_limits
from app.services.guest_logging import guest_log_options
from app.services.guest_ports import guest_port_candidates, is_port_bind_conflict
from app.services.guest_providers import (
    GuestEndpoints,
    guest_provider_env_key,
    guest_provider_id,
    guest_provider_placeholder,
    resolve_guest_endpoints,
)
from app.services.guest_resource_config import (
    has_guest_config,
    preserve_guest_resources,
    set_unreadable_config_aside,
    stored_guest_config,
)
from app.services.llm import get_model_api_key
from app.services.llm.reasoning import guest_thinking_level
from app.services.openclaw_gateway_config import (
    ensure_gateway_token,
    forget_native_retirement,
    gateway_config_block,
    guest_engine_base_url,
    prepare_native_gateway_files,
)
from app.services.service_contracts import GatewayResourceProfile
from app.services.storage import get_storage_backend, normalize_storage_key
from app.services.storage_runtime.base import StorageLinkRefusedError, StorageReadLimitExceededError
from app.services.storage_runtime.channel_files import (
    delete_guest_file,
    guest_file_blocked,
    lstat_guest_path,
    make_way,
    open_guest_stage,
    read_guest_file,
)
from app.services.storage_runtime.guest_sqlite import open_guest_database
from app.services.storage_runtime.local_contained import contained_parent
from app.services.tavily_runtime import tavily_default_skill_folder_names

__all__ = [
    "AgentManager",
    "ContainerStatus",
    "InspectedContainerStatus",
    "agent_manager",
    "ensure_fresh_access_token",
    "guest_container_name",
    "guest_model_ref",
    "guest_provider_env_key",
    "guest_provider_id",
    "is_chatgpt_subscription",
    "is_grok_subscription",
    "looks_like_oauth_access_token",
    "looks_like_xai_console_key",
    "oauth_profile_provider",
    "openai_oauth_credential",
    "selected_logins",
    "xai_oauth_credential",
]

settings = get_settings()

XAI_OAUTH_PROFILE_ID = "xai:default"
OPENAI_OAUTH_PROFILE_ID = "openai:default"
# The provider id a subscription row signs in to, with the auth profile that carries its token. The config's auth block and
# the guest endpoints both read it, so a provider that gets a profile also keeps its default endpoint.
_OAUTH_PROFILE_IDS = {"xai": XAI_OAUTH_PROFILE_ID, "openai": OPENAI_OAUTH_PROFILE_ID}
_LEGACY_AUTH_PROFILES_PATH = "agents/main/agent/auth-profiles.json"
_LEGACY_OAUTH_PATH = "credentials/oauth.json"
_STATE_DATABASE = "state/openclaw.sqlite"
# A stopped guest's state database has no other writer, so a wait this long means something else holds it.
_AUTH_STORE_LOCK_SECONDS = 5.0
_guest_config_fingerprints: dict[str, str] = {}
# Bundled OpenClaw skills that no guest can use, so they only cost catalog characters on every turn: the dashboard is
# off (`gateway.controlUi`), and create-template needs a person in the Control UI to review its draft. 2026.11.13 and
# 2026.12.1 both ship both.
_DISABLED_BUNDLED_SKILLS = ("control-ui", "create-template")
# OpenClaw 2026.11.x rejects `gateway.resources`, and a rollback start rewrites the generated config from the state it
# restored, so the key is written only for a state that records this version or a newer one.
_RESOURCES_PROFILE_MIN_STATE_VERSION = (2026, 12, 1)


def looks_like_xai_console_key(secret: str) -> bool:
    return secret.startswith("xai-") and len(secret) > 8


def looks_like_oauth_access_token(secret: str) -> bool:
    return secret.count(".") >= 2 and len(secret) >= 80


def guest_model_ref(model: LLMModelRecord | None) -> str | None:
    """OpenClaw ``provider/model`` ref, or ``None`` when either part is missing."""
    if model is None:
        return None
    provider = guest_provider_id(getattr(model, "provider", None) or "")
    name = (getattr(model, "model", None) or "").strip()
    if not provider or not name:
        return None
    return f"{provider}/{name}"


def is_grok_subscription(model: LLMModelRecord | None) -> bool:
    return bool((getattr(model, "auth_kind", None) or "") == AUTH_KIND_GROK_SUBSCRIPTION)


def is_chatgpt_subscription(model: LLMModelRecord | None) -> bool:
    return bool((getattr(model, "auth_kind", None) or "") == AUTH_KIND_CHATGPT_SUBSCRIPTION)


def oauth_profile_provider(model: LLMModelRecord | None) -> str | None:
    """The provider id whose OAuth profile carries this subscription row's token: Grok to xai, ChatGPT to openai."""
    if is_grok_subscription(model):
        return "xai"
    if is_chatgpt_subscription(model):
        return "openai"
    return None


async def ensure_fresh_access_token(model: LLMModelRecord) -> LLMModelRecord:
    """Refresh a Grok or ChatGPT subscription token when it is about to expire."""
    if is_chatgpt_subscription(model):
        return await ensure_chatgpt_token(model)
    return await ensure_grok_token(model)


def _token_expires_ms(model: LLMModelRecord) -> int:
    expires = getattr(model, "token_expires_at", None)
    if isinstance(expires, datetime):
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return int(expires.timestamp() * 1000)
    return int((datetime.now(UTC) + timedelta(hours=1)).timestamp() * 1000)


def xai_oauth_credential(model: LLMModelRecord | None) -> JsonObject | None:
    """OpenClaw auth-profile payload for a SuperGrok / X Premium row: the access token only, ``refresh`` stays empty."""
    # A ChatGPT access token is a JWT, so it passes looks_like_oauth_access_token, but it is not an xAI token.
    if model is None or is_chatgpt_subscription(model):
        return None
    access = get_model_api_key(model).strip()
    if not access:
        return None
    if not is_grok_subscription(model) and not looks_like_oauth_access_token(access):
        return None
    return {
        "type": "oauth",
        "provider": "xai",
        "access": access,
        "refresh": "",
        "expires": _token_expires_ms(model),
        "clientId": XAI_OAUTH_CLIENT_ID,
    }


def openai_oauth_credential(model: LLMModelRecord | None) -> JsonObject | None:
    """OpenClaw auth-profile payload for a ChatGPT subscription row: the access token only, ``refresh`` stays empty."""
    if model is None or not is_chatgpt_subscription(model):
        return None
    access = get_model_api_key(model).strip()
    if not access:
        return None
    account_id = (getattr(model, "oauth_account_id", None) or "").strip() or account_id_from_jwt(access)
    payload: JsonObject = {
        "type": "oauth",
        "provider": "openai",
        "access": access,
        "refresh": "",
        "expires": _token_expires_ms(model),
        "clientId": get_settings().CHATGPT_OAUTH_CLIENT_ID,
    }
    if account_id:
        payload["accountId"] = account_id
    return payload


def selected_logins(*models: LLMModelRecord | None) -> dict[str, JsonObject]:
    """The login payload of each provider the selected subscription rows hold one for; a provider's first row wins."""
    logins: dict[str, JsonObject] = {}
    for row in models:
        provider = oauth_profile_provider(row)
        credential = xai_oauth_credential(row) or openai_oauth_credential(row)
        if provider is not None and credential is not None:
            _ = logins.setdefault(provider, credential)
    return logins


@dataclass(frozen=True, slots=True)
class _StoredLogin:
    """What a guest's state holds for one auth profile: its access token and whether it still keeps a refresh token."""

    access: str
    has_refresh: bool


def _is_stale(stored: _StoredLogin | None, credential: JsonObject) -> bool:
    """Whether the state must (re)import ``credential``: it has no such login, another access token, or a refresh token."""
    if stored is None or stored.has_refresh:
        return True
    access = json_as_str_or(credential.get("access"))
    return not hmac.compare_digest(stored.access.encode(), access.encode())


@dataclass(frozen=True, slots=True)
class _GuestModels:
    primary: LLMModelRecord | None
    fallback: LLMModelRecord | None
    catalog: tuple[LLMModelRecord, ...] = ()


def _catalog_by_id(catalog: Collection[LLMModelRecord]) -> tuple[LLMModelRecord, ...]:
    """The company catalog in id order, so the file and its fingerprint do not depend on the order it was listed in."""
    return tuple(sorted(catalog, key=lambda row: str(row.id)))


def _oauth_providers(models: Iterable[LLMModelRecord | None], stored_oauth: Collection[str]) -> frozenset[str]:
    """The provider ids the guest signs in to (a selected subscription row) or still stores an OAuth profile for."""
    signing_in = frozenset(provider for row in models if (provider := oauth_profile_provider(row)) is not None)
    return signing_in.union(stored_oauth)


def _clear_runtime(*records: AgentRecord) -> None:
    for record in records:
        record.status = AgentStatus.ERROR
        record.container_id = None
        record.container_port = None


def _preparation_failure_code(exc: Exception) -> Literal["runtime_failed", "configuration_failed"]:
    """The code of a failed creation: only a restore error a later start may clear is retried; the rest park the start."""
    from app.services.agent_materialize import WorkspaceRestoreError
    from app.services.agent_state_snapshot_restore import AgentStateRestoreError

    return (
        "runtime_failed"
        if isinstance(exc, AgentStateRestoreError | WorkspaceRestoreError | SlotsBusyError)
        else "configuration_failed"
    )


def _remove_oauth_doctor(client: DockerClient, agent_id: uuid.UUID) -> None:
    """Force-remove the agent's one-shot OAuth doctor container, whatever it is doing; none of that name may remain.

    A removal that fails refuses the start: the doctor may still be writing the state that a Gateway would open.
    """
    try:
        client.container.remove([oauth_doctor_container_name(agent_id)], force=True)
    except NoSuchContainer:
        return
    except (ClientNotFoundError, DockerException) as exc:
        logger.error("[OpenClaw] OAuth doctor of guest {} could not be removed: {}", agent_id, type(exc).__name__)
        raise GuestStartPreflightError(
            "The OAuth doctor container could not be removed", code="runtime_failed"
        ) from exc


class ContainerStatus(TypedDict):
    running: bool | None
    status: str | None


class InspectedContainerStatus(ContainerStatus, total=False):
    ports: JsonObject | None
    created: str | datetime | None


class AgentManager:
    """Manage OpenClaw Gateway Docker containers for digital employees."""

    def __init__(self):
        self.docker_client: DockerClient | None = self._connect_docker()
        if self.docker_client is None:
            logger.warning("Docker not available - agent containers will not be managed")

    @staticmethod
    def _connect_docker() -> DockerClient | None:
        try:
            return DockerClient(
                default_timeout=settings.OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS or None,
                telemetry_observer=docker_cli_telemetry.observe,
            )
        except ClientNotFoundError, DockerException:
            return None

    def reacquire_docker_client(self) -> DockerClient | None:
        """Retry Docker discovery after boot and share the result: every module reads ``docker_client``."""
        if self.docker_client is None:
            self.docker_client = self._connect_docker()
        return self.docker_client

    def _agent_dir(self, agent_id: uuid.UUID) -> Path:
        local_root = settings.STORAGE_LOCAL_ROOT or settings.AGENT_DATA_DIR
        return Path(local_root) / str(agent_id)

    def _agent_storage_prefix(self, agent_id: uuid.UUID) -> str:
        return normalize_storage_key(str(agent_id))

    def _template_dir(self) -> Path:
        return Path(settings.AGENT_TEMPLATE_DIR)

    async def _materialize_agent_dir(self, agent_id: uuid.UUID, *, restored: frozenset[str] = frozenset()) -> Path:
        """Create a local working tree from shared storage for container mounting, leaving ``restored`` paths alone."""
        from app.services.agent_materialize import materialize_agent_files

        agent_dir = self._agent_dir(agent_id)
        await GUEST_CONFIG_LANE.run(partial(agent_dir.mkdir, parents=True, exist_ok=True))
        if await materialize_agent_files(
            get_storage_backend(), self._agent_storage_prefix(agent_id), agent_dir, restored=restored
        ):
            await GUEST_CONFIG_LANE.run(partial(self._ensure_openclaw_workspace_layout, agent_dir))
        return agent_dir

    def _ensure_openclaw_workspace_layout(self, agent_dir: Path) -> None:
        """Guarantee ``workspace/`` exists and ``.openclaw/workspace`` links to it.

        Nothing else the guest put at ``.openclaw`` is touched: a link there may lead into another agent's folder.
        """
        workspace = agent_dir / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        try:
            with (
                suppress(FileExistsError),
                contained_parent(agent_dir, ".openclaw/workspace", create=True) as (directory, name),
            ):
                os.symlink(workspace, name, dir_fd=directory)
        except NotADirectoryError, StorageLinkRefusedError:
            logger.warning("[OpenClaw] guest {} has no folder at .openclaw to link its workspace in", agent_dir.name)

    async def initialize_agent_files(self, agent: AgentRecord, personality: str = "", boundaries: str = "") -> None:
        """Await resumable initialization for synchronous bootstrap callers."""
        from app.services.agent_setup_lock import drain_on_cancel, setup_workspace_lock
        from app.services.agent_workspace import render_agent_files, write_missing_agent_files

        files = await render_agent_files(agent, self._template_dir(), personality=personality, boundaries=boundaries)

        async def initialize() -> None:
            async with setup_workspace_lock(self._agent_dir(agent.id)):
                await write_missing_agent_files(agent.id, files)

        await drain_on_cancel(initialize())

    @staticmethod
    def _slot_owners(
        primary: LLMModelRecord | None, fallback: LLMModelRecord | None
    ) -> dict[str, tuple[str, LLMModelRecord]]:
        """Guest ref -> the slot and row that own it: the primary wins when both slots resolve to one ref."""
        owners: dict[str, tuple[str, LLMModelRecord]] = {}
        for slot, row in (("primary", primary), ("fallback", fallback)):
            ref = guest_model_ref(row)
            if row is not None and ref is not None:
                owners.setdefault(ref, (slot, row))
        return owners

    def _model_aliases(
        self,
        primary: LLMModelRecord | None,
        fallback: LLMModelRecord | None,
    ) -> JsonObject:
        aliases: JsonObject = {}
        for ref, (slot, _) in self._slot_owners(primary, fallback).items():
            aliases[ref] = {"alias": slot}
        return aliases

    def _thinking_levels(self, primary: LLMModelRecord | None, fallback: LLMModelRecord | None) -> dict[str, str]:
        """OpenClaw's default thinking level per guest ref, from the effort of the row that owns the ref."""
        levels: dict[str, str] = {}
        for ref, (_, row) in self._slot_owners(primary, fallback).items():
            thinking = guest_thinking_level(getattr(row, "reasoning_effort", None))
            if thinking is not None:
                levels[ref] = thinking
        return levels

    def _defaults_model_block(self, primary_ref: str, fallback: LLMModelRecord | None) -> JsonObject:
        block: JsonObject = {"primary": primary_ref}
        fallback_ref = guest_model_ref(fallback)
        if fallback_ref not in (None, "") and fallback_ref != primary_ref:
            block["fallbacks"] = [fallback_ref]
        return block

    @staticmethod
    def _effective_catalog(
        models: Iterable[LLMModelRecord | None], catalog: Collection[LLMModelRecord], stored_oauth: Collection[str]
    ) -> tuple[LLMModelRecord, ...]:
        """The catalog rows a guest config uses, in id order: API-key rows of providers the guest does not sign in to.

        A subscription row is an OAuth profile, not a key. A provider that a selected row signs in to, or whose profile the
        guest still stores, keeps its own credential, so the catalog leaves it alone. The generated file and its
        fingerprint both take their catalog from here, so they cannot disagree about which rows count.
        """
        left_alone = _oauth_providers(models, stored_oauth)
        return tuple(
            row
            for row in _catalog_by_id(catalog)
            if oauth_profile_provider(row) is None and guest_provider_id(row.provider) not in left_alone
        )

    def _provider_keys(
        self, *models: LLMModelRecord | None, catalog: Sequence[LLMModelRecord] = (), warn: bool = True
    ) -> dict[str, tuple[LLMModelRecord, str]]:
        """Guest env var name -> the row and key the guest receives under it: the first usable row per name.

        The assigned ``models`` come first and decide their names as without a catalog. A ``catalog`` row only supplies
        a name that no assigned row maps to, whatever that row's key state, and its skipped keys are not warned about on
        every config write. A name nothing supplies a key for gets the placeholder of the first keyless row whose
        provider has one (a local server OpenClaw registers only while the variable is set).
        """
        keys: dict[str, tuple[LLMModelRecord, str]] = {}
        for row in models:
            if row is None:
                continue
            provider = (getattr(row, "provider", None) or "").strip()
            if not provider:
                continue
            key_name = guest_provider_env_key(provider)
            if not key_name or key_name in keys or not getattr(row, "api_key_encrypted", None):
                continue
            if is_grok_subscription(row) or is_chatgpt_subscription(row):
                continue
            secret = get_model_api_key(row)
            if not secret:
                continue
            if guest_provider_id(provider) == "xai" and not looks_like_xai_console_key(secret):
                if warn:
                    logger.warning(
                        "[OpenClaw] skipping {} env for {}; value is not an xAI console key",
                        key_name,
                        getattr(row, "label", None) or getattr(row, "id", provider),
                    )
                continue
            keys[key_name] = (row, secret)
        for row in models:
            provider = (getattr(row, "provider", None) or "").strip()
            key_name = guest_provider_env_key(provider)
            placeholder = guest_provider_placeholder(provider)
            if row is not None and placeholder and key_name not in keys:
                keys[key_name] = (row, placeholder)
        if catalog:
            taken = {guest_provider_env_key(row.provider) for row in models if row is not None}
            free = [row for row in catalog if guest_provider_env_key(row.provider) not in taken]
            keys.update(self._provider_keys(*free, warn=False))
        return keys

    @staticmethod
    def _guest_endpoints(
        *models: LLMModelRecord | None,
        keys: Mapping[str, tuple[LLMModelRecord, str]],
        catalog: Sequence[LLMModelRecord] = (),
        stored_oauth: Collection[str] = (),
    ) -> GuestEndpoints:
        """Endpoints of the assigned ``models``, plus what the company ``catalog`` adds to them; a subscription row has no pool endpoint.

        The catalog (``_effective_catalog``) only adds providers no assigned row uses and models on an assigned
        endpoint; it never decides which provider the guest signs in to, so its rows are not ``models``.

        OpenClaw 2026.11.13 and 2026.12.1 send an OAuth token to the overridden endpoint of the provider it belongs to, so
        a provider a selected row signs in to, or whose profile the guest still stores, keeps its default endpoint.
        """
        return resolve_guest_endpoints(
            *(row for row in models if oauth_profile_provider(row) is None),
            key_rows=[row for row, _ in keys.values()],
            oauth_providers=_oauth_providers(models, stored_oauth),
            catalog=catalog,
        )

    def _atomic_write_json(self, agent_dir: Path, relative: str, data: JsonObject) -> bool:
        """Write JSON below the agent's folder. False when the file already has the same bytes.

        The guest writes in that folder too, and a link it planted there would put this agent's keys into another
        agent's files. Whatever is at the file makes way for it (`make_way`); a link at a folder above raises
        ``OSError``.
        """
        body = json.dumps(data, indent=2).encode()
        planted = make_way(agent_dir, relative)
        try:
            current = lstat_guest_path(agent_dir, relative)
        except FileNotFoundError:
            current = None
        if current is not None and current.st_size == len(body):
            with suppress(StorageReadLimitExceededError):
                if read_guest_file(agent_dir, relative, len(body)) == body:
                    return False
        with open_guest_stage(agent_dir, relative) as stage:
            if (previous := current or planted) is not None:
                os.fchown(stage.stream.fileno(), previous.st_uid, previous.st_gid)
            _ = stage.stream.write(body)
            _ = stage.publish()
        return True

    @staticmethod
    def _stored_logins(agent_dir: Path) -> dict[str, _StoredLogin]:
        """The auth profiles the guest's state stores, by profile id; empty when the store cannot be read.

        A profile that is not a JSON object is not a stored login.
        """
        try:
            with (
                open_guest_database(agent_dir, _STATE_DATABASE) as database,
                database.connect(timeout=5, tables=("config_machine_state",)) as conn,
            ):
                cursor = conn.execute(
                    "SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.store'"
                )
                row = object_call(cursor.fetchone)
            match row:
                case (str() as value,):
                    store = json_loads_value(value)
                    profiles = store.get("profiles") if is_str_dict(store) else None
                    if not is_str_dict(profiles):
                        return {}
                    return {
                        profile_id: _StoredLogin(
                            access=json_as_str_or(profile.get("access")), has_refresh=bool(profile.get("refresh"))
                        )
                        for profile_id, profile in profiles.items()
                        if is_str_dict(profile)
                    }
                case _:
                    return {}
        except OSError, sqlite3.Error, ValueError, RecursionError:
            return {}

    @staticmethod
    def _stored_oauth_profile_ids(agent_dir: Path) -> set[str]:
        return set(AgentManager._stored_logins(agent_dir))

    def _stored_oauth_providers(self, agent_id: uuid.UUID) -> frozenset[str]:
        """The providers whose OAuth profile the guest's state stores, whether or not a row selects it now."""
        stored = self._stored_oauth_profile_ids(self._agent_dir(agent_id))
        return frozenset(provider for provider, profile_id in _OAUTH_PROFILE_IDS.items() if profile_id in stored)

    def _sync_guest_oauth(self, agent_dir: Path, pending: Collection[str], *models: LLMModelRecord | None) -> None:
        """Write the retired hand-off files for the ``pending`` providers: access tokens only, whatever the guest stores."""
        profiles: JsonObject = {}
        legacy: JsonObject = {}
        for provider, credential in selected_logins(*models).items():
            if provider in pending:
                profiles[_OAUTH_PROFILE_IDS[provider]] = credential
                legacy[provider] = {key: value for key, value in credential.items() if key not in ("type", "provider")}
        if not profiles:
            return
        store: JsonObject = {"version": 1, "profiles": profiles}
        wrote_legacy = self._atomic_write_json(agent_dir, _LEGACY_OAUTH_PATH, legacy)
        wrote_store = self._atomic_write_json(agent_dir, _LEGACY_AUTH_PROFILES_PATH, store)
        if wrote_legacy or wrote_store:
            logger.info("[OpenClaw] wrote OAuth profiles for guest {}", agent_dir.name)

    def _pending_oauth_providers(
        self, agent_id: uuid.UUID, primary: LLMModelRecord | None, fallback: LLMModelRecord | None
    ) -> frozenset[str]:
        """The providers a selected subscription row has a login for that the guest's state must (re)import.

        The state is stale for a provider when it stores no login, another access token than the row's, or a refresh
        token: guests hold access tokens only, and the engine alone renews them.
        """
        stored = self._stored_logins(self._agent_dir(agent_id))
        return frozenset(
            provider
            for provider, credential in selected_logins(primary, fallback).items()
            if _is_stale(stored.get(_OAUTH_PROFILE_IDS[provider]), credential)
        )

    def oauth_import_needed(
        self, agent_id: uuid.UUID, primary: LLMModelRecord | None, fallback: LLMModelRecord | None
    ) -> bool:
        """Whether the guest's state needs a doctor import: a selected login it lacks or holds stale, or hand-off files left behind.

        Reads files and the state database only: no token refresh, no Docker. It belongs on ``GUEST_CONFIG_LANE``.
        """
        return bool(self._pending_oauth_providers(agent_id, primary, fallback)) or self._handoff_files_exist(
            self._agent_dir(agent_id)
        )

    def _resources_profile(self, agent_id: uuid.UUID) -> GatewayResourceProfile | None:
        """The configured gateway resource profile when the agent's state records OpenClaw 2026.12.1 or newer."""
        profile = settings.OPENCLAW_GUEST_RESOURCE_PROFILE
        if profile is None:
            return None
        # openclaw_update_floor imports this module through its snapshot imports, so it loads at call time.
        from app.services.openclaw_update_floor import state_version

        written_by = state_version(self._agent_dir(agent_id))
        return profile if written_by is not None and written_by >= _RESOURCES_PROFILE_MIN_STATE_VERSION else None

    @staticmethod
    def _model_fingerprint(row: LLMModelRecord | None, thinking: str | None = None) -> str:
        ref = guest_model_ref(row) or ""
        expires = getattr(row, "token_expires_at", None) if row is not None else None
        kind = getattr(row, "auth_kind", "") if row is not None else ""
        secret = f"{getattr(row, 'api_key_encrypted', '') or ''}|{getattr(row, 'refresh_token_encrypted', '') or ''}"
        digest = hashlib.sha256(secret.encode()).hexdigest()[:16] if secret.strip("|") else ""
        return f"{ref}:{kind}:{expires}:{digest}:{thinking}"

    def _guest_config_fingerprint(
        self,
        *,
        primary: LLMModelRecord | None,
        fallback: LLMModelRecord | None,
        catalog: Sequence[LLMModelRecord] = (),
        resources_profile: GatewayResourceProfile | None = None,
        stored_oauth: frozenset[str] = frozenset(),
    ) -> str:
        catalog = self._effective_catalog((primary, fallback), catalog, stored_oauth)
        parts: list[str] = ["native-gateway-rpc-v4"]
        levels = self._thinking_levels(primary, fallback)
        parts.extend(
            self._model_fingerprint(row, levels.get(guest_model_ref(row) or "")) for row in (primary, fallback)
        )
        parts.extend(self._model_fingerprint(row) for row in catalog)
        keys = self._provider_keys(primary, fallback, catalog=catalog, warn=False)
        endpoints = self._guest_endpoints(
            primary, fallback, keys=keys, catalog=catalog, stored_oauth=stored_oauth
        ).endpoints
        parts.append(hashlib.sha256(repr(endpoints).encode()).hexdigest()[:16] if endpoints else "")
        parts.extend(
            str(value)
            for value in (
                settings.OPENCLAW_THINKING_DEFAULT,
                settings.OPENCLAW_ANTHROPIC_CACHE_RETENTION,
                settings.OPENCLAW_BOOTSTRAP_MAX_CHARS,
                settings.OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS,
                resources_profile,
            )
        )
        return "|".join(parts)

    def write_guest_config(
        self,
        agent: AgentRecord,
        *,
        primary: LLMModelRecord | None,
        fallback: LLMModelRecord | None = None,
        selected: LLMModelRecord | None = None,
        catalog: Sequence[LLMModelRecord] = (),
    ) -> Path | None:
        """Rewrite the bind-mounted ``openclaw.json`` for a running (or staged) guest.

        The model sections depend only on the assigned slots. The company ``catalog``
        (``enterprise_llm.company_provider_catalog``, read by the async caller) only adds keys and provider entries that
        no assigned row has. ``selected`` is the model the caller's turn will run; it is only reported, because the
        turn's model travels in the Gateway RPC ``provider``/``model`` parameters.

        This never writes the retired OAuth hand-off files: OpenClaw 2026.12.3 refuses the whole auth store when they
        appear beside a running Gateway. A subscription login reaches the guest through ``import_guest_oauth``, while it
        starts.
        """
        agent_dir = self._agent_dir(agent.id)
        if not agent_dir.exists():
            logger.info("[OpenClaw] skip guest config write; dir missing for {}", agent.id)
            return None
        fingerprint = self._guest_config_fingerprint(
            primary=primary,
            fallback=fallback,
            catalog=catalog,
            resources_profile=self._resources_profile(agent.id),
            stored_oauth=self._stored_oauth_providers(agent.id),
        )
        path = agent_dir / "openclaw.json"
        with GUEST_CONFIG_SCOPES.hold(agent.id):
            kept = _guest_config_fingerprints.get(str(agent.id)) == fingerprint
            if kept and has_guest_config(path):
                logger.info(
                    "[OpenClaw] keeping existing guest config for {}; turn model {} travels in the RPC",
                    agent.id,
                    guest_model_ref(selected),
                )
                return path
            config = self._generate_openclaw_config(agent, primary, fallback=fallback, catalog=catalog)
            # A write that fails part-way can leave a new file behind. Never let the previous fingerprint hide it.
            _ = _guest_config_fingerprints.pop(str(agent.id), None)
            wrote = self._atomic_write_json(agent_dir, path.name, preserve_guest_resources(path, config))
            _guest_config_fingerprints[str(agent.id)] = fingerprint
            if not wrote:
                logger.info("[OpenClaw] skip guest config write; file already current for {}", agent.id)
            return path

    async def write_guest_config_async(
        self,
        agent: AgentRecord,
        *,
        primary: LLMModelRecord | None,
        fallback: LLMModelRecord | None = None,
        selected: LLMModelRecord | None = None,
    ) -> Path | None:
        """`write_guest_config` on the guest-config lane: its file writes, OAuth read and rehearsal leave the loop.

        The company catalog is read here, fresh, because the lane threads have no database access. So are the MCP
        servers, which are only written again when the guest had put a link or a folder in the config's place.
        """
        from app.services.agent_mcp_sync import sync_mcp_config
        from app.services.enterprise_llm import company_provider_catalog

        catalog = await company_provider_catalog(agent.tenant_id)

        def write() -> tuple[bool, Path | None]:
            blocked = guest_file_blocked(self._agent_dir(agent.id), "openclaw.json")
            return blocked, self.write_guest_config(
                agent, primary=primary, fallback=fallback, selected=selected, catalog=catalog
            )

        blocked, path = await GUEST_CONFIG_LANE.run(write)
        if blocked and path is not None:
            _ = await sync_mcp_config(agent.id, path)
        return path

    def _generate_openclaw_config(
        self,
        agent: AgentRecord,
        model: LLMModelRecord | None,
        *,
        fallback: LLMModelRecord | None = None,
        catalog: Sequence[LLMModelRecord] = (),
        gateway_token: str | None = None,
    ) -> JsonObject:
        """Generate openclaw.json config for the agent container.

        The default model is the primary slot; assigned models appear in the model aliases and the explicit override
        policy. ``catalog`` (the company's API-key rows) only adds: keys and provider entries of providers no assigned row
        uses, and the models of rows on an assigned entry's endpoint. What an assigned row gets is what it gets without
        a catalog, and a provider the guest signs in to or stores a profile for is left out. A switch between providers
        the catalog holds then changes none of ``env`` and ``models``; a non-empty catalog also fixes the order of those
        sections, which would otherwise follow the slots.

        An assigned row's reasoning effort, API-key or subscription alike, becomes OpenClaw's default thinking level for
        its model (``params.thinking`` on the alias entry; ``none`` is ``off``, an unset effort writes nothing), so an
        effort edit reaches every guest through the company push. When both slots resolve to one ref the primary row
        owns the alias label and the level.
        """
        chosen_ref = guest_model_ref(model) or guest_model_ref(fallback) or "openai/gpt-6.2-sol"
        defaults: JsonObject = {
            "workspace": "${OPENCLAW_STATE_DIR}/workspace",
            "model": self._defaults_model_block(chosen_ref, fallback),
        }
        aliases = self._model_aliases(model, fallback)
        defaults["modelPolicy"] = {"allow": list(aliases) or [chosen_ref]}
        # A guest with the default 2 GiB limit idles at 0.9 to 1.3 GiB and every running child is an in-process model
        # stream. The defaults allow nesting to depth 5, 5 children per session, 8 running and no run timeout. Depth 1
        # means a child cannot spawn, two children keep a session's fan-out small, and 900 s matches the longest run
        # budget the engine sets itself (HEARTBEAT_RUN_BUDGET_SECONDS; a chat turn gets 840 s). Swarm collectors
        # (`sessions_spawn` with `collect`) stay outside the child caps.
        defaults["subagents"] = {
            "maxSpawnDepth": 1,
            "maxChildrenPerAgent": 2,
            "maxConcurrent": 2,
            "runTimeoutSeconds": 900,
        }
        # Since 2026.12.18 OpenClaw sends a turn the provider refused for safety to the fallback model, with recent
        # history, and the session stays there. A member cannot undo that, so the refusal is the answer.
        defaults["embeddedAgent"] = {"cyberFailover": {"mode": "off"}}
        if settings.OPENCLAW_ANTHROPIC_CACHE_RETENTION is not None:
            for ref, entry in aliases.items():
                if ref.startswith(("anthropic/", "anthropic-vertex/")) and isinstance(entry, dict):
                    entry["params"] = {"cacheRetention": settings.OPENCLAW_ANTHROPIC_CACHE_RETENTION}
        for ref, thinking in self._thinking_levels(model, fallback).items():
            entry = aliases.get(ref)
            if isinstance(entry, dict):
                entry["params"] = {**json_object_from(entry.get("params")), "thinking": thinking}
        if settings.OPENCLAW_THINKING_DEFAULT is not None:
            defaults["thinkingDefault"] = settings.OPENCLAW_THINKING_DEFAULT
        if settings.OPENCLAW_BOOTSTRAP_MAX_CHARS is not None:
            defaults["bootstrapMaxChars"] = settings.OPENCLAW_BOOTSTRAP_MAX_CHARS
        if settings.OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS is not None:
            defaults["bootstrapTotalMaxChars"] = settings.OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS
        if aliases:
            defaults["models"] = aliases
        # The guest image selects and enables the Knowledge memory plugin, so the engine leaves `memory` and the rest of
        # `plugins` alone. It pins one entry: Skill Workshop learns skills from conversation iterations and a learned
        # skill belongs to the agent, so on a shared agent a skill learned from one user's private conversation would be
        # visible to every user. OpenClaw ignores the entry unless the config carries the `skillWorkshopPlugin`
        # migration marker, so the two keys go together.
        config: JsonObject = {
            "agents": {"defaults": defaults},
            "plugins": {"entries": {"skill-workshop": {"config": {"autonomous": {"mode": "off"}}}}},
            "meta": {"migrations": {"skillWorkshopPlugin": True}},
        }
        if gateway_token is None:
            agent_dir = self._agent_dir(agent.id)
            gateway_token = ensure_gateway_token(agent_dir) if agent_dir.exists() else secrets.token_urlsafe(24)
        config.update(gateway_config_block(gateway_token, self._resources_profile(agent.id)))

        stored_oauth = self._stored_oauth_providers(agent.id)
        catalog = self._effective_catalog((model, fallback), catalog, stored_oauth)
        keys = self._provider_keys(model, fallback, catalog=catalog)
        env: JsonObject = {name: secret for name, (_, secret) in keys.items()}
        if catalog:
            env = dict(sorted(env.items()))
        env["MARACLAW_API_BASE"] = guest_engine_base_url()
        config["env"] = {"vars": env}
        endpoints = self._guest_endpoints(model, fallback, keys=keys, catalog=catalog, stored_oauth=stored_oauth)
        for provider_id in endpoints.conflicts:
            logger.warning(
                "[OpenClaw] pool rows for {} disagree on the endpoint; the key-supplying row's endpoint is used",
                provider_id,
            )
        for provider_id in endpoints.withheld:
            logger.warning(
                "[OpenClaw] an OAuth profile signs in to {}; the guest keeps its default endpoint, not the pool row's",
                provider_id,
            )
        providers = endpoints.providers(env, canonical=bool(catalog))
        if providers:
            config["models"] = {"providers": providers}
        auth_profiles: JsonObject = {}
        auth_order: JsonObject = {}
        signing_in = {oauth_profile_provider(row) for row in (model, fallback)}
        for provider, profile_id in _OAUTH_PROFILE_IDS.items():
            if provider in signing_in:
                auth_profiles[profile_id] = {"provider": provider, "mode": "oauth"}
                auth_order[provider] = [profile_id]
        if auth_profiles:
            config["auth"] = {"profiles": auth_profiles, "order": auth_order}

        tavily_skill_env: JsonObject = {**tavily_proxy_environment(agent.id, settings)}
        skill_entries: JsonObject = {
            folder_name: {
                "enabled": settings.TAVILY_PROXY_ENABLED,
                "env": tavily_skill_env,
            }
            for folder_name in tavily_default_skill_folder_names()
        }
        for skill in _DISABLED_BUNDLED_SKILLS:
            skill_entries[skill] = {"enabled": False}
        # With the 68 skills a guest lists, full descriptions need 21,000 to 22,500 characters of the skills prompt
        # budget. The default 18,000 cuts every description to about 100 characters and each skill added cuts them
        # further. 32,000 leaves about 30% of the budget spare over the full list.
        config["skills"] = {
            "load": {"extraDirs": ["/home/node/.openclaw/skills"]},
            "entries": skill_entries,
            "limits": {"maxSkillsPromptChars": 32000},
        }
        # OpenClaw enables native web_search and web_fetch unless they are explicitly denied. Agents reach the web
        # through the Tavily skills, which call the engine's Tavily proxy, and hand deep_research the pages as documents.
        # skill_workshop is denied for the reason given with the plugin pin above: autonomous mode `off` still leaves its
        # in-turn tool callable, and the skill it writes is loaded by every user of the agent.
        # automations is the guest's cron tool (2026.11.13 and 2026.12.1 both name it so): a job an agent creates
        # keeps firing on its own schedule and its result never reaches engine delivery. This does not stop `exec`
        # from running the openclaw CLI, and it leaves automations created earlier running.
        # sessions_create is denied because a model read the user text `/new` as a request and opened a session nobody
        # sees; the engine creates sessions with the sessions.create RPC, which the deny does not touch.
        # skill_library is denied beside skill_workshop: OpenClaw 2026.12.6 split that tool in two, and its startup
        # migration adds skill_library to tools.deny once, when it finds skill_workshop denied. The guest config writer
        # drops the guest's tools block on every rewrite and the gateway never adds the entry again, so without it here
        # the model can still call skill_library (2026.12.5 offers the tool as well).
        # intent is denied because its reminders cross users: OpenClaw 2026.12.21 loads memory-core beside Knowledge, and
        # that plugin adds the tool. A reminder is kept per agent and sender, and OpenClaw sees every platform user as the
        # same sender, so one saved in a user's goal turn is put into the next goal turn of another user that names its
        # trigger. In all other turns the tool refuses to save.
        config["tools"] = {
            "deny": [
                "web_search",
                "web_fetch",
                "skill_workshop",
                "automations",
                "sessions_create",
                "skill_library",
                "intent",
            ],
            "web": {
                "search": {
                    "enabled": False,
                },
                "fetch": {
                    "enabled": False,
                },
            },
            # Agents shared across users keep one private conversation per user: session tools see only their own.
            "sessions": {"visibility": "self"},
            # These exclusions apply only to runs using Tool Search instead of Code Mode. With Knowledge deferred, agents
            # wrote "remember this" requests to MEMORY.md, which Knowledge never reads, so these five stay visible. The
            # image's memory rules name knowledge_correct for changed facts; Code Mode lists it without help.
            # deep_research stays visible too, so the model sees its full nested schema and can call it directly instead
            # of building `request` inside dispatch_action's open `args`. In a live run all six dispatch_action calls
            # put `budget` inside `sources`, three of them after tool_describe returned the full schema; those three
            # were `args` strings missing the brace closing `sources`.
            "toolSearch": {
                "exclude": [
                    {"source": "openclaw", "name": name}
                    for name in (
                        "knowledge_remember",
                        "knowledge_grep",
                        "knowledge_lookup",
                        "knowledge_record",
                        "knowledge_correct",
                        "deep_research",
                    )
                ]
            },
            # Use QuickJS for shared agents. Code Mode exposes permitted tools as JavaScript calls inside `exec`.
            "codeMode": {"enabled": True, "executor": "quickjs"},
        }

        return config

    async def _prepare_tavily_proxy_token(self, agent_id: uuid.UUID) -> None:
        if settings.TAVILY_PROXY_ENABLED:
            from app.services.agent_start_store import committed_start_connection
            from app.services.tavily.tokens import make_proxy_token

            async with committed_start_connection():
                await make_proxy_token(agent_id)

    async def start_container(
        self, agent: AgentRecord, *, image: str | None = None, rehydrate: bool = True
    ) -> str | None:
        from app.services.guest_start import start_guest

        if image is not None or not rehydrate:
            return await self.replace_container(agent, image=image, rehydrate=rehydrate)
        return await start_guest(self, agent)

    async def _load_guest_models(self, agent: AgentRecord) -> tuple[AgentRecord, GuestLimits, _GuestModels]:
        """The agent on its company's slots, its guest limits and the models a guest start reads.

        The assigned rows are the company's own with a fresh subscription token; the company catalog comes with them.
        """

        def _uuid_or_none(value: object) -> uuid.UUID | None:
            return value if isinstance(value, uuid.UUID) else None

        from app.services.enterprise_llm import (
            company_provider_catalog,
            ensure_agent_company_models,
            owned_model_or_none,
        )

        agent = await ensure_agent_company_models(agent)
        limits = await resolve_guest_limits(agent)
        fallback_id = _uuid_or_none(getattr(agent, "fallback_model_id", None))
        model_ids = [mid for mid in (agent.primary_model_id, fallback_id) if mid]
        loaded = {row.id: row for row in await llm_model_dao.get_many(model_ids)} if model_ids else {}
        tenant_id = getattr(agent, "tenant_id", None)
        primary = owned_model_or_none(loaded.get(agent.primary_model_id) if agent.primary_model_id else None, tenant_id)
        fallback = owned_model_or_none(loaded.get(fallback_id) if fallback_id else None, tenant_id)
        if primary is not None:
            primary = await ensure_fresh_access_token(primary)
        if fallback is not None:
            fallback = await ensure_fresh_access_token(fallback)

        return agent, limits, _GuestModels(primary, fallback, await company_provider_catalog(tenant_id))

    async def replace_container(
        self,
        agent: AgentRecord,
        *,
        image: str | None = None,
        rehydrate: bool = True,
        reconcile_mcp: bool = False,
        create_only: bool = False,
        operation_id: uuid.UUID | None = None,
    ) -> str | None:
        """Start an OpenClaw Gateway Docker container for the agent.

        ``image`` overrides the agent's pinned image, which overrides the configured one.
        ``rehydrate=False`` reuses the on-disk state as-is (no storage materialization or
        gogcli restore); the OpenClaw upgrade executor needs that to keep its snapshot exact. It is refused while an
        unfinished skill replacement left the guest's own files half changed.
        An environment-only restart reconciles saved MCP config even without rehydration.
        A subscription login the state holds stale is replaced by the doctor (see ``_replace_stale_logins``); a doctor
        that fails while the guest had a login for every provider it should replace leaves it the login it had and the
        start goes on, but a login the state lacked still fails the start. When the login cannot even be handed over,
        because the guest left a link in its way, the start goes on with what the state holds.
        Returns container_id or None if Docker not available. The new guest is only ``creating``: its caller
        publishes ``running`` once the current boot's bootstrap event and readiness are proven.
        """
        if agent.setup_pending:
            raise ValueError("Agent setup is incomplete")
        if not self.docker_client:
            logger.info("Docker not available, skipping container start")
            agent.status = AgentStatus.IDLE
            agent.last_active_at = datetime.now(UTC)
            return None

        await self._prepare_tavily_proxy_token(agent.id)
        original = agent
        try:
            agent, limits, models = await self._load_guest_models(agent)
            await GUEST_CONFIG_LANE.run(partial(self._rehearse_guest_state, agent, models))
            client = self.docker_client
            guest_image = image or getattr(agent, "openclaw_image_id", None) or settings.MARACLAW_OPENCLAW_IMAGE
            ports = guest_port_candidates(getattr(original, "container_port", None))
        except (OSError, ValueError, HTTPError, HTTPException) as exc:
            raise GuestStartPreflightError(
                "Guest start preparation failed", code=_preparation_failure_code(exc)
            ) from exc

        # A stopped start does not begin a pull, which is not preemptible once it runs.
        await assert_start_active(operation_id)
        await ensure_guest_image(client, guest_image)
        async with guest_admission(
            client,
            agent,
            self._agent_dir(agent.id).parent,
            memory_limit=limits.memory_bytes,
            operation_id=operation_id,
        ):
            try:
                guests = await run_docker(owned_guest_containers, client, agent, abandon_on_cancel=True)
            except (ClientNotFoundError, DockerException) as exc:
                raise GuestStartPreflightError("Guest ownership inspection failed") from exc
            if create_only and guests:
                raise GuestStartPreflightError("Guest appeared during creation preparation")

            try:
                for guest in guests:
                    await run_docker(partial(client.container.stop, guest.id, time=GUEST_STOP_TIMEOUT_SECONDS))
                    try:
                        await put_back_with_container(
                            client, guest.id, self._agent_dir(agent.id), fate=ContainerFate.REMOVED
                        )
                    except OSError as exc:
                        _clear_runtime(original, agent)
                        raise GuestStartPreflightError(
                            "Guest folders could not be put back", code="runtime_failed"
                        ) from exc
                    _ = await run_docker(type(client.container).remove, client.container, [guest.id])
                guest_resolutions.drop(agent.id)
                agent.container_id = None
                try:
                    agent_dir, container_envs, gogcli_volumes = await self._apply_guest_state(
                        agent,
                        models,
                        container_env=[entry for guest in guests if guest.config for entry in guest.config.env or []],
                        rehydrate=rehydrate,
                        reconcile_mcp=reconcile_mcp,
                        client=client,
                        guest_image=guest_image,
                    )
                    guest_state_volume = (str(agent_dir), GUEST_STATE_PATH, "rw")
                    # A stop seen before Docker creates a container creates nothing.
                    await assert_start_active(operation_id)
                    if self._handoff_files_exist(agent_dir):
                        # Read before the import: afterwards the store holds every current login.
                        pending = await GUEST_CONFIG_LANE.run(
                            partial(self._pending_oauth_providers, agent.id, models.primary, models.fallback)
                        )
                        if pending:
                            _ = await self._replace_stale_logins(
                                client,
                                agent,
                                models,
                                pending,
                                guest_image=guest_image,
                                agent_dir=agent_dir,
                                container_envs=container_envs,
                                limits=limits,
                                operation_id=operation_id,
                            )
                        # Files a doctor leaves, or that wait with no login to import, must not meet the Gateway.
                        await GUEST_CONFIG_LANE.run(partial(self._remove_oauth_handoff, agent_dir))
                        await assert_start_active(operation_id)
                except (OSError, ValueError, HTTPError, HTTPException) as exc:
                    if not guests:
                        raise GuestStartPreflightError(
                            "Guest start preparation failed", code=_preparation_failure_code(exc)
                        ) from exc
                    _clear_runtime(original, agent)
                    raise GuestStartPreflightError(
                        "Guest state could not be applied after the previous guest stopped", code="runtime_failed"
                    ) from exc
                except BaseException:
                    if guests:
                        _clear_runtime(original, agent)
                    raise

                def run_container(container_port: int) -> Container:
                    return client.run(
                        guest_image,
                        ["openclaw", "gateway"],
                        detach=True,
                        pull="never",
                        name=guest_container_name(agent.id),
                        networks=[settings.DOCKER_NETWORK],
                        publish=[(f"127.0.0.1:{container_port}", settings.OPENCLAW_GATEWAY_PORT)],
                        volumes=[guest_state_volume, *gogcli_volumes],
                        envs=container_envs,
                        restart="unless-stopped",
                        stop_timeout=GUEST_STOP_TIMEOUT_SECONDS,
                        memory=limits.memory_bytes,
                        memory_swap=limits.memory_bytes,
                        cpus=limits.cpus,
                        pids_limit=limits.pids_limit,
                        **limits.cpu_shares_option(),
                        **guest_log_options(client),
                        labels={
                            "maraclaw.agent_id": str(agent.id),
                            "maraclaw.agent_name": agent.name,
                            **({"maraclaw.start_operation": str(operation_id)} if operation_id else {}),
                        },
                    )

                for container_port in ports:
                    try:
                        container = await run_docker(run_container, container_port)
                    except DockerException as exc:
                        _ = await run_docker(partial(stop_guest_containers, client, agent, remove=True))
                        if is_port_bind_conflict(exc) and container_port != ports[-1]:
                            continue
                        raise
                    guest_resolutions.drop(agent.id)
                    now = datetime.now(UTC)
                    for target in (original, agent):
                        target.container_id = container.id
                        target.container_port = container_port
                        target.status = AgentStatus.CREATING
                        target.last_active_at = now
                    logger.info("Started guest {} for agent {} on port {}", container.id[:12], agent.id, container_port)
                    return container.id
            except (ClientNotFoundError, DockerException, GuestOwnershipError) as exc:
                logger.error("Guest start failed for agent {}: {}", agent.id, type(exc).__name__)
                _clear_runtime(original, agent)
                return None
        return None

    @staticmethod
    def _migrate_guest_oauth(
        client: DockerClient,
        agent_id: uuid.UUID,
        guest_image: str,
        state_volume: tuple[str, str, str],
        container_envs: dict[str, str],
        limits: GuestLimits,
    ) -> None:
        """Run the one-shot ``openclaw doctor --fix`` that imports the hand-off files into a stopped guest's state.

        The doctor has a fixed name and a label key of its own, because a CLI that ends early (a timeout, a lost
        daemon connection, a kill) only stops the local ``docker run`` and leaves the container working on the state.
        Any container of that name is force-removed before the run and after any failed run; a removal that fails
        raises ``GuestStartPreflightError`` instead of returning, so no Gateway starts beside a doctor that may still
        be running.
        """
        _remove_oauth_doctor(client, agent_id)
        try:
            _ = client.run(
                guest_image,
                ["openclaw", "doctor", "--fix", "--non-interactive"],
                pull="never",
                remove=True,
                name=oauth_doctor_container_name(agent_id),
                labels={OAUTH_DOCTOR_LABEL: str(agent_id)},
                volumes=[state_volume],
                envs=container_envs,
                memory=limits.memory_bytes,
                memory_swap=limits.memory_bytes,
                cpus=limits.cpus,
                pids_limit=limits.pids_limit,
            )
        except Exception as exc:
            # The exit code only: the command and the captured output can hold the tokens.
            exit_code = exc.return_code if isinstance(exc, DockerException) else None
            logger.error(
                "[OpenClaw] OAuth migration via doctor failed for guest {}: {} exit_code={}",
                agent_id,
                type(exc).__name__,
                exit_code,
            )
            # Whatever ended the CLI says nothing about the container: it may still be working on the state.
            _remove_oauth_doctor(client, agent_id)
            raise
        logger.info("[OpenClaw] Migrated OAuth profiles via doctor for guest {}", agent_id)

    async def import_guest_oauth(
        self, client: DockerClient, agent: AgentRecord, guest_image: str, *, operation_id: uuid.UUID | None
    ) -> bool:
        """Import the shared subscription logins into a stopped guest's state with the doctor.

        The doctor needs the state database to itself, so only a guest whose Gateway is stopped can import, and the
        retired hand-off files exist only from here until the doctor returns. It runs only for a selected subscription
        login the state lacks or holds stale (see ``_replace_stale_logins``): hand-off files left behind without one
        are stale, so they are deleted and no doctor runs. A failed doctor, or a login still stale afterwards, is
        logged and answers False: the guest still starts with the login it had, so its API-key models keep working (or
        without it when putting it back failed too, which is logged). A doctor that cannot be proven gone raises
        ``GuestStartPreflightError`` instead, and a stopped start raises ``GuestStartStoppedError``; neither resumes the
        guest. A cancelled import puts the removed login back first and deletes the files before it propagates.
        """
        agent_dir = self._agent_dir(agent.id)
        try:
            agent, limits, models = await self._load_guest_models(agent)
            container_envs, pending = await GUEST_CONFIG_LANE.run(
                partial(self._stage_oauth_import, agent, models, agent_dir)
            )
            if not pending:
                return True
            # A stop seen before Docker creates a container creates nothing.
            await assert_start_active(operation_id)
            return await self._replace_stale_logins(
                client,
                agent,
                models,
                pending,
                guest_image=guest_image,
                agent_dir=agent_dir,
                container_envs=container_envs,
                limits=limits,
                operation_id=operation_id,
            )
        except (ClientNotFoundError, DockerException, OSError, ValueError, HTTPError, HTTPException) as exc:
            logger.error("[OpenClaw] guest {} starts without its subscription login: {}", agent.id, type(exc).__name__)
            return False
        finally:
            # Shielded like the restore: a cancelled start still deletes the files when it has to wait for a lane slot.
            with CancelScope(shield=True):
                await GUEST_CONFIG_LANE.run(partial(self._remove_oauth_handoff, agent_dir))

    def _stage_oauth_import(
        self, agent: AgentRecord, models: _GuestModels, agent_dir: Path
    ) -> tuple[dict[str, str], frozenset[str]]:
        """Write the hand-off files for the logins the state lacks or holds stale.

        Answers the doctor's environment and those logins; there is nothing to import when none is stale.
        """
        container_envs, _ = guest_environment(agent, agent_dir, settings)
        container_envs[GATEWAY_AUTH_ENV] = ensure_gateway_token(agent_dir)
        pending = self._pending_oauth_providers(agent.id, models.primary, models.fallback)
        self._sync_guest_oauth(agent_dir, pending, models.primary, models.fallback)
        return container_envs, pending

    async def _replace_stale_logins(
        self,
        client: DockerClient,
        agent: AgentRecord,
        models: _GuestModels,
        pending: Collection[str],
        *,
        guest_image: str,
        agent_dir: Path,
        container_envs: dict[str, str],
        limits: GuestLimits,
        operation_id: uuid.UUID | None,
    ) -> bool:
        """Replace the stored logins of the ``pending`` providers with the staged hand-off, and answer whether they were.

        The doctor never replaces a stored profile, so the stale ones are removed from the state's auth profile store
        first, and only those. The import is verified by content: every pending provider must hold the staged access
        token and no refresh token. A failure of the doctor or of the check puts the removed profiles back (never over
        one the doctor imported), so the guest keeps its previous login; so does a cancellation, which then propagates.
        A store that cannot be edited (or parsed) fails the import before the doctor runs, with the store untouched. A
        Docker failure of the doctor answers False when the guest had a stored login for every pending provider and
        those logins are back (it keeps the ones it had) and raises otherwise, after the restore: an absent login, or a
        restore that failed too, which leaves the guest without the login it had. A doctor that cannot be proven gone,
        a stopped start and a cancellation always raise.
        """
        profile_ids = [_OAUTH_PROFILE_IDS[provider] for provider in pending]
        # The thread fills it as it removes, so a caller cancelled while the thread runs still knows what to put back.
        removed: dict[str, object] = {}
        try:
            try:
                _ = await GUEST_CONFIG_LANE.run(partial(self._remove_stored_logins, agent_dir, profile_ids, removed))
            except (OSError, ValueError, RecursionError, sqlite3.Error) as exc:
                logger.error(
                    "[OpenClaw] guest {} keeps its stored subscription login: {}", agent.id, type(exc).__name__
                )
                return False
            await run_docker(
                self._migrate_guest_oauth,
                client,
                agent.id,
                guest_image,
                (str(agent_dir), GUEST_STATE_PATH, "rw"),
                container_envs,
                limits,
            )
            # A stop seen while the doctor ran must not resume the guest.
            await assert_start_active(operation_id)
            replaced = not await GUEST_CONFIG_LANE.run(
                partial(self._pending_oauth_providers, agent.id, models.primary, models.fallback)
            )
        except DockerException as exc:
            restored = await self._restore_logins(agent, agent_dir, removed)
            if not restored or set(removed) != set(profile_ids):
                raise
            logger.error("[OpenClaw] guest {} keeps its previous subscription login: {}", agent.id, type(exc).__name__)
            return False
        except BaseException:
            _ = await self._restore_logins(agent, agent_dir, removed)
            raise
        if not replaced:
            logger.error("[OpenClaw] guest {} still holds a stale subscription login after the doctor ran", agent.id)
            _ = await self._restore_logins(agent, agent_dir, removed)
        return replaced

    async def _restore_logins(self, agent: AgentRecord, agent_dir: Path, removed: Mapping[str, object]) -> bool:
        """Put the removed profiles back and answer whether they are back (nothing removed counts as back).

        Shielded, because a cancelled start restores while its cancellation lands.
        """
        if not removed:
            return True
        with CancelScope(shield=True):
            try:
                await GUEST_CONFIG_LANE.run(partial(self._restore_stored_logins, agent_dir, removed))
            except (OSError, ValueError, RecursionError, sqlite3.Error) as exc:
                logger.error(
                    "[OpenClaw] guest {} did not get its previous subscription login back: {}",
                    agent.id,
                    type(exc).__name__,
                )
                return False
        return True

    @staticmethod
    def _edit_stored_profiles(agent_dir: Path, edit: Callable[[dict[str, object]], bool]) -> None:
        """Rewrite a stopped guest's stored auth profiles in one write transaction of its state database.

        A symlinked database or sidecar raises ``OSError`` (`open_guest_database`). ``edit`` changes the profiles in
        place and answers whether it did; only then is the row written back, with a new ``updated_at_ms``. A store that
        is not a JSON object with a ``profiles`` object is left untouched and raises ``ValueError`` (``RecursionError``
        for one nested too deeply to parse). No database, no auth store table in it, or no store row, leaves nothing to
        edit.
        """
        with (
            suppress(FileNotFoundError),
            open_guest_database(agent_dir, _STATE_DATABASE) as database,
            database.connect(writable=True, timeout=_AUTH_STORE_LOCK_SECONDS, tables=("config_machine_state",)) as conn,
        ):
            _ = conn.execute("BEGIN IMMEDIATE")
            with conn:
                has_table = object_call(
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'config_machine_state'"
                    ).fetchone
                )
                if has_table is None:
                    return
                cursor = conn.execute(
                    "SELECT value_json FROM config_machine_state WHERE state_key = 'authProfiles.store'"
                )
                row = object_call(cursor.fetchone)
                match row:
                    case None:
                        return
                    case (str() as value,):
                        store = json_loads_value(value)
                    case _:
                        raise ValueError("The guest's auth profile store is not text")
                profiles = store.get("profiles") if is_str_dict(store) else None
                if not is_str_dict(store) or not is_str_dict(profiles):
                    raise ValueError("The guest's auth profile store has no profiles object")
                if edit(profiles):
                    _ = conn.execute(
                        "UPDATE config_machine_state SET value_json = ?, updated_at_ms = ? "
                        "WHERE state_key = 'authProfiles.store'",
                        (json.dumps(store), int(datetime.now(UTC).timestamp() * 1000)),
                    )

    @staticmethod
    def _remove_stored_logins(
        agent_dir: Path, profile_ids: Collection[str], removed: dict[str, object] | None = None
    ) -> dict[str, object]:
        """Remove the stored auth profiles among ``profile_ids``, and answer the ones removed.

        ``removed`` is the dict they are put into as they are taken out, for a caller that may be cancelled while this
        runs on a thread and still has to know what to put back.
        """
        removed = {} if removed is None else removed

        def remove(profiles: dict[str, object]) -> bool:
            for profile_id in profile_ids:
                if profile_id in profiles:
                    removed[profile_id] = profiles.pop(profile_id)
            return bool(removed)

        AgentManager._edit_stored_profiles(agent_dir, remove)
        return removed

    @staticmethod
    def _restore_stored_logins(agent_dir: Path, removed: Mapping[str, object]) -> None:
        """Put back the removed profiles whose id the store lacks; a profile the doctor imported stays."""

        def restore(profiles: dict[str, object]) -> bool:
            absent = {profile_id: profile for profile_id, profile in removed.items() if profile_id not in profiles}
            profiles.update(absent)
            return bool(absent)

        AgentManager._edit_stored_profiles(agent_dir, restore)

    @staticmethod
    def _handoff_files_exist(agent_dir: Path) -> bool:
        for path in (_LEGACY_AUTH_PROFILES_PATH, _LEGACY_OAUTH_PATH):
            with suppress(OSError):  # nothing there, or only behind a link the guest planted
                _ = lstat_guest_path(agent_dir, path)
                return True
        return False

    @staticmethod
    def _remove_oauth_handoff(agent_dir: Path) -> None:
        """Delete the retired hand-off files: the doctor archives them when it imports, so any left are stale.

        Each on its own: a link the guest planted on the way to one must not leave the other beside the Gateway.
        """
        for path in (_LEGACY_AUTH_PROFILES_PATH, _LEGACY_OAUTH_PATH):
            try:
                with suppress(FileNotFoundError):
                    delete_guest_file(agent_dir, path)
            except OSError as exc:
                logger.warning(
                    "[OpenClaw] could not remove the OAuth hand-off file {} of guest {}: {}",
                    path,
                    agent_dir.name,
                    type(exc).__name__,
                )

    def _rehearse_guest_state(self, agent: AgentRecord, models: _GuestModels) -> None:
        """Run the failure-prone state steps in a scratch tree so preparation errors never reach the live one."""
        live_config = None
        with suppress(StorageReadLimitExceededError):  # the start begins a new one in place of it
            live_config = stored_guest_config(self._agent_dir(agent.id) / "openclaw.json")
        with tempfile.TemporaryDirectory(prefix="maraclaw-guest-stage-") as scratch:
            stage = Path(scratch)
            if live_config is not None:
                _ = (stage / "openclaw.json").write_bytes(live_config)
                set_unreadable_config_aside(stage / "openclaw.json")
            config = self._generate_openclaw_config(
                agent,
                models.primary,
                fallback=models.fallback,
                catalog=models.catalog,
                gateway_token=ensure_gateway_token(stage),
            )
            self._atomic_write_json(stage, "openclaw.json", preserve_guest_resources(stage / "openclaw.json", config))
            _ = prepare_native_gateway_files(stage)

    async def _apply_guest_state(
        self,
        agent: AgentRecord,
        models: _GuestModels,
        *,
        rehydrate: bool,
        client: DockerClient,
        guest_image: str,
        container_env: Collection[str] = (),
        reconcile_mcp: bool = False,
    ) -> tuple[Path, dict[str, str], list[tuple[str, str, str]]]:
        """Write the guest's mounted state; every old owned writer must already be stopped.

        What the old guest left in the way of a folder or a secret of the engine is put right first
        (`put_back_guest_folders`, `restore_gateway_secrets`, which reads the old container's ``container_env``).

        Rehydrating restores the agent's state snapshot first when the host has no OpenClaw state, with
        ``guest_image``, the image the guest will run. A start that keeps the state as it is writes none of it from
        storage, so it only refuses, before anything is written, while an unfinished skill replacement left the guest's
        own files half changed; it settles nothing.
        """
        await GUEST_CONFIG_LANE.run(partial(put_back_guest_folders, self._agent_dir(agent.id)))
        if rehydrate:
            from app.services.agent_materialize import pull_durable_state
            from app.services.agent_state_snapshot_restore import restore_agent_state

            restored = await restore_agent_state(client, agent, self._agent_dir(agent.id), guest_image)
            await pull_durable_state(agent.id, self._agent_dir(agent.id))
            agent_dir = await self._materialize_agent_dir(agent.id, restored=restored)
            if settings.GOGCLI_ENABLED and agent.gogcli_enabled:
                _ = await restore_gogcli_state(agent.id, agent_dir)
        else:
            from app.services.agent_materialize import refuse_half_replaced_skills

            agent_dir = self._agent_dir(agent.id)
            await GUEST_CONFIG_LANE.run(partial(refuse_half_replaced_skills, agent_dir))
        from app.services.openclaw_keys import restore_gateway_secrets

        await restore_gateway_secrets(agent, agent_dir, container_env)
        # Each blocking step is its own lane call: none holds a thread or the agent scope across the database await.
        replaced = await GUEST_CONFIG_LANE.run(partial(self._install_guest_config, agent, models, agent_dir))
        if rehydrate or reconcile_mcp or replaced:
            from app.services.agent_mcp_sync import sync_mcp_config

            _ = await sync_mcp_config(agent.id, agent_dir / "openclaw.json")
        return await GUEST_CONFIG_LANE.run(partial(self._prepare_guest_state, agent, models, agent_dir))

    def _install_guest_config(self, agent: AgentRecord, models: _GuestModels, agent_dir: Path) -> bool:
        """Write the config of a guest about to start. True when it had none the engine could read, so the new one lacks
        the MCP servers."""
        path = agent_dir / "openclaw.json"
        with GUEST_CONFIG_SCOPES.hold(agent.id):
            config = self._generate_openclaw_config(
                agent, models.primary, fallback=models.fallback, catalog=models.catalog
            )
            agent_dir.mkdir(parents=True, exist_ok=True)
            _ = _guest_config_fingerprints.pop(str(agent.id), None)
            set_unreadable_config_aside(path)
            is_new = not has_guest_config(path)
            self._atomic_write_json(agent_dir, path.name, preserve_guest_resources(path, config))
            return is_new

    def _prepare_guest_state(
        self, agent: AgentRecord, models: _GuestModels, agent_dir: Path
    ) -> tuple[Path, dict[str, str], list[tuple[str, str, str]]]:
        with GUEST_CONFIG_SCOPES.hold(agent.id):
            pending = self._pending_oauth_providers(agent.id, models.primary, models.fallback)
            try:
                self._sync_guest_oauth(agent_dir, pending, models.primary, models.fallback)
            except OSError as exc:
                # The previous guest is gone by now, and only a running guest can remove a link it planted in the way.
                logger.error(
                    "[OpenClaw] guest {} starts without its subscription login: {}", agent.id, type(exc).__name__
                )
                self._remove_oauth_handoff(agent_dir)
            _guest_config_fingerprints[str(agent.id)] = self._guest_config_fingerprint(
                primary=models.primary,
                fallback=models.fallback,
                catalog=models.catalog,
                resources_profile=self._resources_profile(agent.id),
                stored_oauth=self._stored_oauth_providers(agent.id),
            )
        self._ensure_openclaw_workspace_layout(agent_dir)
        gateway_token = ensure_gateway_token(agent_dir)
        forget_native_retirement(agent_dir)
        prepare_native_gateway_files(agent_dir)
        container_envs, gogcli_volumes = guest_environment(agent, agent_dir, settings)
        container_envs[GATEWAY_AUTH_ENV] = gateway_token
        return agent_dir, container_envs, gogcli_volumes

    def _replace_existing_guest_container(self, agent: AgentRecord) -> None:
        """Stop and remove only label-proven guests before applying a new entrypoint."""
        if not self.docker_client:
            return
        _ = stop_guest_containers(self.docker_client, agent, remove=True)
        agent.container_id = None

    async def stop_container(self, agent: AgentRecord) -> bool:
        """Stop the agent's Docker container."""
        if not self.docker_client:
            agent.status = AgentStatus.STOPPED
            return True

        try:
            found = await run_docker(stop_guest_containers, self.docker_client, agent)
            if not found:
                agent.container_id = None
            agent.status = AgentStatus.STOPPED
            logger.info("Stopped guest for agent {}", agent.id)
            return True
        except NoSuchContainer:
            agent.status = AgentStatus.STOPPED
            agent.container_id = None
            return True
        except GuestOwnershipError as exc:
            logger.warning("Guest stop ownership refused for agent {}: {}", agent.id, exc)
            return False
        except DockerBusyError:
            raise
        except Exception as exc:
            logger.error("Failed to stop guest for agent {}: {}", agent.id, type(exc).__name__)
            return False

    async def remove_container(self, agent: AgentRecord) -> bool:
        """Stop and remove the agent's Docker container."""
        if not self.docker_client:
            return True

        try:
            found = await run_docker(partial(stop_guest_containers, self.docker_client, agent, remove=True))
            agent.container_id = None
            if found:
                agent.container_port = None
            logger.info(f"Removed container for agent {agent.name}")
            return True
        except NoSuchContainer:
            agent.container_id = None
            return True
        except GuestOwnershipError as exc:
            logger.warning("Guest removal ownership refused for agent {}: {}", agent.id, exc)
            return False
        except (ClientNotFoundError, DockerException) as e:
            logger.error(f"Failed to remove container: {e}")
            return False

    def get_container_status(self, agent: AgentRecord) -> ContainerStatus | InspectedContainerStatus:
        """Get real-time container status."""
        if not self.docker_client or agent.container_id in (None, ""):
            return {"running": False, "status": agent.status}

        try:
            container = self.docker_client.container.inspect(agent.container_id)
            state = getattr(container, "state", None)
            network = getattr(container, "network_settings", None)
            ports = getattr(network, "ports", None)
            created = getattr(container, "created", None)
            created_value: str | datetime | None = created if isinstance(created, (str, datetime)) else None
            status: InspectedContainerStatus = {
                "running": bool(getattr(state, "running", False)),
                "status": str(getattr(state, "status", None) or agent.status),
                "ports": json_object_from(ports) if is_str_dict(ports) else None,
                "created": created_value,
            }
            return status
        except NoSuchContainer:
            return {"running": False, "status": "not_found"}
        except ClientNotFoundError, DockerException:
            return {"running": False, "status": "error"}


agent_manager = AgentManager()
