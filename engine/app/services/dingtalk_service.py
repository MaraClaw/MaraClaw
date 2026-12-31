"""DingTalk service for sending messages via Open API."""

import json
from collections.abc import Awaitable, Callable
from typing import Final

import httpx

from app.core.json_types import JsonObject, JsonValue, json_as_int, json_as_str_or, json_object_from_response
from app.core.logging import logger
from app.services.channels.outbound_errors import raise_for_status_without_url
from app.services.im_token_cache import ImTokenKey, ImTokenRefusedError, MintedToken, get_or_mint_im_token

type BeforePost = Callable[[], Awaitable[None]]

# Failures that leave no request with DingTalk. After any other one it may have read, and delivered, the message.
_NEVER_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


async def get_dingtalk_access_token(app_id: str, app_secret: str, *, strict: bool = False) -> JsonObject:
    """Get DingTalk access_token using app_id and app_secret.

    API: https://open.dingtalk.com/document/orgapp/obtain-access_token
    """

    async def mint() -> MintedToken:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://oapi.dingtalk.com/gettoken", params={"appkey": app_id, "appsecret": app_secret}
            )
        if resp.is_error:
            raise ImTokenRefusedError(resp)
        data = json_object_from_response(resp)
        if data.get("errcode") != 0:
            raise ImTokenRefusedError(resp)
        return MintedToken(json_as_str_or(data.get("access_token"), ""), json_as_int(data.get("expires_in")))

    try:
        try:
            token = await get_or_mint_im_token(ImTokenKey("dingtalk_oapi", app_id, app_secret), mint)
        except ImTokenRefusedError as refused:
            if strict:
                raise_for_status_without_url(refused.response, "DingTalk")
            data = json_object_from_response(refused.response)
            logger.error(
                f"[DingTalk] Failed to get access_token: HTTP {refused.response.status_code} errcode={data.get('errcode')}"
            )
            return {"errcode": data.get("errcode"), "errmsg": data.get("errmsg")}
    except Exception as e:
        if strict:
            raise
        logger.error(f"[DingTalk] Network error getting access_token: {e}")
        return {"errcode": -1, "errmsg": str(e)}
    return {"access_token": token, "expires_in": 7200}


def _acknowledged(data: JsonObject) -> bool:
    """DingTalk accepted the message: it returned a query key and named no recipient as invalid or throttled."""
    return (
        isinstance(data.get("processQueryKey"), str)
        and bool(data.get("processQueryKey"))
        and not bool(data.get("code"))
        and not bool(data.get("errcode"))
        and not bool(data.get("invalidStaffIdList"))
        and not bool(data.get("flowControlledStaffIdList"))
    )


async def send_dingtalk_v1_robot_oto_message(
    app_id: str,
    app_secret: str,
    user_ids: list[str],
    message: str,
    msg_type: str = "text",
    robot_code: str | None = None,
    *,
    strict: bool = False,
    before_post: BeforePost | None = None,
) -> JsonObject:
    """Send single chat messages via Robot using modern v1.0 API (RECOMMENDED).

    API: /v1.0/robot/oToMessages/batchSend
    Docs: https://open.dingtalk.com/document/orgapp/batch-send-single-chat-messages

    A refusal (no token, or an HTTP client error) comes back as ``errcode`` and ``errmsg``. Whatever may have been
    delivered anyway (the request failed once DingTalk could have read it, a server error, an answer that does not
    acknowledge the message) raises, so it is never taken for a refusal and sent again. ``before_post`` runs after the
    token is minted, right before the request goes out.
    """
    token_result = await get_dingtalk_access_token(app_id, app_secret, strict=strict)
    access_token = token_result.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return token_result

    url = "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend"
    headers = {"x-acs-dingtalk-access-token": access_token, "Content-Type": "application/json"}

    # Map text to standard templates
    if msg_type == "markdown":
        msg_key = "sampleMarkdown"
        msg_param = json.dumps({"title": "Notification", "text": message})
    else:
        msg_key = "sampleText"
        msg_param = json.dumps({"content": message})

    payload: JsonObject = {
        "robotCode": robot_code or app_id,
        "userIds": list[JsonValue](user_ids),
        "msgKey": msg_key,
        "msgParam": msg_param,
    }

    if before_post is not None:
        await before_post()

    async with httpx.AsyncClient(timeout=30) as client:
        try:
            resp = await client.post(url, headers=headers, json=payload)
            if strict or resp.status_code >= 500:
                _ = resp.raise_for_status()
            data = json_object_from_response(resp)
            if (strict or resp.status_code == 200) and not _acknowledged(data):
                raise RuntimeError("DingTalk did not acknowledge the message")
            if resp.status_code == 200:
                logger.info(
                    f"[DingTalk] Robot v1.0 OTO batch message sent to {len(user_ids)} recipient(s), "
                    f"processQueryKey={data.get('processQueryKey')}"
                )
                return {"errcode": 0, "processQueryKey": data.get("processQueryKey")}
            logger.error(f"[DingTalk] Failed to send v1.0 OTO message: HTTP {resp.status_code} code={data.get('code')}")
            return {"errcode": resp.status_code, "errmsg": str(data)}
        except _NEVER_SENT as e:
            if strict:
                raise
            logger.error(f"[DingTalk] Network error sending v1.0 OTO message: {type(e).__name__}")
            return {"errcode": -1, "errmsg": str(e)}


