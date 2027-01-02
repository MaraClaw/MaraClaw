import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.records.identity import AuthProviderType
from app.services.auth_provider import (
    BaseAuthProvider,
    DingTalkAuthProvider,
    FeishuAuthProvider,
    GitHubAuthProvider,
    GoogleAuthProvider,
    WeComAuthProvider,
)
from app.services.auth_registry import AuthProviderRegistry
from app.services.google_workspace_oauth import (
    GOOGLE_SSO_STATE_KIND,
    parse_google_oauth_state,
    sign_google_oauth_state,
    sign_google_sso_state,
)
from app.services.identity_provider_lookup import get_preferred_identity_provider
from im_token_cache_fakes import captured_app_log


class _DummyResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _DummyAsyncClient:
    def __init__(self, responses):
        self._responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *args, **kwargs):
        return self._responses.pop(0)


class _DummyResult:
    def __init__(self, values):
        self._values = list(values)

    def scalars(self):
        return self

    def all(self):
        return list(self._values)


@pytest.mark.asyncio
async def test_feishu_auth_provider_get_user_info():
    provider = FeishuAuthProvider(config={"app_id": "app-id", "app_secret": "app-secret"})

    responses = [
        _DummyResponse(
            {
                "data": {
                    "open_id": "ou_open_123",
                    "union_id": "on_union_456",
                    "name": "Alice",
                    "email": "alice@example.com",
                    "mobile": "13800000000",
                }
            }
        ),
    ]

    with (
        patch("app.services.auth_provider.httpx.AsyncClient", return_value=_DummyAsyncClient(responses)),
        patch.object(provider, "get_app_access_token", AsyncMock(return_value="app-token")),
    ):
        user_info = await provider.get_user_info("user-token")

    assert user_info.provider_user_id is None
    assert user_info.provider_union_id == "on_union_456"
    assert user_info.name == "Alice"
    assert user_info.email == "alice@example.com"
    assert user_info.mobile == "13800000000"


@pytest.mark.asyncio
async def test_identity_provider_lookup_tolerates_duplicate_rows(monkeypatch):
    from app.dao import identity_provider_dao
    from app.records.identity import IdentityProviderRecord

    tenant_id = uuid.uuid4()
    newer = IdentityProviderRecord(
        id=uuid.uuid4(),
        provider_type=AuthProviderType.GOOGLE_WORKSPACE,
        name="Newer Google Workspace",
        tenant_id=tenant_id,
        is_active=True,
        config={"client_id": "new"},
        updated_at=datetime(2025, 1, 1, tzinfo=UTC),
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
    )

    async def preferred(provider_type, tenant_id_arg=None, *, is_active=True):
        assert provider_type == "google_workspace"
        assert str(tenant_id_arg) == str(tenant_id)
        assert is_active is True
        return newer

    monkeypatch.setattr(identity_provider_dao, "get_preferred", preferred)

    provider = await get_preferred_identity_provider(
        "google_workspace",
        str(tenant_id),
        is_active=True,
    )

    assert provider is newer


@pytest.mark.asyncio
async def test_auth_registry_uses_preferred_provider_when_duplicates_exist(monkeypatch):
    from app.dao import identity_provider_dao
    from app.records.identity import IdentityProviderRecord

    tenant_id = uuid.uuid4()
    provider = IdentityProviderRecord(
        id=uuid.uuid4(),
        provider_type=AuthProviderType.GOOGLE_WORKSPACE,
        name="Google Workspace",
        tenant_id=tenant_id,
        is_active=True,
        config={"client_id": "client-id", "client_secret": "secret"},
        updated_at=datetime(2025, 1, 1, tzinfo=UTC),
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
    )

    async def preferred(provider_type, tenant_id_arg=None, *, is_active=True):
        assert provider_type == "google_workspace"
        assert str(tenant_id_arg) == str(tenant_id)
        assert is_active is True
        return provider

    monkeypatch.setattr(identity_provider_dao, "get_preferred", preferred)
    registry = AuthProviderRegistry()
    result = await registry.get_provider("google_workspace", str(tenant_id))

    assert result is not None
    assert result.provider is provider


