"""Persisted channel configuration types, not provider registry keys."""

from enum import StrEnum


class ChannelType(StrEnum):
    FEISHU = "feishu"
    WECOM = "wecom"
    WECHAT = "wechat"
    WHATSAPP = "whatsapp"
    DINGTALK = "dingtalk"
    SLACK = "slack"
    DISCORD = "discord"
    ATLASSIAN = "atlassian"
    MICROSOFT_TEAMS = "microsoft_teams"
    GOOGLE_CHAT = "google_chat"
    TELEGRAM = "telegram"
    ZALO_PERSONAL = "zalo_personal"
    ZALO_BOT = "zalo_bot"


def channel_identity_namespace(channel: str) -> str:
    """Keep the namespace of existing credentials, link codes and native event identities stable."""
    match channel:
        case ChannelType.ZALO_PERSONAL:
            return "zalo"
        case ChannelType.ZALO_BOT:
            return "zalo-bot"
        case _:
            return channel
