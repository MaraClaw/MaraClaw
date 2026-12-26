"""Mint and persist OpenClaw gateway API keys (oc-…)."""

from __future__ import annotations

import hashlib
import os
import secrets

from app.records.agent import AgentRecord
from app.services.agent_manager import agent_manager
from app.services.storage_runtime.channel_files import drop_guest_link

GATEWAY_KEY_FILENAME = ".maraclaw-gateway-key"


def mint_openclaw_gateway_key() -> tuple[str, str]:
    """Return ``(raw_key, sha256_hex)``. Store only the hash in the database."""
    raw_key = f"oc-{secrets.token_urlsafe(32)}"
    return raw_key, hashlib.sha256(raw_key.encode()).hexdigest()


def write_gateway_api_key(agent: AgentRecord, raw_key: str) -> None:
    """Write the one-time key into the bind-mounted agent dir for the guest.

    A link the guest planted there is replaced by the file: followed, it would give the key to another agent.
    """
    agent_dir = agent_manager._agent_dir(agent.id)
    agent_dir.mkdir(parents=True, exist_ok=True)
    _ = drop_guest_link(agent_dir, GATEWAY_KEY_FILENAME)
    fd = os.open(agent_dir / GATEWAY_KEY_FILENAME, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        _ = stream.write(raw_key.strip())