def test_google_workspace_sso_state_includes_provider_id():
    sid = uuid.uuid4()
    provider_id = uuid.uuid4()

    state = sign_google_sso_state(sid, provider_id)
    parsed = parse_google_oauth_state(state)

    assert parsed == (GOOGLE_SSO_STATE_KIND, (sid, provider_id))


def test_google_workspace_legacy_sso_state_still_parses():
    sid = uuid.uuid4()

    state = sign_google_oauth_state(GOOGLE_SSO_STATE_KIND, sid)
    parsed = parse_google_oauth_state(state)

    assert parsed == (GOOGLE_SSO_STATE_KIND, (sid,))


async def test_a_dingtalk_login_logs_nothing_about_the_person():
    profile = {"nick": "marker-42", "email": "marker-42@example.com", "mobile": "marker-42", "unionId": "union"}
    client = _DummyAsyncClient([httpx.Response(200, json=profile)])
    provider = DingTalkAuthProvider(config={"app_key": "key", "app_secret": "secret"})

    with patch("app.services.auth_provider.httpx.AsyncClient", return_value=client), captured_app_log() as log:
        info = await provider.get_user_info("token")

    assert (info.name, info.email, info.mobile) == ("marker-42", "marker-42@example.com", "marker-42")
    assert "marker-42" not in "".join(log)


async def test_a_feishu_login_logs_nothing_about_the_person():
    profile = {"name": "marker-42", "email": "marker-42@example.com", "union_id": "marker-42"}
    client = _DummyAsyncClient([httpx.Response(200, json={"code": 0, "data": profile})])
    provider = FeishuAuthProvider(config={"app_id": "app-id", "app_secret": "app-secret"})

    with patch("app.services.auth_provider.httpx.AsyncClient", return_value=client), captured_app_log() as log:
        info = await provider.get_user_info("token")

    assert (info.name, info.provider_union_id) == ("marker-42", "marker-42")
    assert "marker-42" not in "".join(log)


def _answered_by(answer: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.AsyncClient]:
    """Stand in for ``httpx.AsyncClient``: a client whose requests are answered by ``answer``."""
    connect = httpx.AsyncClient
    return lambda **options: connect(transport=httpx.MockTransport(answer), **options)


@pytest.mark.parametrize(
    ("profile", "facts"),
    [
        ({"errcode": 0, "name": "marker-42", "email": "marker-42@example.com", "mobile": "marker-42"}, ()),
        ({"errcode": 60011, "errmsg": "no privilege", "mobile": "marker-42"}, ("60011", "no privilege")),
        (httpx.ConnectError("marker-42 cannot be reached"), ("ConnectError",)),
    ],
    ids=["accepted", "refused", "raised"],
)
@pytest.mark.parametrize("ticket", [{"user_ticket": "ticket marker-42"}, {}], ids=["ticket", "no-ticket"])
async def test_a_wecom_login_logs_what_became_of_each_step_and_nothing_about_the_person(
    profile: dict[str, object] | httpx.HTTPError, facts: tuple[str, ...], ticket: dict[str, str]
):
    # Given a person whose user id, ticket and profile carry a marker, and two profile calls that end alike
    def answer(request: httpx.Request) -> httpx.Response:
        match request.url.path.rpartition("/")[2]:
            case "gettoken":
                return httpx.Response(200, json={"errcode": 0, "access_token": "token"})
            case "getuserinfo":
                return httpx.Response(200, json={"errcode": 0, "userid": "marker-42", **ticket})
            case _ if isinstance(profile, httpx.HTTPError):
                raise profile
            case _:
                return httpx.Response(200, json=profile)

    provider = WeComAuthProvider(config={"corp_id": "corp", "secret": "secret"})
    # When the person signs in
    with patch("app.services.auth_provider.httpx.AsyncClient", _answered_by(answer)), captured_app_log() as log:
        token = await provider.exchange_code_for_token("code")
    # Then the login goes on, with one line for each step
    assert (await provider.get_user_info(str(token["access_token"]))).provider_user_id == "marker-42"
    assert "marker-42" not in "".join(log)
    assert len(log) == 2
    assert [line for line in log[0 if ticket else 1 :] if any(fact not in line for fact in facts)] == []


