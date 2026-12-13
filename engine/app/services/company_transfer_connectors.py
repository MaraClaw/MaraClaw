from uuid import UUID

from app.config import get_settings
from app.process_roles import parse_process_roles, role_enabled


def can_attest_connector_shutdown() -> bool:
    """Whether this process owns the connectors, so only it can attest that none of them still runs for an agent."""
    return role_enabled(parse_process_roles(get_settings().PROCESS_ROLE), "connector")


async def stop_free_transfer_connectors(agent_id: UUID) -> str | None:
    from app.services.dingtalk_stream import dingtalk_stream_manager
    from app.services.discord_gateway import discord_gateway_manager
    from app.services.feishu_ws import feishu_ws_manager
    from app.services.wechat_channel import wechat_poll_manager
    from app.services.wecom_stream import wecom_stream_manager

    await feishu_ws_manager.stop_client(agent_id)
    await dingtalk_stream_manager.stop_client(agent_id)
    await wecom_stream_manager.stop_client(agent_id)
    await wechat_poll_manager.stop_client(agent_id)
    await discord_gateway_manager.stop_client(agent_id)
    from app.dao.whatsapp_personal_dao import get_personal
    from app.dao.zalo_personal_dao import get_personal as get_zalo_personal

    personal = await get_personal(agent_id)
    if personal is not None and personal.claim_token is not None:
        return "connector_cleanup_pending"
    zalo = await get_zalo_personal(agent_id)
    if zalo is not None and zalo.claim_token is not None:
        return "connector_cleanup_pending"
    if dingtalk_stream_manager.status().get(str(agent_id), False):
        return "connector_still_running"
    # API/worker singletons cannot attest that the separate connector owner stopped.
    if not can_attest_connector_shutdown():
        return "connector_cleanup_pending"
    return None
