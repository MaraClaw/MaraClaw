"""Fixed service-produced fragments and consumed template metadata."""

from typing import Literal, NotRequired

from typing_extensions import TypedDict

from app.core.json_types import JsonObject, JsonValue


class OpenClawGatewayAuth(TypedDict, closed=True):
    mode: Literal["token"]
    token: str


class OpenClawControlUi(TypedDict, closed=True):
    enabled: Literal[False]
    allowedOrigins: list[Literal["http://localhost:18789", "http://127.0.0.1:18789"]]


type GatewayResourceProfile = Literal["auto", "standard", "lean"]


class OpenClawGatewayResources(TypedDict, closed=True):
    profile: GatewayResourceProfile


class OpenClawGateway(TypedDict, closed=True):
    mode: Literal["local"]
    bind: Literal["lan"]
    port: Literal[18789]
    auth: OpenClawGatewayAuth
    controlUi: OpenClawControlUi
    resources: NotRequired[OpenClawGatewayResources]


type OpenClawProviderApi = Literal["openai-completions", "openai-responses", "ollama"]


class OpenClawModelCompat(TypedDict, closed=True):
    thinkingFormat: NotRequired[str]
    supportsReasoningEffort: NotRequired[bool]
    supportedReasoningEfforts: NotRequired[list[str]]
    reasoningEffortMap: NotRequired[dict[str, str]]


class OpenClawProviderModel(TypedDict, closed=True):
    id: str
    name: str
    maxTokens: NotRequired[int]
    input: NotRequired[list[Literal["text", "image"]]]
    reasoning: NotRequired[bool]
    compat: NotRequired[OpenClawModelCompat]


class OpenClawProviderEntry(TypedDict, closed=True):
    baseUrl: NotRequired[str]
    api: NotRequired[OpenClawProviderApi]
    apiKey: NotRequired[str]
    auth: NotRequired[Literal["none"]]
    models: NotRequired[list[OpenClawProviderModel]]


class WeChatContextEntry(TypedDict, closed=True):
    context_token: str
    conv_id: str
    updated_at: str


class TemplateMetadata(TypedDict, extra_items=JsonValue):
    name: str
    description: str
    icon: str
    category: str
    capability_bullets: NotRequired[list[str]]
    default_skills: NotRequired[list[str]]
    default_mcp_servers: NotRequired[list[str]]
    default_autonomy_policy: NotRequired[JsonObject]


class TemplateSeed(TypedDict):
    name: str
    description: str
    icon: str
    category: str
    is_builtin: bool
    capability_bullets: list[str]
    bootstrap_content: str | None
    soul_template: str
    default_skills: list[str]
    default_autonomy_policy: JsonObject
    default_mcp_servers: NotRequired[list[str]]


class TenantToolSettings(TypedDict, closed=True):
    config: JsonObject


class GoogleChatThread(TypedDict, closed=True):
    name: str


class GoogleChatMessage(TypedDict, closed=True):
    text: str
    thread: NotRequired[GoogleChatThread]


class TeamsConversation(TypedDict, closed=True):
    id: str


class TeamsMessageActivity(TypedDict, closed=True):
    type: Literal["message"]
    text: str
    conversation: TeamsConversation
