import base64
import gzip
import json
import re
import ssl
import uuid
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.outbound_policy import OutboundPolicyError
from app.services import agent_tools
from app.services.agent_tool_exec import image_downloads, images, images_custom, images_providers
from app.services.agent_tool_exec.workspace_temp import TOOL_MATERIALIZE_MAX_FILE_BYTES
from channel_source_fixtures import Chunked, ExactStream, slices
from im_token_cache_fakes import captured_app_log
from provider_download_fixtures import dns_answers, download_wire, generation_api, ordinary_api, response_bytes
from test_outbound_transport import RecordingBackend

__all__ = ["download_wire"]

Provider = Literal["siliconflow", "openai", "grok", "google", "custom"]
PROVIDERS: tuple[Provider, ...] = ("siliconflow", "openai", "grok", "custom")
EVERY_PROVIDER: tuple[Provider, ...] = (*PROVIDERS, "google")
MIB = 1024 * 1024
KIB = 1024


async def generate(
    provider: Provider, extra_headers: str = '{"X-API-Key":"custom-secret","Cookie":"custom-cookie=private"}'
) -> bytes:
    if provider == "custom":
        return await images_custom._generate_image_custom_api(
            "generation-key",
            "model",
            "https://images.example",
            "/generate",
            "",
            "data.0.url",
            extra_headers,
            30,
            "draw",
            "1024x1024",
        )
    generators = {
        "siliconflow": images_providers._generate_image_siliconflow,
        "openai": images_providers._generate_image_openai,
        "grok": images_providers._generate_image_grok,
        "google": images_providers._generate_image_google,
    }
    return await generators[provider]("generation-key", "model", "https://images.example", "draw", "1024x1024")


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_generation_result_download_has_no_api_credentials_or_cookie_state(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider, scheme: str
) -> None:
    # The download uses the generation origin, so a reused API cookie jar would leak.
    requests = generation_api(monkeypatch, f"{scheme}://images.example/result.png")

    assert await generate(provider) == b"image-bytes"

    assert requests[0].headers["authorization"] == "Bearer generation-key"
    assert download_wire.connections == ["8.8.8.8"]
    stream = download_wire.streams[0]
    assert b"Host: images.example\r\n" in stream.written
    assert b"authorization:" not in stream.written.lower()
    assert b"cookie:" not in stream.written.lower()
    assert b"x-api-key:" not in stream.written.lower()
    assert stream.tls == (("images.example", ssl.CERT_REQUIRED, True) if scheme == "https" else None)
    assert stream.closed


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "target", ["http://127.0.0.1/secret", "http://169.254.169.254/latest/meta-data", "http://[::1]/"]
)
async def test_generation_rejects_private_result_before_dial(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider, target: str
) -> None:
    generation_api(monkeypatch, target)

    with pytest.raises(OutboundPolicyError):
        await generate(provider)

    assert download_wire.connections == []


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_generation_rejects_redirect_to_private_result(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    generation_api(monkeypatch, "https://images.example/result.png")
    download_wire.responses = [response_bytes(b"", status=302, headers="Location: http://127.0.0.1/secret\r\n")]

    with pytest.raises(OutboundPolicyError):
        await generate(provider)

    assert download_wire.connections == ["8.8.8.8"]
    assert download_wire.streams[0].closed


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_generation_rejects_mixed_public_private_dns_without_dial(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    generation_api(monkeypatch, "https://images.example/result.png")
    dns_answers(monkeypatch, lambda _: ("8.8.8.8", "10.0.0.1"))

    with pytest.raises(OutboundPolicyError):
        await generate(provider)

    assert download_wire.connections == []


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("fallback", [False, True])
async def test_generation_rechecks_dns_for_redirect_and_failed_dial(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider, fallback: bool
) -> None:
    generation_api(monkeypatch, "https://images.example/result.png")
    answers = iter([("8.8.8.8", "1.1.1.1"), ("127.0.0.1",)])
    dns_answers(monkeypatch, lambda _: next(answers))
    if fallback:
        download_wire.fail_first = True
    else:
        download_wire.responses = [response_bytes(b"", status=302, headers="Location: /next.png\r\n")]

    with pytest.raises(OutboundPolicyError):
        await generate(provider)

    assert download_wire.connections == ["8.8.8.8"]
    assert all(stream.closed for stream in download_wire.streams)


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_an_image_over_the_limit_stops_the_download_at_the_first_chunk_past_it(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    # Given: a 2 MiB image whose size is declared nowhere
    generation_api(monkeypatch, "https://images.example/result.png")
    monkeypatch.setattr(image_downloads, "IMAGE_MAX_BYTES", MIB)
    sent = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"x" * (2 * MIB)
    download_wire.responses = [sent]

    with pytest.raises(ValueError, match="Generated image is larger than 1 MiB"):
        await generate(provider)

    # Then: the rest of the image was never taken off the wire
    stream = download_wire.streams[0]
    assert MIB < len(sent) - len(stream.response) <= MIB + 128 * KIB
    assert stream.closed


@pytest.mark.parametrize("declared", [False, True])
async def test_an_image_of_exactly_the_limit_is_returned_whole(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, declared: bool
) -> None:
    monkeypatch.setattr(image_downloads, "IMAGE_MAX_BYTES", MIB)
    image = b"x" * MIB
    undeclared = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + image
    download_wire.responses = [response_bytes(image) if declared else undeclared]

    assert await image_downloads.download_image("https://images.example/result.png") == image


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_a_redirect_body_is_never_read(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    # Given: httpx reads the body of every redirect it follows before the caller sees a response
    generation_api(monkeypatch, "https://images.example/result.png")
    redirect = response_bytes(b"x" * (2 * MIB), status=302, headers="Location: /next.png\r\n")
    download_wire.responses = [redirect, response_bytes()]
    closed_at_dial: list[list[bool]] = []

    def resolve(_host: str) -> tuple[str, ...]:
        closed_at_dial.append([stream.closed for stream in download_wire.streams])
        return ("8.8.8.8",)

    dns_answers(monkeypatch, resolve)

    assert await generate(provider) == b"image-bytes"

    # Then: only the read that brought the headers was made, and the connection was given up before the next one opened
    first, second = download_wire.streams
    assert len(redirect) - len(first.response) <= 64 * KIB
    assert closed_at_dial == [[], [True]]
    assert b"GET /next.png " in second.written
    for stream in (first, second):
        assert re.findall(rb"(?im)^accept-encoding: (.*)\r$", stream.written) == [b"identity"]


@pytest.mark.parametrize("status", [200, 500])
@pytest.mark.parametrize("provider", EVERY_PROVIDER)
async def test_a_provider_reply_over_the_limit_is_refused_while_it_streams(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, status: int
) -> None:
    reply = ExactStream(2 * MIB)
    monkeypatch.setattr(image_downloads, "PROVIDER_REPLY_MAX_BYTES", MIB)
    ordinary_api(monkeypatch, lambda _: httpx.Response(status, stream=reply))

    with pytest.raises(ValueError, match=re.escape(f"Image provider reply (HTTP {status}) is larger than 1 MiB")):
        await generate(provider)

    assert MIB < reply.consumed <= MIB + 64 * KIB


@pytest.mark.parametrize(("declared", "pulled"), [(2, MIB + 64 * KIB), (2 * MIB, 0)])
@pytest.mark.parametrize("provider", EVERY_PROVIDER)
async def test_a_declared_reply_size_refuses_early_but_never_admits(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, declared: int, pulled: int
) -> None:
    reply = ExactStream(2 * MIB)
    monkeypatch.setattr(image_downloads, "PROVIDER_REPLY_MAX_BYTES", MIB)
    ordinary_api(monkeypatch, lambda _: httpx.Response(200, headers={"content-length": str(declared)}, stream=reply))

    with pytest.raises(ValueError, match=re.escape("Image provider reply (HTTP 200) is larger than 1 MiB")):
        await generate(provider)

    assert reply.consumed == pulled


def test_a_reply_has_room_for_the_largest_image_as_base64() -> None:
    assert image_downloads.IMAGE_MAX_BYTES == TOOL_MATERIALIZE_MAX_FILE_BYTES
    assert image_downloads.PROVIDER_REPLY_MAX_BYTES == 16 * MIB
    assert len(base64.b64encode(bytes(image_downloads.IMAGE_MAX_BYTES))) < image_downloads.PROVIDER_REPLY_MAX_BYTES


def inline_reply(provider: Provider, image: bytes) -> bytes:
    """The JSON in which ``provider`` returns ``image`` as base64."""
    encoded = base64.b64encode(image).decode()
    if provider == "google":
        return json.dumps({"candidates": [{"content": {"parts": [{"inlineData": {"data": encoded}}]}}]}).encode()
    return json.dumps({"data": [{"b64_json": encoded}]}).encode()


@pytest.mark.parametrize("provider", EVERY_PROVIDER)
async def test_a_reply_is_asked_for_uncompressed_and_still_decoded_when_it_is_gzip(
    monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    # Given: a gateway that compresses whatever was asked for, and a tool that asks for Brotli itself
    requests: list[httpx.Request] = []
    wire = gzip.compress(inline_reply(provider, b"inline-image"))

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Chunked(slices(wire, 10)))

    ordinary_api(monkeypatch, answer)

    assert await generate(provider, '{"accept-encoding":"br","ACCEPT-ENCODING":"gzip"}') == b"inline-image"

    assert requests[0].headers.get_list("accept-encoding") == ["identity"]


@pytest.mark.parametrize("provider", EVERY_PROVIDER)
async def test_a_brotli_reply_is_refused_unread(monkeypatch: pytest.MonkeyPatch, provider: Provider) -> None:
    reply = ExactStream(MIB)
    ordinary_api(monkeypatch, lambda _: httpx.Response(200, headers={"content-encoding": "br"}, stream=reply))

    with pytest.raises(httpx.DecodingError, match="Unsupported attachment Content-Encoding: br"):
        await generate(provider)

    assert reply.consumed == 0


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(response_bytes(status=206), id="partial"),
        pytest.param(response_bytes(gzip.compress(b"image")[:-4], headers="Content-Encoding: gzip\r\n"), id="cut off"),
        pytest.param(response_bytes(gzip.compress(b"image") + b"!", headers="Content-Encoding: gzip\r\n"), id="more"),
    ],
)
async def test_a_generated_image_that_cannot_be_read_is_not_called_an_attachment(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: bytes
) -> None:
    generation_api(monkeypatch, "https://images.example/result.png")
    download_wire.responses = [answer]
    config = AsyncMock(return_value={"api_key": "generation-key", "base_url": "https://images.example"})
    monkeypatch.setattr(agent_tools, "_get_tool_config", config)

    said = await images._generate_image(uuid.uuid4(), tmp_path, {"prompt": "draw"}, "openai")

    assert said.startswith("❌ Image generation failed (openai): ")
    assert "attachment" not in said.lower()


LABELS: dict[Provider, str] = {
    "siliconflow": "SiliconFlow API error",
    "openai": "OpenAI API error",
    "grok": "Grok Imagine API error",
    "google": "Google Gemini API error",
    "custom": "Custom image API error",
}


@pytest.mark.parametrize(
    ("content_type", "body", "said"),
    [
        ("application/json", b'{"error":{"message":"out of credit"}}', "out of credit"),
        ("application/json", b'{"detail":"no message"}', '{"detail":"no message"}'),
        ("text/html; charset=iso-8859-1", "<p>überlastet</p>".encode("latin-1"), "<p>überlastet</p>"),
        ("text/html; charset=no-such-charset", "<p>überlastet</p>".encode(), "<p>überlastet</p>"),
        ("text/plain", b"cut \xff here", "cut \ufffd here"),
        ("text/plain", b"y" * 400, "y" * 300),
    ],
)
@pytest.mark.parametrize("provider", EVERY_PROVIDER)
async def test_an_error_reply_keeps_the_words_of_the_provider(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, content_type: str, body: bytes, said: str
) -> None:
    ordinary_api(
        monkeypatch, lambda _: httpx.Response(503, headers={"content-type": content_type}, stream=Chunked([body]))
    )

    with pytest.raises(ValueError, match=f"^{re.escape(f'{LABELS[provider]} (503): {said}')}$"):
        await generate(provider)


@pytest.mark.parametrize("provider", EVERY_PROVIDER)
async def test_a_refused_generation_logs_the_status_and_none_of_the_providers_words(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: Provider
) -> None:
    reply = httpx.Response(429, json={"error": {"message": "marker-42 is blocked"}})
    ordinary_api(monkeypatch, lambda _: reply)
    config = AsyncMock(return_value={"api_key": "key", "model": "model", "base_url": "https://api.x.ai/v1"})
    monkeypatch.setattr(agent_tools, "_get_tool_config", config)
    agent_id = uuid.uuid4()

    with captured_app_log() as log:
        said = await images._generate_image(agent_id, tmp_path, {"prompt": "draw"}, provider)

    assert said == f"❌ Image generation failed ({provider}): {LABELS[provider]} (429): marker-42 is blocked"
    status, failure = log
    assert "HTTP 429" in status
    assert f"({provider}) for agent {agent_id}: ValueError" in failure
    assert "marker-42" not in status + failure


@pytest.mark.parametrize(
    ("provider", "said"),
    [
        *((name, "Expecting value: line 1 column 1 (char 0)") for name in EVERY_PROVIDER if name != "custom"),
        ("custom", "Custom image API returned non-JSON response."),
    ],
)
async def test_a_successful_reply_that_is_no_json_keeps_its_error(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, said: str
) -> None:
    ordinary_api(monkeypatch, lambda _: httpx.Response(200, stream=Chunked([b"<html>hello</html>"])))

    with pytest.raises(ValueError, match=re.escape(said)):
        await generate(provider)
