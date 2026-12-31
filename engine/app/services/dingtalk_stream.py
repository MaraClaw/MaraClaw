"""DingTalk Stream Connection Manager.

Manages WebSocket-based Stream connections for DingTalk bots, similar to feishu_ws.py.
Uses the dingtalk-stream SDK to receive bot messages via persistent connections.
"""

import asyncio
import json
import threading
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from random import random as system_random
from time import monotonic
from typing import Final, cast, override
from weakref import WeakValueDictionary

import httpx

from app.core.domain.channels import ChannelType
from app.core.json_types import json_as_str, json_loads_value, json_object_from, json_object_from_response
from app.core.logging import logger
from app.records.channel_config import ChannelConfigRecord
from app.runtime.callbacks import CallbackAdmission, CallbackRefusedError
from app.runtime.tasks import ReconnectBackoff
from app.services.channel_user_service import ChannelUserResolutionError
from app.services.channels.dingtalk_intake import admit_dingtalk_media
from app.services.channels.dingtalk_message import conversation_ref, event_key, media_event, parse_dingtalk_message
from app.services.channels.dingtalk_stream_transport import DingTalkTransport
from app.services.channels.stream_reconcile import StreamReconciler
from app.services.channels.stream_source import StreamSource, acquire_stream_source, connection_credentials
from app.services.channels.submissions import ChannelEvent
from app.services.dingtalk_token import dingtalk_token_manager
from app.services.im_sdk_types import dingtalk_chatbot_message, is_object_dict

DINGTALK_RECONNECT_BASE_SECONDS: Final = 2.0
DINGTALK_RECONNECT_CAP_SECONDS: Final = 60.0
DINGTALK_HEALTHY_RUN_SECONDS: Final = 60.0
_random_source: Callable[[], float] = system_random
_clock: Callable[[], float] = monotonic
# The answer to DingTalk when an acceptance fails. The failure itself stays out of it: it can carry identifiers.
_ACCEPTANCE_FAILED: Final = "DingTalk acceptance failed"


# ─── DingTalk Media Upload & Send ───────────────────────


async def _upload_dingtalk_media(
    app_key: str,
    app_secret: str,
    file_path: str,
    media_type: str = "file",
) -> str | None:
    """Upload a media file to DingTalk and return the mediaId.

    Args:
        app_key: DingTalk app key (robotCode).
        app_secret: DingTalk app secret.
        file_path: Local file path to upload.
        media_type: One of 'image', 'voice', 'video', 'file'.

    Returns:
        mediaId string on success, None on failure.
    """
    access_token = await dingtalk_token_manager.get_token(app_key, app_secret)
    if access_token in (None, ""):
        return None

    file_p = Path(file_path)
    if not await asyncio.to_thread(file_p.exists):
        logger.error(f"[DingTalk] Upload failed: file not found (AppKey: {app_key[:8]}...)")
        return None

    try:
        file_bytes = await asyncio.to_thread(file_p.read_bytes)
        async with httpx.AsyncClient(timeout=60) as client:
            # Use the legacy oapi endpoint which is more reliable and widely supported.
            upload_url = f"https://oapi.dingtalk.com/media/upload?access_token={access_token}&type={media_type}"
            resp = await client.post(
                upload_url,
                files={"media": (file_p.name, file_bytes)},
            )
            data = json_object_from_response(resp)
            # Legacy API returns media_id (snake_case), new API returns mediaId
            media_id = json_as_str(data.get("media_id")) or json_as_str(data.get("mediaId"))
            if media_id not in (None, "") and data.get("errcode", 0) == 0:
                logger.info(
                    f"[DingTalk] Uploaded {media_type} -> mediaId={media_id[:20]}... (AppKey: {app_key[:8]}...)"
                )
                return media_id
            logger.error(
                f"[DingTalk] Upload failed: HTTP {resp.status_code} errcode={data.get('errcode')} "
                f"(AppKey: {app_key[:8]}...)"
            )
            return None
    except Exception as e:
        logger.error(f"[DingTalk] Upload error: {type(e).__name__} (AppKey: {app_key[:8]}...)")
        return None