@pytest.mark.parametrize(
    ("provider", "status", "reply", "facts"),
    [
        (
            WeComAuthProvider(config={"corp_id": "corp", "secret": "secret"}),
            200,
            {"errcode": 40029, "errmsg": "invalid code", "access_token": "token", "openid": "marker-42"},
            ("40029",),
        ),
        (
            DingTalkAuthProvider(config={"app_key": "key", "app_secret": "secret"}),
            400,
            {"code": "invalidCode", "message": "the code expired", "requestid": "marker-42"},
            ("invalidCode", "the code expired"),
        ),
        (
            GoogleAuthProvider(config={"client_id": "id", "client_secret": "secret"}),
            400,
            {"error": "invalid_grant", "error_description": "Bad Request", "login_hint": "marker-42"},
            ("400", "invalid_grant", "Bad Request"),
        ),
        (
            GitHubAuthProvider(config={"client_id": "id", "client_secret": "secret"}),
            404,
            {"message": "Not Found", "login": "marker-42"},
            ("404", "Not Found"),
        ),
    ],
    ids=["wecom", "dingtalk", "google", "github"],
)
async def test_a_refused_login_code_is_logged_by_its_code_and_not_by_the_whole_reply(
    provider: BaseAuthProvider, status: int, reply: dict[str, object], facts: tuple[str, ...]
):
    client = _answered_by(lambda _request: httpx.Response(status, json=reply))

    with patch("app.services.auth_provider.httpx.AsyncClient", client), captured_app_log() as log:
        token = await provider.exchange_code_for_token("code")

    assert token == {}
    assert "marker-42" not in "".join(log)
    (line,) = log
    assert [fact for fact in facts if fact not in line] == []


@pytest.mark.parametrize("message", ["no permission", None])
async def test_a_refused_dingtalk_profile_is_told_by_its_code_and_not_by_the_whole_reply(message: str | None):
    reply = {"code": "Forbidden.AccessDenied", "message": message, "requestid": "marker-42"}
    client = _answered_by(lambda _request: httpx.Response(403, json=reply))
    provider = DingTalkAuthProvider(config={"app_key": "key", "app_secret": "secret"})

    with (
        patch("app.services.auth_provider.httpx.AsyncClient", client),
        captured_app_log() as log,
        pytest.raises(httpx.HTTPStatusError, match=message or "Forbidden.AccessDenied") as refusal,
    ):
        await provider.get_user_info("token")

    (line,) = log
    assert "marker-42" not in f"{line}{refusal.value}"
    assert [fact for fact in ("403", "Forbidden.AccessDenied", str(message)) if fact not in line] == []


async def test_a_refused_wecom_login_token_is_logged_by_status_and_code():
    client = _DummyAsyncClient([httpx.Response(200, json={"errcode": 40013, "errmsg": "marker-42 is blocked"})])
    provider = WeComAuthProvider(config={"corp_id": "corp", "secret": "secret"})

    with patch("app.services.auth_provider.httpx.AsyncClient", return_value=client), captured_app_log() as log:
        token = await provider.exchange_code_for_token("code")

    assert token == {}
    assert "marker-42" not in "".join(log)
    (line,) = log
    assert line.endswith("[WeCom SSO] gettoken failed: HTTP 200 errcode=40013\n")