async def send_dingtalk_corp_conversation(
    app_id: str,
    app_secret: str,
    user_id: str,
    msg_body: JsonObject,
    agent_id: str,
) -> JsonObject:
    """Send a work notification.

    API: https://open.dingtalk.com/document/orgapp/send-asynchronous-messages-to-users
    """
    token_result = await get_dingtalk_access_token(app_id, app_secret)
    access_token = token_result.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return token_result

    url = "https://oapi.dingtalk.com/topapi/message/corpconversation/asyncsend_v2"
    params = {"access_token": access_token}

    payload: JsonObject = {
        "agent_id": agent_id,
        "userid_list": user_id,
        "msg": msg_body,
    }

    async with httpx.AsyncClient(timeout=30) as client:
        try:
            resp = await client.post(url, params=params, json=payload)
            data = json_object_from_response(resp)
            if data.get("errcode") == 0:
                return data
            logger.error(
                f"[DingTalk] Failed to send corp conversation: HTTP {resp.status_code} errcode={data.get('errcode')}"
            )
            return data
        except Exception as e:
            logger.error(f"[DingTalk] Network error sending corp conversation: {type(e).__name__}")
            return {"errcode": -1, "errmsg": str(e)}


async def send_dingtalk_message(
    app_id: str,
    app_secret: str,
    user_id: str,
    message: str,
    agent_id: str | None = None,
    use_robot: bool = True,
    msg_type: str = "text",
    *,
    strict: bool = False,
    before_post: BeforePost | None = None,
) -> JsonObject:
    """Unified message sending method.

    Default behavior is sending via Robot OTO (Private Message) using v1.0 API, the only send ``before_post`` guards.
    """
    if use_robot:
        # Use v1.0 API for private chat
        return await send_dingtalk_v1_robot_oto_message(
            app_id=app_id,
            app_secret=app_secret,
            user_ids=[user_id],
            message=message,
            msg_type=msg_type,
            strict=strict,
            before_post=before_post,
        )
    # Use Work Notification
    msg_body: JsonObject = {
        "msgtype": msg_type,
        msg_type: {"content": message} if msg_type == "text" else {"title": "Notification", "text": message},
    }
    if agent_id in (None, ""):
        agent_id = app_id
    return await send_dingtalk_corp_conversation(app_id, app_secret, user_id, msg_body, agent_id)


async def download_dingtalk_media(app_id: str, app_secret: str, download_code: str) -> bytes | None:
    """Download a media file from DingTalk using a downloadCode.

    Convenience wrapper that delegates to the DingTalk media module's download helper.
    Returns raw file bytes on success, or None on failure.

    Args:
        app_id: DingTalk app key (robotCode).
        app_secret: DingTalk app secret.
        download_code: The downloadCode from the incoming message payload.
    """
    from app.services.channels.dingtalk_media import download_dingtalk_media as _download

    return await _download(app_id, app_secret, download_code)
