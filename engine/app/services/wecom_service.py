"""WeCom (Enterprise WeChat) service for sending messages via Open API."""

import httpx

from app.core.json_types import JsonObject, json_as_int, json_as_str_or, json_object_from_response
from app.core.logging import logger
from app.services.agent_tool_exec.delivery_target import ensure_lease_held
from app.services.channels.outbound_errors import raise_for_status_without_url
from app.services.im_token_cache import (
    ImTokenKey,
    ImTokenRefusedError,
    MintedToken,
    drop_rejected_im_token,
    get_or_mint_im_token,
)


async def get_wecom_access_token(corp_id: str, secret: str, *, strict: bool = False) -> JsonObject:
    """Get WeCom access_token using corp_id and secret.

    API: https://developer.work.weixin.qq.com/document/14403
    """

    async def mint() -> MintedToken:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://qyapi.weixin.qq.com/cgi-bin/gettoken", params={"corpid": corp_id, "corpsecret": secret}
            )
        if resp.is_error:
            raise ImTokenRefusedError(resp)
        data = json_object_from_response(resp)
        if data.get("errcode") != 0:
            raise ImTokenRefusedError(resp)
        return MintedToken(json_as_str_or(data.get("access_token"), ""), json_as_int(data.get("expires_in")))

    try:
        token = await get_or_mint_im_token(ImTokenKey("wecom", corp_id, secret), mint)
    except ImTokenRefusedError as refused:
        if strict:
            raise_for_status_without_url(refused.response, "WeCom")
        data = json_object_from_response(refused.response)
        logger.error(
            f"[WeCom] Failed to get access_token: HTTP {refused.response.status_code} errcode={data.get('errcode')}"
        )
        return {"errcode": data.get("errcode"), "errmsg": data.get("errmsg")}
    return {"access_token": token, "expires_in": 7200}


async def send_wecom_message(
    corp_id: str,
    secret: str,
    user_id: str,
    message: str,
    agent_id: str | None = None,
    *,
    strict: bool = False,
) -> JsonObject:
    """Send a text message to a WeCom user.

    API: https://developer.work.weixin.qq.com/document/14404

    Args:
        corp_id: WeCom corp ID
        secret: WeCom app secret
        user_id: Recipient's user_id
        message: Message content
        agent_id: Optional agent ID (if not specified, uses first available)

    Returns:
        Dict with errcode on success
    """
    # 1. Get access token
    token_result = await get_wecom_access_token(corp_id, secret, strict=strict)
    access_token = token_result.get("access_token")

    if not isinstance(access_token, str) or not access_token:
        return {"errcode": token_result.get("errcode", -1), "errmsg": "Failed to get access_token"}

    # 2. Send message via API
    url = "https://qyapi.weixin.qq.com/cgi-bin/message/send"
    params = {"access_token": access_token}

    # If agent_id is not provided, we'll try to get it from the config
    # For now, require agent_id or fail
    if agent_id in (None, ""):
        return {"errcode": -1, "errmsg": "agent_id is required for WeCom messages"}

    payload: JsonObject = {
        "touser": user_id,
        "msgtype": "text",
        "agentid": agent_id,
        "text": {
            "content": message,
        },
    }

    async with httpx.AsyncClient(timeout=30) as client:
        await ensure_lease_held()
        resp = await client.post(url, params=params, json=payload)
        if strict:
            raise_for_status_without_url(resp, "WeCom")
        data = json_object_from_response(resp)

        if strict and data.get("errcode") is None:
            raise RuntimeError("WeCom did not acknowledge the message")
        if data.get("errcode") == 0:
            logger.info(f"[WeCom] Message sent: msgid={data.get('msgid')}")
            return data
        if data.get("errcode") in {40001, 40014, 42001}:
            await drop_rejected_im_token(ImTokenKey("wecom", corp_id, secret), access_token)
        logger.error(f"[WeCom] Failed to send message: HTTP {resp.status_code} errcode={data.get('errcode')}")
        return data