async def _send_dingtalk_media_message(
    app_key: str,
    app_secret: str,
    target_id: str,
    media_id: str,
    media_type: str,
    conversation_type: str,
    filename: str | None = None,
) -> bool:
    """Send a media message via DingTalk proactive message API.

    Args:
        app_key: DingTalk app key (robotCode).
        app_secret: DingTalk app secret.
        target_id: For P2P: sender_staff_id; For group: openConversationId.
        media_id: The mediaId from upload.
        media_type: One of 'image', 'voice', 'video', 'file'.
        conversation_type: '1' for P2P, '2' for group.
        filename: Original filename (used for file/video types).

    Returns:
        True on success, False on failure.
    """
    access_token = await dingtalk_token_manager.get_token(app_key, app_secret)
    if access_token in (None, ""):
        return False

    headers = {"x-acs-dingtalk-access-token": access_token}

    # Build msgKey and msgParam based on media_type
    if media_type == "image":
        msg_key = "sampleImageMsg"
        msg_param = json.dumps({"photoURL": media_id})
    elif media_type == "voice":
        msg_key = "sampleAudio"
        msg_param = json.dumps({"mediaId": media_id, "duration": "3000"})
    elif media_type == "video":
        safe_name = filename or "video.mp4"
        ext = Path(safe_name).suffix.lstrip(".") or "mp4"
        msg_key = "sampleFile"
        msg_param = json.dumps(
            {
                "mediaId": media_id,
                "fileName": safe_name,
                "fileType": ext,
            }
        )
    else:
        # file
        safe_name = filename or "file"
        ext = Path(safe_name).suffix.lstrip(".") or "bin"
        msg_key = "sampleFile"
        msg_param = json.dumps(
            {
                "mediaId": media_id,
                "fileName": safe_name,
                "fileType": ext,
            }
        )

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            if conversation_type == "2":
                # Group chat
                resp = await client.post(
                    "https://api.dingtalk.com/v1.0/robot/groupMessages/send",
                    headers=headers,
                    json={
                        "robotCode": app_key,
                        "openConversationId": target_id,
                        "msgKey": msg_key,
                        "msgParam": msg_param,
                    },
                )
            else:
                # P2P chat
                resp = await client.post(
                    "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
                    headers=headers,
                    json={
                        "robotCode": app_key,
                        "userIds": [target_id],
                        "msgKey": msg_key,
                        "msgParam": msg_param,
                    },
                )

            data = json_object_from_response(resp)
            if resp.status_code >= 400 or ((errcode := data.get("errcode")) is not None and errcode):
                logger.error(
                    f"[DingTalk] Send media failed: HTTP {resp.status_code} code={data.get('code') or data.get('errcode')} "
                    f"(AppKey: {app_key[:8]}...)"
                )
                return False

            logger.info(
                f"[DingTalk] Sent {media_type} message (conv_type={conversation_type}, AppKey: {app_key[:8]}...)"
            )
            return True
    except Exception as e:
        logger.error(f"[DingTalk] Send media error: {type(e).__name__} (AppKey: {app_key[:8]}...)")
        return False


# ─── Stream Manager ─────────────────────────────────────


