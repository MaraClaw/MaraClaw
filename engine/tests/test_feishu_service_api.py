import asyncio
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from lark_oapi.core.model import BaseResponse, RawResponse

from app.core.json_types import JsonObject
from app.services import feishu_service as feishu_service_module
from app.services.feishu_service import FeishuAPIError
from im_token_cache_fakes import captured_app_log, install_token_cache


@pytest.fixture(autouse=True)
def _token_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = install_token_cache(monkeypatch)


class _FakeResponse:
    def __init__(self, status_code: int, payload: JsonObject):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> JsonObject:
        return self._payload


class _FakeAsyncClient:
    def __init__(self, *, send_payload: JsonObject | None = None, patch_payload: JsonObject | None = None):
        self._send_payload = send_payload or {"code": 0, "msg": "ok", "data": {"message_id": "m_1"}}
        self._patch_payload = patch_payload or {"code": 0, "msg": "ok"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, **_kwargs):
        if "app_access_token/internal" in url:
            return _FakeResponse(200, {"app_access_token": "token_x"})
        return _FakeResponse(200, self._send_payload)

    async def patch(self, _url, **_kwargs):
        return _FakeResponse(200, self._patch_payload)


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalars(self):
        return self

    def first(self):
        return self._value


@pytest.mark.asyncio
async def test_send_message_raises_when_business_code_nonzero(monkeypatch):
    monkeypatch.setattr(
        feishu_service_module.httpx,
        "AsyncClient",
        lambda: _FakeAsyncClient(send_payload={"code": 99991663, "msg": "rate limited"}),
    )

    with pytest.raises(RuntimeError, match="code=99991663"):
        await feishu_service_module.feishu_service.send_message(
            "app_id",
            "app_secret",
            "ou_xxx",
            "text",
            '{"text":"hello"}',
            stage="unit_test_send",
        )


@pytest.mark.asyncio
async def test_patch_message_raises_when_business_code_nonzero(monkeypatch):
    monkeypatch.setattr(
        feishu_service_module.httpx,
        "AsyncClient",
        lambda: _FakeAsyncClient(patch_payload={"code": 10019, "msg": "invalid card content"}),
    )

    with pytest.raises(RuntimeError, match="code=10019"):
        await feishu_service_module.feishu_service.patch_message(
            "app_id",
            "app_secret",
            "om_xxx",
            '{"content":"test"}',
            stage="unit_test_patch",
        )


REFUSAL: JsonObject = {"code": 230002, "msg": "marker-42 is blocked", "error": {"log_id": "log-7"}}
REFUSAL_FACTS = ("http_status=400", "code=230002", "log_id=log-7")


def test_a_refused_call_is_logged_by_codes_and_log_id_without_the_provider_text() -> None:
    # Given a refusal whose text carries a marker.
    refused = httpx.Response(400, json=REFUSAL)

    # When it is parsed.
    with captured_app_log() as log, pytest.raises(FeishuAPIError) as error:
        _ = feishu_service_module.FeishuService._parse_api_response(refused, stage="send_reply", message_id="om_1")

    # Then both lines lead Feishu support to the request, and only the exception keeps the text.
    assert "marker-42" not in "".join(log)
    http_failure, business_failure = log
    for fact in ("send_reply", "message_id=om_1", *REFUSAL_FACTS):
        assert fact in http_failure
        assert fact in business_failure
    assert "marker-42 is blocked" in str(error.value)


