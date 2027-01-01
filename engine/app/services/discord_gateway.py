"""Discord Gateway (WebSocket) Manager.

Maintains long-lived Gateway connections for agents configured with
connection_mode='gateway'.  When a user @mentions the bot or sends it a
DM, the message is forwarded to the agent's LLM pipeline - exactly like
the Feishu WebSocket manager.

Requires:  pip install discord.py>=2.3.0
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from types import ModuleType
from typing import Protocol, TypeIs
from weakref import WeakValueDictionary

import httpx

from app.core.domain.channels import ChannelType
from app.core.logging import logger
from app.core.security import header_safe_key
from app.records.channel_config import ChannelConfigRecord
from app.runtime.callbacks import CallbackAdmission, CallbackRefusedError
from app.runtime.tasks import cancel_tasks
from app.services.channels.stream_reconcile import StreamReconciler
from app.services.channels.stream_source import (
    StreamSource,
    acquire_stream_source,
    authorize_stream_source,
    connection_credentials,
)
from app.services.storage_runtime.quota_errors import StorageQuotaError


class _DiscordAuthorLike(Protocol):
    id: int
    name: str

    @property
    def display_name(self) -> str: ...


class _DiscordUserLike(_DiscordAuthorLike, Protocol):
    discriminator: str


class _DiscordChannelLike(Protocol):
    id: int

    def typing(self) -> AbstractAsyncContextManager[object]: ...


class _DiscordMessageLike(Protocol):
    id: int
    author: _DiscordAuthorLike
    guild: object | None
    mentions: Sequence[object]
    content: str
    channel: _DiscordChannelLike

    def reply(self, content: str, *, mention_author: bool) -> Awaitable[object]: ...


class _DiscordClientLike(Protocol):
    user: _DiscordUserLike | None

    def event(self, callback: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]: ...

    def start(self, token: str, *, reconnect: bool) -> Awaitable[None]: ...

    def is_closed(self) -> bool: ...

    def close(self) -> Awaitable[None]: ...


class _DiscordIntentsLike(Protocol):
    message_content: bool


def _is_discord_client(value: object) -> TypeIs[_DiscordClientLike]:
    return all(hasattr(value, name) for name in ("event", "start", "is_closed", "close"))


def _is_discord_intents(value: object) -> TypeIs[_DiscordIntentsLike]:
    return hasattr(value, "message_content")


def _is_attachment_sequence(value: object) -> TypeIs[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


def _mod_attr(value: object, name: str) -> object:
    return list[object]((getattr(value, name, None),))[0]


_discord_mod: ModuleType | None
try:
    import discord as _discord_mod
except ImportError:
    _discord_mod = None

_HAS_DISCORD = _discord_mod is not None

if not _HAS_DISCORD:
    logger.warning(
        "[Discord GW] discord.py package not installed. "
        "Discord Gateway features will be disabled. "
        "Install with: pip install discord.py"
    )

DISCORD_MSG_LIMIT = 2000  # Discord message character limit


def _get_discord_module() -> ModuleType | None:
    return _discord_mod


class DiscordGatewayManager:
    """Manages Discord Gateway bot clients for all agents."""

    def __init__(self):
        self._clients: dict[uuid.UUID, _DiscordClientLike] = {}
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._callbacks: dict[uuid.UUID, CallbackAdmission] = {}
        self._sources: dict[uuid.UUID, StreamSource] = {}
        self._lifecycle_locks: WeakValueDictionary[uuid.UUID, asyncio.Lock] = WeakValueDictionary()
        self._reconciler: StreamReconciler = StreamReconciler(ChannelType.DISCORD, "[Discord GW]")
        self._closing: bool = False

    def open(self) -> None:
        """Admit client starts again; the connector runtime opens every manager when it starts."""
        self._closing = False

    def close(self) -> None:
        """Refuse client starts from now on; draining closes before any cleanup awaits."""
        self._closing = True

    async def start_client(self, agent_id: uuid.UUID, bot_token: str) -> None:
        """Start a Discord Gateway client for the given agent."""
        if not _HAS_DISCORD or _discord_mod is None:
            logger.warning("[Discord GW] discord.py not installed, cannot start client")
            return
        if not bot_token:
            logger.warning(f"[Discord GW] Missing bot_token for {agent_id}, skipping")
            return

        logger.info(f"[Discord GW] Starting Gateway client for agent {agent_id}")
        async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
            await self._start_client(agent_id, bot_token)

    async def _start_client(self, agent_id: uuid.UUID, bot_token: str) -> None:
        await self._stop_client(agent_id)
        if (sdk := _get_discord_module()) is None:
            logger.warning("[Discord GW] discord.py not installed, cannot start client")
            return
        source = await acquire_stream_source(agent_id, ChannelType.DISCORD, (bot_token,))
        if self._closing:
            logger.info(f"[Discord GW] Manager is closing; not starting a client for agent {agent_id}")
            return
        intents_cls = _mod_attr(sdk, "Intents")
        default_intents = _mod_attr(intents_cls, "default")
        if not callable(default_intents):
            logger.warning("[Discord GW] discord.py Intents.default is unavailable")
            return
        intents = default_intents()
        if _is_discord_intents(intents):
            intents.message_content = True

        client_cls = _mod_attr(sdk, "Client")
        if not callable(client_cls):
            logger.warning("[Discord GW] discord.py Client is unavailable")
            return
        client_obj = client_cls(intents=intents)
        if not _is_discord_client(client_obj):
            logger.warning("[Discord GW] discord.py Client is missing required methods")
            return
        client = client_obj
        self._clients[agent_id] = client
        callbacks = self._callbacks[agent_id] = CallbackAdmission()

        @client.event
        @callbacks.wrap
        async def on_ready():
            user = client.user
            if user is None:
                return
            logger.info(
                f"[Discord GW] Bot connected for agent {agent_id}: {user.name}#{user.discriminator} ({user.id})"
            )

        @client.event
        @callbacks.wrap
        async def on_message(message: _DiscordMessageLike):
            # Ignore own messages
            if message.author == client.user:
                return

            # Respond to DMs or @mentions
            is_dm = message.guild is None
            is_mention = client.user in message.mentions if message.mentions else False

            if not is_dm and not is_mention:
                return

            # Strip the @mention from the message text
            user_text = message.content
            if is_mention and client.user:
                user_text = user_text.replace(f"<@{client.user.id}>", "").strip()
                user_text = user_text.replace(f"<@!{client.user.id}>", "").strip()

            if not user_text and not getattr(message, "attachments", ()):
                return

            try:
                await callbacks.run(process_message, message, user_text)
            except CallbackRefusedError as error:
                logger.warning("[Discord GW] Message refused for {}: {}", agent_id, error)
                reason = str(error)

                async def report() -> None:
                    await authorize_stream_source(source)
                    await message.reply(reason, mention_author=False)

                await callbacks.report_refusal(report)

        async def process_message(message: _DiscordMessageLike, user_text: str) -> None:
            logger.info(f"[Discord GW] Message for agent {agent_id}: {len(user_text)} characters")

            # Show typing indicator while processing
            await authorize_stream_source(source)
            async with message.channel.typing():
                reply = await self._handle_message(agent_id, message, user_text, source=source)

            # Send reply, chunked if needed
            if reply not in (None, ""):
                chunks = [reply[i : i + DISCORD_MSG_LIMIT] for i in range(0, len(reply), DISCORD_MSG_LIMIT)]
                for chunk in chunks:
                    await authorize_stream_source(source)
                    _ = await message.reply(chunk, mention_author=False)

        # Run the bot in a background task
        async def _run_bot():
            try:
                # discord.py supports proxy via the `proxy` kwarg on Client.start
                await client.start(header_safe_key(bot_token), reconnect=True)
            except asyncio.CancelledError:
                logger.info(f"[Discord GW] Bot task cancelled for agent {agent_id}")
            except Exception as exc:
                login_failure = _mod_attr(sdk, "LoginFailure")
                if isinstance(login_failure, type) and isinstance(exc, login_failure):
                    logger.error(f"[Discord GW] Invalid bot token for agent {agent_id}")
                else:
                    logger.exception(f"[Discord GW] Bot error for agent {agent_id}: {exc}")
            finally:
                await callbacks.stop()
                if not client.is_closed():
                    await client.close()
                if self._clients.get(agent_id) is client:
                    _ = self._clients.pop(agent_id, None)
                if self._callbacks.get(agent_id) is callbacks:
                    _ = self._callbacks.pop(agent_id, None)

        task = asyncio.create_task(_run_bot(), name=f"discord-gw-{str(agent_id)[:8]}")
        self._tasks[agent_id] = task
        self._sources[agent_id] = source
        logger.info(f"[Discord GW] Gateway task scheduled for agent {agent_id}")

    async def _handle_message(
        self,
        agent_id: uuid.UUID,
        message: _DiscordMessageLike,
        user_text: str,
        *,
        source: StreamSource | None = None,
    ) -> str | None:
        """Process an incoming Discord message through the agent LLM."""
        try:
            from app.services.channels.discord_media import DiscordAttachment, accept_discord_media
            from app.services.channels.submissions import ChannelEvent, accept_channel_event

            sender_id = str(message.author.id)
            channel_id = str(message.channel.id)
            conv_id = f"discord_dm_{sender_id}" if message.guild is None else f"discord_{channel_id}_{sender_id}"

            if source is None:
                raise RuntimeError("Discord connection source is required")
            raw_attachments = _mod_attr(message, "attachments")
            items = list[object](raw_attachments) if _is_attachment_sequence(raw_attachments) else []
            attachments = tuple(DiscordAttachment.model_validate(item) for item in items)
            event = ChannelEvent(
                config_id=source.config_id,
                agent_id=agent_id,
                provider="discord",
                event_key=f"{channel_id}:{message.id}",
                sender_id=sender_id,
                conversation_id=conv_id,
                text=user_text,
                media_ids=tuple(str(item.id) for item in attachments),
                is_group=message.guild is not None,
                group_session_owner="sender",
                stream_source=source,
            )
            if attachments:
                await accept_discord_media(event, attachments)
            else:
                await accept_channel_event(event)
            return None

        except StorageQuotaError:
            raise
        except httpx.HTTPError as error:
            logger.warning(
                "[Discord GW] Attachment request failed agent={} error_type={}", agent_id, type(error).__name__
            )
            return "Discord attachment download failed. Please attach the file again."
        except Exception as e:
            logger.exception(f"[Discord GW] Error handling message for {agent_id}: {e}")
            return f"An error occurred while processing your message: {str(e)[:100]}"

    async def stop_client(self, agent_id: uuid.UUID) -> None:
        """Stop a running Discord Gateway client."""
        async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
            await self._stop_client(agent_id)

    async def _stop_client(self, agent_id: uuid.UUID) -> None:
        _ = self._sources.pop(agent_id, None)
        if callbacks := self._callbacks.pop(agent_id, None):
            await callbacks.stop()
        task = self._tasks.pop(agent_id, None)
        if task:
            await cancel_tasks((task,))
        if agent_id in self._clients:
            client = self._clients.pop(agent_id)
            try:
                if not client.is_closed():
                    await client.close()
            except Exception as e:
                logger.error(f"[Discord GW] Error closing client for {agent_id}: {e}")

    async def stop_all(self) -> None:
        self.close()
        for callbacks in self._callbacks.values():
            callbacks.close()
        results = await asyncio.gather(
            *(self.stop_client(agent_id) for agent_id in set(self._tasks) | set(self._clients) | set(self._callbacks)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.warning("[Discord GW] Client cleanup failed: {}", result)

    def live_source(self, agent_id: uuid.UUID) -> StreamSource | None:
        task = self._tasks.get(agent_id)
        return None if task is None or task.done() else self._sources.get(agent_id)

    def tracked_agents(self) -> set[uuid.UUID]:
        return set(self._tasks) | set(self._clients) | set(self._callbacks)

    async def ensure_source(self, config: ChannelConfigRecord, source: StreamSource) -> None:
        (bot_token,) = connection_credentials(config)
        async with self._lifecycle_locks.setdefault(config.agent_id, asyncio.Lock()):
            if self.live_source(config.agent_id) != source:
                await self._start_client(config.agent_id, bot_token)

    async def reconcile_clients(self) -> None:
        """One connector pass; a row switched from gateway to webhook mode loses its gateway client here."""
        if not _HAS_DISCORD:
            logger.debug("[Discord GW] discord.py not installed, nothing to reconcile")
            return
        _ = await self._reconciler.reconcile(self)

    def status(self) -> dict[str, bool]:
        """Return status of all active Gateway tasks."""
        return {str(aid): not self._tasks[aid].done() for aid in self._tasks}


discord_gateway_manager = DiscordGatewayManager()
""" is the module-level singleton, imported by main.py and discord_bot.py."""
