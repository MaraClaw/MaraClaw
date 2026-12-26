"""Mint and persist OpenClaw gateway API keys (oc-…)."""

from __future__ import annotations

import hashlib
import secrets

from app.records.agent import AgentRecord
from app.services.agent_manager import agent_manager
from app.services.guest_environment import GATEWAY_KEY_FILENAME
from app.services.openclaw_gateway_config import write_gateway_secret


def mint_openclaw_gateway_key() -> tuple[str, str]:
    """Return ``(raw_key, sha256_hex)``. Store only the hash in the database."""
    raw_key = f"oc-{secrets.token_urlsafe(32)}"
    return raw_key, hashlib.sha256(raw_key.encode()).hexdigest()


def write_gateway_api_key(agent: AgentRecord, raw_key: str) -> None:
    """Write the one-time key into the bind-mounted agent dir for the guest."""
    agent_dir = agent_manager._agent_dir(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    write_gateway_secret(agent_dir, GATEWAY_KEY_FILENAME, raw_key.strip())