class DingTalkStreamManager:
    """Manages DingTalk Stream clients for all agents."""

    def __init__(self):
        self._threads: dict[uuid.UUID, threading.Thread] = {}
        self._stop_events: dict[uuid.UUID, threading.Event] = {}
        self._transports: dict[uuid.UUID, DingTalkTransport] = {}
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._children: CallbackAdmission = CallbackAdmission()
        self._callbacks: dict[uuid.UUID, CallbackAdmission] = {}
        self._lifecycle_locks: WeakValueDictionary[uuid.UUID, asyncio.Lock] = WeakValueDictionary()
        self._sources: dict[uuid.UUID, StreamSource] = {}
        self._reconciler: StreamReconciler = StreamReconciler(ChannelType.DINGTALK, "[DingTalk Stream]")
        self._closing: bool = False

    def open(self) -> None:
        """Admit client starts and callbacks again; the connector runtime opens every manager when it starts."""
        self._closing = False

    def close(self) -> None:
        """Refuse client starts and callbacks from now on; draining closes before any cleanup awaits."""
        self._closing = True

    async def _dispatch(
        self,
        loop: asyncio.AbstractEventLoop | None,
        start: Callable[[], Awaitable[object]],
        owner: CallbackAdmission | None = None,
    ) -> None:
        if self._closing or loop is None or loop.is_closed() or not loop.is_running():
            raise RuntimeError("DingTalk acceptance loop unavailable")
        callbacks = owner if owner is not None else self._children

        async def accept() -> None:
            if self._closing or callbacks.closing:
                raise CallbackRefusedError("DingTalk acceptance is stopping")
            await start()

        if loop is asyncio.get_running_loop():
            await callbacks.run(accept)
            return
        future = callbacks.submit(loop, accept)
        await asyncio.wrap_future(future)

    async def start_client(
        self,
        agent_id: uuid.UUID,
        app_key: str,
        app_secret: str,
    ) -> None:
        """Start a DingTalk Stream client for a specific agent."""
        if not app_key or not app_secret:
            logger.warning(f"[DingTalk Stream] Missing credentials for {agent_id}, skipping")
            return

        logger.info(f"[DingTalk Stream] Starting client for agent {agent_id} (AppKey: {app_key[:8]}...)")

        async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
            await self._start_client(agent_id, app_key, app_secret)

    async def _start_client(self, agent_id: uuid.UUID, app_key: str, app_secret: str) -> None:
        source = await acquire_stream_source(agent_id, ChannelType.DINGTALK, (app_key, app_secret))
        self._main_loop = asyncio.get_running_loop()
        await self._stop_client(agent_id)
        existing = self._threads.get(agent_id)
        if existing and existing.is_alive():
            # A thread that outlived its join is still stopping; a later pass retries the stop, never a second link.
            logger.warning("[DingTalk Stream] Previous thread for {} is still stopping; not starting another", agent_id)
            return
        if self._closing:
            logger.info(f"[DingTalk Stream] Manager is closing; not starting a client for agent {agent_id}")
            return

        stop_event = threading.Event()
        self._stop_events[agent_id] = stop_event
        callbacks = self._callbacks[agent_id] = CallbackAdmission()
        self._transports[agent_id] = DingTalkTransport(stop_event)
        thread = threading.Thread(
            target=self._run_client_thread,
            args=(agent_id, app_key, app_secret, stop_event, callbacks, source),
            name=f"dingtalk-stream-{str(agent_id)[:8]}",
            daemon=True,
        )
        self._threads[agent_id] = thread
        self._sources[agent_id] = source
        thread.start()
        logger.info(f"[DingTalk Stream] Client thread started for agent {agent_id}")

    def _run_client_thread(
        self,
        agent_id: uuid.UUID,
        app_key: str,
        app_secret: str,
        stop_event: threading.Event,
        callbacks: CallbackAdmission | None = None,
        source: StreamSource | None = None,
    ):
        """Run the DingTalk Stream client with auto-reconnect."""
        try:
            import dingtalk_stream
        except ImportError:
            logger.warning(
                "[DingTalk Stream] dingtalk-stream package not installed. Install with: pip install dingtalk-stream"
            )
            return

        # Reference to manager's main loop for async dispatch
        main_loop = self._main_loop
        backoff = ReconnectBackoff(
            base_seconds=DINGTALK_RECONNECT_BASE_SECONDS,
            cap_seconds=DINGTALK_RECONNECT_CAP_SECONDS,
            healthy_seconds=DINGTALK_HEALTHY_RUN_SECONDS,
            random=_random_source,
            clock=_clock,
        )
        manager_self = self
        admission = callbacks if callbacks is not None else CallbackAdmission()
        transport = self._transports.get(agent_id) or DingTalkTransport(stop_event)

        async def process_dingtalk_stream_message(message: dingtalk_stream.CallbackMessage) -> tuple[int, str]:
            """Handle incoming bot message from DingTalk Stream.

            NOTE: The SDK invokes this method in the thread's own asyncio loop,
            so we must dispatch to the main FastAPI loop for DB + LLM work.
            """
            try:
                # Parse the raw data
                raw_data = cast("object", message.data)
                incoming = dingtalk_chatbot_message(raw_data)
                if is_object_dict(raw_data):
                    parsed_data = json_object_from(raw_data)
                elif isinstance(raw_data, (str, bytes, bytearray)):
                    loaded = json_loads_value(raw_data)
                    if not is_object_dict(loaded):
                        raise TypeError("DingTalk callback payload must be an object")
                    parsed_data = json_object_from(loaded)
                else:
                    raise TypeError("DingTalk callback payload must be an object")
                msg_data = parse_dingtalk_message(parsed_data)

                msgtype = msg_data.get("msgtype", "text")
                sender_staff_id = incoming.sender_staff_id or incoming.sender_id or ""
                message_id = incoming.message_id or ""
                conversation_id = incoming.conversation_id or ""
                conversation_type = incoming.conversation_type or "1"

                logger.info(f"[DingTalk Stream] Received {msgtype} message for agent {agent_id}")

                if not message_id:
                    # The ID is the receipt key's only per-message part, so messages without one would share a key.
                    # DingTalk never re-pushes a bot message, so an error ack would only add noise: acknowledge first.
                    logger.warning(
                        "[DingTalk Stream] Ignored a {} message without a message ID for agent {}", msgtype, agent_id
                    )
                    return dingtalk_stream.AckMessage.STATUS_OK, "ignored message without ID"

                if msgtype == "text":
                    # Plain text: use existing logic
                    text_list_raw = incoming.get_text_list()
                    text_list: list[str] = [str(part) for part in text_list_raw] if text_list_raw is not None else []
                    user_text = " ".join(text_list).strip() if text_list else ""
                    if not user_text:
                        return dingtalk_stream.AckMessage.STATUS_OK, "empty message"

                    logger.info(f"[DingTalk Stream] Text for agent {agent_id}: {len(user_text)} characters")

                    from app.api.dingtalk import process_dingtalk_message

                    if source is None:
                        raise RuntimeError("DingTalk connection source is required")
                    native = ChannelEvent(
                        config_id=source.config_id,
                        agent_id=agent_id,
                        provider="dingtalk",
                        event_key=event_key(source, conversation_id, message_id),
                        sender_id=sender_staff_id,
                        conversation_id=conversation_ref(conversation_id, conversation_type, sender_staff_id),
                        text=user_text,
                        is_group=conversation_type == "2",
                        stream_source=source,
                    )

                    await manager_self._dispatch(
                        main_loop, lambda: process_dingtalk_message(native=native, user_text=user_text), admission
                    )

                else:
                    # Non-text message: authorize and record it before the acknowledgement; a worker fetches its files
                    if source is None:
                        raise RuntimeError("DingTalk connection source is required")
                    media, descriptor = media_event(
                        msg_data,
                        source=source,
                        agent_id=agent_id,
                        sender_staff_id=sender_staff_id,
                        conversation_id=conversation_id,
                        conversation_type=conversation_type,
                        message_id=message_id,
                    )
                    await manager_self._dispatch(main_loop, lambda: admit_dingtalk_media(media, descriptor), admission)

                return dingtalk_stream.AckMessage.STATUS_OK, "ok"
            except asyncio.CancelledError:
                return dingtalk_stream.AckMessage.STATUS_SYSTEM_EXCEPTION, "DingTalk acceptance cancelled"
            except ChannelUserResolutionError:
                logger.info(
                    "[DingTalk Stream] Ignored a message from a sender who is not a linked member of agent {}", agent_id
                )
                return dingtalk_stream.AckMessage.STATUS_OK, "ignored unlinked sender"
            except Exception as error:
                logger.error("[DingTalk Stream] Error in message handler: {}", type(error).__name__)
                return dingtalk_stream.AckMessage.STATUS_SYSTEM_EXCEPTION, _ACCEPTANCE_FAILED

        class MaraClawChatbotHandler(dingtalk_stream.ChatbotHandler):
            """Dispatches DingTalk stream messages to the MaraClaw LLM pipeline."""

            @override
            async def raw_process(
                self, callback_message: dingtalk_stream.CallbackMessage
            ) -> dingtalk_stream.AckMessage:
                code, message = await process_dingtalk_stream_message(callback_message)
                ack = dingtalk_stream.AckMessage()
                ack.code = code
                headers = ack.headers
                for name, value in (
                    ("message_id", callback_message.headers.message_id),
                    ("content_type", "application/json"),
                ):
                    setattr(headers, name, value)
                ack.data = {"response": message}
                return ack

        while not stop_event.is_set():
            # Read before building the client, so a build error is measured from this attempt, not an earlier run.
            started = backoff.started()
            try:
                credential = dingtalk_stream.Credential(client_id=app_key, client_secret=app_secret)
                client = dingtalk_stream.DingTalkStreamClient(credential=credential)
                handler = MaraClawChatbotHandler()
                client.register_callback_handler(
                    dingtalk_stream.chatbot.ChatbotMessage.TOPIC,
                    handler,
                )

                logger.info(f"[DingTalk Stream] Connecting for agent {agent_id}... (attempt {backoff.failures + 1})")
                transport.run(client)

                if stop_event.is_set():
                    break  # intentional stop, no retry

                logger.warning(f"[DingTalk Stream] Connection lost for agent {agent_id}, will retry...")

            except Exception as e:
                logger.error(f"[DingTalk Stream] Connection error for {agent_id} (attempt {backoff.failures + 1}): {e}")

            delay = backoff.next_delay(started)
            logger.info(f"[DingTalk Stream] Retrying in {delay:.1f}s for agent {agent_id}...")
            # Use stop_event.wait so we exit immediately if stopped
            if stop_event.wait(timeout=delay):
                break  # stop was requested during wait

        logger.info(f"[DingTalk Stream] Client stopped for agent {agent_id}")

    async def stop_client(self, agent_id: uuid.UUID):
        """Stop a running Stream client for an agent."""
        async with self._lifecycle_locks.setdefault(agent_id, asyncio.Lock()):
            await self._stop_client(agent_id)

    async def _stop_client(self, agent_id: uuid.UUID) -> None:
        _ = self._sources.pop(agent_id, None)
        callbacks = self._callbacks.pop(agent_id, None)
        if callbacks:
            callbacks.close()
        stop_event = self._stop_events.get(agent_id)
        if stop_event:
            stop_event.set()
        thread = self._threads.get(agent_id)
        transport = self._transports.get(agent_id)
        if callbacks:
            await callbacks.stop()
        if transport:
            transport.stop()
        if thread and thread.is_alive():
            logger.info(f"[DingTalk Stream] Stopping client for agent {agent_id}, waiting for thread...")
            await asyncio.to_thread(thread.join, 5)
            if thread.is_alive():
                logger.warning(f"[DingTalk Stream] Thread for {agent_id} did not exit within 5s")
                return
        self._threads.pop(agent_id, None)
        self._stop_events.pop(agent_id, None)
        self._transports.pop(agent_id, None)

    async def stop_all(self) -> None:
        self.close()
        for callbacks in self._callbacks.values():
            callbacks.close()
        for stop_event in tuple(self._stop_events.values()):
            stop_event.set()
        await self._children.stop()
        results = await asyncio.gather(
            *(self.stop_client(aid) for aid in set(self._threads) | set(self._callbacks)), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.warning("[DingTalk Stream] Cleanup failed: {}", result)
        self._main_loop = None

    def live_source(self, agent_id: uuid.UUID) -> StreamSource | None:
        """A thread that outlived its stop join has no callbacks left: it is stopping, not live."""
        thread = self._threads.get(agent_id)
        if agent_id not in self._callbacks or thread is None or not thread.is_alive():
            return None
        return self._sources.get(agent_id)

    def tracked_agents(self) -> set[uuid.UUID]:
        return set(self._threads) | set(self._callbacks)

    async def ensure_source(self, config: ChannelConfigRecord, source: StreamSource) -> None:
        app_key, app_secret = connection_credentials(config)
        async with self._lifecycle_locks.setdefault(config.agent_id, asyncio.Lock()):
            if self.live_source(config.agent_id) != source:
                await self._start_client(config.agent_id, app_key, app_secret)

    async def reconcile_clients(self) -> None:
        """One connector pass over the configured DingTalk rows; webhook-mode rows never open a stream."""
        _ = await self._reconciler.reconcile(self)

    def status(self) -> dict[str, bool]:
        """Return status of all active Stream clients."""
        return {str(aid): self._threads[aid].is_alive() for aid in self._threads}


dingtalk_stream_manager = DingTalkStreamManager()
