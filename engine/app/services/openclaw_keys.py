"""Mint, persist and restore OpenClaw gateway API keys (oc-…)."""

from __future__ import annotations

import hashlib
import secrets
from functools import partial
from typing import TYPE_CHECKING

from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.db.session import optional_connection_ctx
from app.services.agent_manager import agent_manager
from app.services.guest_config_lane import GUEST_CONFIG_LANE
from app.services.guest_environment import (
    GATEWAY_AUTH_ENV,
    GATEWAY_KEY_ENV,
    GATEWAY_KEY_FILENAME,
    environment_values,
)
from app.services.openclaw_gateway_config import GATEWAY_AUTH_FILENAME, read_gateway_secret, write_gateway_secret
from app.services.openclaw_hot_cache import drop_cached_agent

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from app.records.agent import AgentRecord


def mint_openclaw_gateway_key() -> tuple[str, str]:
    """Return ``(raw_key, sha256_hex)``. Store only the hash in the database."""
    raw_key = f"oc-{secrets.token_urlsafe(32)}"
    return raw_key, _digest(raw_key)


def _digest(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def write_gateway_api_key(agent: AgentRecord, raw_key: str) -> None:
    """Write the one-time key into the bind-mounted agent dir for the guest."""
    agent_dir = agent_manager._agent_dir(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    write_gateway_secret(agent_dir, GATEWAY_KEY_FILENAME, raw_key.strip())


def _take_back_secrets(agent_dir: Path, key_hash: str | None, container_env: Iterable[str]) -> bool:
    """Put back what the guest lost of its Gateway token and key. False when the key ``key_hash`` is of is nowhere."""
    kept = environment_values(container_env)
    token = kept.get(GATEWAY_AUTH_ENV, "")
    if token and not read_gateway_secret(agent_dir, GATEWAY_AUTH_FILENAME):
        write_gateway_secret(agent_dir, GATEWAY_AUTH_FILENAME, token)
    if key_hash is None or _digest(read_gateway_secret(agent_dir, GATEWAY_KEY_FILENAME)) == key_hash:
        return True
    key = kept.get(GATEWAY_KEY_ENV, "")
    if _digest(key) != key_hash:
        return False
    write_gateway_secret(agent_dir, GATEWAY_KEY_FILENAME, key)
    return True


async def restore_gateway_secrets(agent: AgentRecord, agent_dir: Path, container_env: Iterable[str]) -> None:
    """Give a guest that is about to start back the token and the key it lost from its own folder.

    They are in the environment of its stopped container, ``container_env``. The database holds only the key's hash,
    so a key that is not there either is replaced by a new one, as if a manager had regenerated it. An agent without a
    hash has no key: a company transfer took it away.
    """
    if await GUEST_CONFIG_LANE.run(partial(_take_back_secrets, agent_dir, agent.api_key_hash, container_env)):
        return
    logger.warning("[OpenClaw] the gateway key of guest {} is lost; it gets a new one", agent.id)
    raw_key, key_hash = mint_openclaw_gateway_key()
    async with optional_connection_ctx():
        _ = await agent_dao.update(db_obj=agent, obj_in={"api_key_hash": key_hash})
        await GUEST_CONFIG_LANE.run(partial(write_gateway_secret, agent_dir, GATEWAY_KEY_FILENAME, raw_key))
    agent.api_key_hash = key_hash
    drop_cached_agent(agent.id)