@pytest.mark.parametrize(
    ("refused", "facts"),
    [(httpx.Response(400, json=REFUSAL), REFUSAL_FACTS), (httpx.Response(502, text="marker-42"), ("http_status=502",))],
    ids=["code", "no-json"],
)
async def test_a_refused_file_message_is_logged_without_recipient_file_name_or_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, refused: httpx.Response, facts: tuple[str, ...]
) -> None:
    # Given an upload Feishu takes and two messages it refuses.
    document = tmp_path / "marker-42.pdf"
    _ = document.write_bytes(b"report")
    original = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            return refused
        return httpx.Response(200, json={"code": 0, "app_access_token": "tok", "data": {"file_key": "file-7"}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: original(transport=httpx.MockTransport(answer)))

    # When the file is sent with a text.
    with captured_app_log() as log, suppress(ValueError):
        _ = await feishu_service_module.feishu_service.upload_and_send_file(
            "app", "secret", "marker-42", document, accompany_msg="text marker-42"
        )

    # Then each refusal has one line with the provider's codes.
    assert "marker-42" not in "".join(log)
    text_refused, file_refused = log
    for fact in ("receive_id_type=open_id", *facts):
        assert fact in text_refused
        assert fact in file_refused
    assert "file_key=file-7" in file_refused


def _mock_feishu(monkeypatch: pytest.MonkeyPatch, token_body: JsonObject) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    original = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "app_access_token" in request.url.path:
            return httpx.Response(200, json=token_body)
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs)
    )
    return requests


async def test_concurrent_calls_for_one_app_mint_a_single_token(monkeypatch):
    requests = _mock_feishu(monkeypatch, {"code": 0, "app_access_token": "tok", "expire": 7200})
    service = feishu_service_module.feishu_service

    await asyncio.gather(
        *(service.patch_message("app", "secret", f"om_{index}", "{}") for index in range(3)),
        service.send_message("app", "secret", "ou_1", "text", "{}"),
    )

    assert sum("app_access_token" in request.url.path for request in requests) == 1
    assert {request.headers["Authorization"] for request in requests if "app_access_token" not in request.url.path} == {
        "Bearer tok"
    }


async def test_strict_send_raises_when_feishu_refuses_the_token(monkeypatch):
    requests = _mock_feishu(monkeypatch, {"code": 10003, "msg": "invalid param"})

    with pytest.raises(FeishuAPIError):
        await feishu_service_module.feishu_service.send_message("app", "secret", "ou_1", "text", "{}", strict=True)

    assert [request.url.path for request in requests] == ["/open-apis/auth/v3/app_access_token/internal"]


@pytest.mark.parametrize(
    ("method", "arguments", "facts"),
    [
        ("create_card_entity", ({"elements": []},), ()),
        (
            "stream_card_content",
            ("card-7", "text", "marker-42", 3),
            ("card_id=card-7", "element_id=text", "sequence=3"),
        ),
        ("set_card_streaming_mode", ("card-7", False, 3), ("card_id=card-7", "streaming_mode=False", "sequence=3")),
        ("update_cardkit_card", ("card-7", {"elements": []}, 3), ("card_id=card-7", "sequence=3")),
    ],
)
async def test_a_refused_card_is_logged_by_code_and_log_id_and_raised_with_feishus_text(
    monkeypatch, method, arguments, facts
):
    refusal = BaseResponse({"code": 230099, "msg": "marker-42 is blocked"})
    refusal.raw = RawResponse()
    refusal.raw.headers["X-Tt-Logid"] = "log-7"
    answer = AsyncMock(return_value=refusal)
    card = SimpleNamespace(acreate=answer, asettings=answer, aupdate=answer)
    cardkit = SimpleNamespace(v1=SimpleNamespace(card=card, card_element=SimpleNamespace(acontent=answer)))
    service = feishu_service_module.FeishuService()
    monkeypatch.setattr(service, "_get_lark_client", lambda *_: SimpleNamespace(cardkit=cardkit))

    with captured_app_log() as log, pytest.raises(RuntimeError, match="code=230099, msg=marker-42 is blocked"):
        await getattr(service, method)("app", "secret", *arguments)

    answer.assert_awaited_once()
    assert "marker-42" not in "".join(log)
    (line,) = log
    assert [fact for fact in (method, "code=230099", "log_id=log-7", *facts) if fact not in line] == []
