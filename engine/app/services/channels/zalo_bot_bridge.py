"""Restricted process boundary for the vendored Node Zalo Bot SDK."""

import json
import os
import subprocess
from pathlib import Path
from typing import Annotated, ClassVar, Final, Literal

import anyio
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.core.json_types import JsonObject
from app.records.channel_config import ChannelConfigRecord
from app.records.outbound_plan import OutboundProvider
from app.schemas.zalo_bot import ZALO_BOT_TEXT_LIMIT, ZaloBotToken
from app.services.channels.outbound_errors import (
    ProviderDeliveryError,
    ProviderPayloadRejectedError,
    ProviderPermanentError,
)
from app.services.channels.zalo_bot import valid_zalo_bot_id

_BRIDGE: Final = Path(__file__).resolve().parents[3] / "connectors/zalo_bot/dist/src/bridge.js"
_SLOTS: Final = anyio.CapacityLimiter(8)
_TOKEN: Final = TypeAdapter(ZaloBotToken)
type _ErrorCode = Literal[
    "invalid_request",
    "credentials_rejected",
    "provider_rejected",
    "transport_failed",
    "invalid_response",
    "chat_unavailable",
    "sending_not_permitted",
    "content_rejected",
    "quota_exhausted",
]


class _BridgeSuccess(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    ok: Literal[True]
    id: str = Field(min_length=1, max_length=256)


class _BridgeFailure(BaseModel):
    model_config: ClassVar[ConfigDict] = _BridgeSuccess.model_config

    ok: Literal[False]
    code: _ErrorCode


_RESULT: Final = TypeAdapter(Annotated[_BridgeSuccess | _BridgeFailure, Field(discriminator="ok")])


async def _call(payload: JsonObject) -> str:
    provider = OutboundProvider.ZALO_BOT
    lang = "en" if os.environ.get("ZALO_BOT_LANG", "").strip().lower() == "en" else "vi"
    try:
        with anyio.fail_after(8):
            async with _SLOTS:
                reply = await anyio.run_process(
                    ["node", str(_BRIDGE)],
                    input=json.dumps(payload, ensure_ascii=True).encode(),
                    stderr=subprocess.DEVNULL,
                    env={"PATH": os.getenv("PATH", os.defpath), "ZALO_BOT_LANG": lang},
                    check=False,
                )
    except OSError, TimeoutError:
        raise ProviderDeliveryError(provider, "transport_failed") from None
    if reply.returncode != 0:
        raise ProviderDeliveryError(provider, "bridge_unavailable")
    try:
        result = _RESULT.validate_json(reply.stdout)
    except ValidationError:
        raise ProviderDeliveryError(provider, "invalid_response") from None
    match result:
        case _BridgeSuccess(id=identifier):
            return identifier
        case _BridgeFailure(code="credentials_rejected"):
            raise ProviderPermanentError(provider, "credentials_rejected")
        case _BridgeFailure(code=("invalid_request" | "content_rejected") as code):
            raise ProviderPayloadRejectedError(provider, code)
        case _BridgeFailure(code=("chat_unavailable" | "sending_not_permitted" | "quota_exhausted") as code) if (
            payload["action"] == "send"
        ):
            raise ProviderPermanentError(provider, code)
        case _BridgeFailure(code=code):
            raise ProviderDeliveryError(provider, code)


async def identify_zalo_bot(token: ZaloBotToken) -> str:
    account = await _call({"action": "identify", "token": token})
    if not valid_zalo_bot_id(account):
        raise ProviderDeliveryError(OutboundProvider.ZALO_BOT, "invalid_identity")
    return account


async def send_zalo_bot_text(config: ChannelConfigRecord, destination: str, text: str) -> str:
    provider = OutboundProvider.ZALO_BOT
    try:
        token = _TOKEN.validate_python(config.app_secret)
    except ValidationError:
        raise ProviderPermanentError(provider, "credentials_unavailable") from None
    if not valid_zalo_bot_id(destination) or not text.strip() or len(text) > ZALO_BOT_TEXT_LIMIT:
        raise ProviderPayloadRejectedError(provider, "invalid_private_text")
    return await _call({"action": "send", "token": token, "chat_id": destination, "text": text})
