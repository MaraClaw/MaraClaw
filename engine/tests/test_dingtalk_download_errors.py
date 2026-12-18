from typing import override

import httpcore
import httpx
import pytest

from app.core.logging import configure_logging, logger
from app.services.channels import dingtalk_media
from app.services.channels.media_limits import READ_CHUNK_BYTES, MediaBudget, MediaDeadlineError, MediaTooLargeError
from channel_media_fixtures import FakeClock, SlowStream, serve
from provider_download_fixtures import download_wire, response_bytes
from test_outbound_transport import RecordingBackend, RecordingStream

__all__ = ["download_wire"]


@pytest.mark.parametrize("failure", ["status_503", "read_timeout"])
async def test_stream_download_preserves_retry_signal_without_signed_urls_in_caller_logs(
    download_wire: RecordingBackend, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    signed = "signed-stream-download-canary"
    url = f"https://cdn.example/{signed}?signature={signed}"
    match failure:
        case "status_503":
            download_wire.responses = [response_bytes(status=503)]
            expected = httpx.HTTPStatusError
        case "read_timeout":

            class SlowStream(RecordingStream):
                @override
                async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                    raise httpcore.ReadTimeout(f"slow provider {signed}")

            monkeypatch.setattr("test_outbound_transport.RecordingStream", SlowStream)
            expected = httpx.ReadTimeout
        case _:
            raise AssertionError(failure)
    chunks: list[str] = []
    configure_logging(level="DEBUG", enqueue=False, sink=chunks.append)
    try:
        with pytest.raises(expected) as refused:
            await dingtalk_media._download_file(url, 32)
        logger.error("DingTalk callback failed: {}", refused.value)
        assert "DingTalk temporary download failed" in "".join(chunks)
        assert signed not in "".join(chunks)
        assert signed.encode() in download_wire.streams[0].written
        assert download_wire.streams[0].closed
    finally:
        configure_logging()


async def test_download_file_signals_oversize_and_permanent_failures_but_lets_a_5xx_propagate(monkeypatch):
    # Given: a provider that serves 503, 403 and an oversize body from three URLs
    def handler(request):
        if request.url.path == "/unavailable":
            return httpx.Response(503)
        if request.url.path == "/forbidden":
            return httpx.Response(403)
        return httpx.Response(200, content=b"x" * 16)

    serve(monkeypatch, handler)
    # When / Then: oversize has its own signal, a 5xx keeps its retry signal, an expired URL still reports None
    with pytest.raises(httpx.HTTPStatusError):
        await dingtalk_media._download_file("https://files.invalid/unavailable", 1024)
    assert await dingtalk_media._download_file("https://files.invalid/forbidden", 1024) is None
    with pytest.raises(MediaTooLargeError):
        await dingtalk_media._download_file("https://files.invalid/large", 8)
    assert await dingtalk_media._download_file("https://files.invalid/large", 16) == b"x" * 16


async def test_download_file_lets_a_timeout_propagate(monkeypatch):
    # Given
    def handler(request):
        raise httpx.ReadTimeout("slow provider", request=request)

    serve(monkeypatch, handler)
    # When / Then
    with pytest.raises(httpx.ReadTimeout):
        await dingtalk_media._download_file("https://files.invalid/slow", 1024)


async def test_media_download_url_lookup_lets_a_5xx_propagate_and_reports_a_refusal_as_none(monkeypatch):
    # Given: DingTalk answers the lookup with 503, then a 403 error body, then a download URL
    answers = iter(
        [
            httpx.Response(503, text="<html>bad gateway</html>"),
            httpx.Response(403, json={"code": "Forbidden.AccessDenied"}),
            httpx.Response(200, json={"downloadUrl": "https://files.invalid/f"}),
        ]
    )
    serve(monkeypatch, lambda _: next(answers))
    # When / Then
    with pytest.raises(httpx.HTTPStatusError):
        await dingtalk_media._get_media_download_url("token", "code", "robot")
    assert await dingtalk_media._get_media_download_url("token", "code", "robot") is None
    assert await dingtalk_media._get_media_download_url("token", "code", "robot") == "https://files.invalid/f"


async def test_download_file_stops_reading_once_the_budget_deadline_has_passed(monkeypatch):
    # Given: a body that takes one clock second per chunk, and an event budget that expires at second three
    clock = FakeClock()
    stream = SlowStream(clock, total=10 * READ_CHUNK_BYTES, step=1.0)
    serve(monkeypatch, lambda request: httpx.Response(200, stream=stream))
    budget = MediaBudget(deadline=3.0, clock=clock)
    # When / Then: the read is abandoned at the deadline instead of draining the body
    with pytest.raises(MediaDeadlineError):
        await dingtalk_media._download_file("https://files.invalid/slow", 100 * READ_CHUNK_BYTES, budget)
    assert stream.consumed < 10 * READ_CHUNK_BYTES
