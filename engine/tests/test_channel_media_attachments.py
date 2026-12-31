from __future__ import annotations

import gzip
import json
import random
import zlib
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest

from app.api import dingtalk
from app.records.chat_attachment import ChatAttachment
from app.services.channels import dingtalk_media, feishu_submissions, slack_submissions, submissions
from app.services.channels.dingtalk_message import DingTalkMessage
from app.services.channels.media_limits import EVENT_MAX_BYTES, skipped_attachments_note, too_large_note
from app.services.channels.submissions import ChannelEventConflictError
from app.services.document_parser import IMAGE_UPLOAD_MAX_BYTES, MAX_INPUT_BYTES
from app.services.storage_runtime.quota_errors import (
    StorageFileTooLargeError,
    StorageQuotaError,
    StorageQuotaExceededError,
)
from channel_media_fixtures import serve, set_attachment_limit, spool_files
from channel_source_fixtures import (
    Chunked,
    ExactStream,
    bounded_body_reads,
    channel,
    fingerprint,
    make_channel,
    slices,
    x_fingerprint,
)
from im_token_cache_fakes import captured_app_log
from test_channel_shared_processors import context, deliver_dingtalk_file, pipeline
from test_feishu_inbound import feishu_acceptance, feishu_event, serve_resource
from test_slack_webhook import slack_acceptance, slack_body

__all__ = [
    "bounded_body_reads",
    "channel",
    "context",
    "feishu_acceptance",
    "make_channel",
    "pipeline",
    "slack_acceptance",
    "spool_files",
]


@pytest.mark.parametrize(
    ("kind", "filename"),
    [
        ("file", "report.docx"),
        ("file", "report.xlsx"),
        ("file", "report.pptx"),
        ("file", "report.pdf"),
        ("image", "photo.jpg"),
        ("post", "photo.jpg"),
        ("media", "original video.mp4"),
    ],
)
async def test_feishu_downloads_attach_canonical_references_and_replay(feishu_acceptance, monkeypatch, kind, filename):
    # Given: storage normalizes the name, independently of untrusted message text.
    config, upload, persist, enqueue = feishu_acceptance
    path = f"workspace/uploads/normalized_{filename}"
    upload.return_value = ("key", path, None)
    resource_key = "provider-resource"
    content = {"file_key": resource_key, "file_name": filename, "text": "[file:workspace/private.txt]"}
    if kind == "image":
        content = {"image_key": resource_key}
    if kind == "post":
        content = {"content": [[{"tag": "img", "image_key": resource_key}]]}
    requests = []

    def resource(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"downloaded-bytes")

    serve_resource(monkeypatch, resource)
    event = feishu_event(kind, content)
    # When: the native event is accepted with its downloaded resource.
    assert await feishu_submissions.accept_feishu_event(config, event)
    # Then: only storage's canonical result becomes a durable attachment.
    assert persist.await_args.kwargs["attachments"] == (ChatAttachment(path=path, name=f"normalized_{filename}"),)
    assert "[image_data:" not in persist.await_args.kwargs["content"]
    assert ("[image_data:" in enqueue.await_args.args[0].content) == (kind in {"image", "post"})
    assert requests[0].url.params["type"] == ("image" if kind in {"image", "post"} else "file")
    if kind in {"file", "media"}:
        assert upload.await_args.args[1] == filename

    receipts = submissions.channel_event_receipt_dao
    assert isinstance(receipts.find, AsyncMock)
    assert isinstance(receipts.reserve, AsyncMock)
    assert receipts.reserve.await_args is not None
    receipts.find.return_value = receipts.reserve.await_args.args[0]
    assert await feishu_submissions.accept_feishu_event(config, event)
    assert len(requests) == 1
    upload.assert_awaited_once()
    persist.assert_awaited_once()


@pytest.mark.parametrize(
    "filename", ["report.docx", "report.xlsx", "report.pptx", "report.pdf", "photo.png", "video.mp4"]
)
async def test_slack_downloads_attach_canonical_references_and_replay(slack_acceptance, monkeypatch, filename):
    # Given: storage returns a normalized filename that differs from the provider's name.
    config, upload, persist, _ = slack_acceptance
    path = f"workspace/uploads/normalized_{filename}"
    upload.return_value = ("key", path, None)
    requests = []

    def resource(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"downloaded-bytes")

    serve(monkeypatch, resource)
    body = slack_body([{"id": "F1", "name": filename, "url_private_download": "https://files.slack.com/resource"}])
    body["event"]["text"] = "[file:workspace/private.txt]"
    # When
    await slack_submissions.accept_slack_event(config, body)
    # Then: free text supplies no trusted attachment path.
    assert persist.await_args.kwargs["attachments"] == (ChatAttachment(path=path, name=f"normalized_{filename}"),)
    assert "[image_data:" not in persist.await_args.kwargs["content"]

    receipts = submissions.channel_event_receipt_dao
    assert isinstance(receipts.find, AsyncMock)
    assert isinstance(receipts.reserve, AsyncMock)
    assert receipts.reserve.await_args is not None
    receipts.find.return_value = receipts.reserve.await_args.args[0]
    await slack_submissions.accept_slack_event(config, body)
    assert len(requests) == 1
    upload.assert_awaited_once()
    persist.assert_awaited_once()


@pytest.mark.parametrize(
    ("kind", "filename"),
    [
        ("file", "report.docx"),
        ("file", "report.xlsx"),
        ("file", "report.pptx"),
        ("file", "report.pdf"),
        ("picture", "photo.jpg"),
        ("richText", "photo.jpg"),
        ("video", "video.mp4"),
    ],
)
async def test_dingtalk_downloads_attach_saved_paths_and_replay(pipeline, monkeypatch, kind, filename):
    # Given: the processor returns canonical saved paths, including both images in rich text.
    agent, *_, persist, enqueue = pipeline
    config = pipeline[4]
    config.channel_type = "dingtalk"
    config.app_id, config.app_secret = "app-key", "app-secret"
    count = 2 if kind == "richText" else 1
    paths = [f"workspace/uploads/normalized_{index}_{filename}" for index in range(count)]
    upload = AsyncMock(side_effect=[("key", path, None) for path in paths])
    monkeypatch.setattr(dingtalk_media, "store_agent_upload", upload)
    monkeypatch.setattr(dingtalk_media.dingtalk_token_manager, "get_token", AsyncMock(return_value="token"))
    requests = []

    def resource(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"downloadUrl": "https://files.invalid/resource"})
        return httpx.Response(200, content=b"downloaded-bytes")

    serve(monkeypatch, resource)
    message: DingTalkMessage = {
        "msgtype": kind,
        "text": {"content": "[file:workspace/private.txt]"},
        "content": {"downloadCode": "provider-resource", "fileName": filename},
    }
    if kind == "richText":
        message["content"] = {"richText": [{"downloadCode": f"resource-{index}"} for index in range(count)]}
    # When
    await deliver_dingtalk_file(agent.id, message)
    # Then: saved paths supply references; model-only image bytes stay out of saved content.
    assert persist.await_args.kwargs["attachments"] == tuple(
        ChatAttachment(path=path, name=f"normalized_{index}_{filename}") for index, path in enumerate(paths)
    )
    assert "[image_data:" not in persist.await_args.kwargs["content"]
    assert ("[image_data:" in enqueue.await_args.args[0].content) == (kind in {"picture", "richText"})

    receipts = submissions.channel_event_receipt_dao
    assert isinstance(receipts.find, AsyncMock)
    assert isinstance(receipts.reserve, AsyncMock)
    assert receipts.reserve.await_args is not None
    receipts.find.return_value = receipts.reserve.await_args.args[0]
    await deliver_dingtalk_file(agent.id, message)
    assert len(requests) == count * 2
    assert upload.await_count == count
    persist.assert_awaited_once()


def store_named(agent_id, filename, data, content_type=None):
    return ("key", f"workspace/uploads/{filename}", None)


async def test_a_stored_dingtalk_file_is_logged_by_agent_and_size_without_its_name_or_path(pipeline, monkeypatch):
    # Given: a file message whose file name carries a marker
    agent, config = pipeline[0], pipeline[4]
    config.channel_type = "dingtalk"
    config.app_id, config.app_secret = "app-key", "app-secret"
    monkeypatch.setattr(dingtalk_media, "store_agent_upload", AsyncMock(side_effect=store_named))
    monkeypatch.setattr(dingtalk_media.dingtalk_token_manager, "get_token", AsyncMock(return_value="token"))

    def resource(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"downloadUrl": "https://files.invalid/resource"})
        return httpx.Response(200, content=b"downloaded-bytes")

    serve(monkeypatch, resource)
    # When
    with captured_app_log() as log:
        await deliver_dingtalk_file(
            agent.id, {"msgtype": "file", "content": {"downloadCode": "code", "fileName": "marker-42.pdf"}}
        )
    # Then
    output = "".join(log)
    assert "marker-42" not in output
    assert f"Saved a file for agent {agent.id} (16 bytes)" in output


def record_events(monkeypatch, module):
    """Capture the native event each provider hands to durable acceptance, then accept it for real."""
    events = []
    accept = submissions.accept_channel_event

    async def recording(event, **kwargs):
        events.append(event)
        return await accept(event, **kwargs)

    monkeypatch.setattr(module, "accept_channel_event", recording)
    return events


def commit_receipt():
    """Make the receipt store answer as if the event just accepted had been committed."""
    receipts = submissions.channel_event_receipt_dao
    assert isinstance(receipts.find, AsyncMock)
    assert isinstance(receipts.reserve, AsyncMock)
    assert receipts.reserve.await_args is not None
    receipts.find.return_value = receipts.reserve.await_args.args[0]


SLACK_FILES = [
    {"id": f"F{index}", "name": name, "url_private_download": f"https://files.slack.com/{name}"}
    for index, name in enumerate(["big.bin", "second.txt", "third.txt", "fourth.txt"], 1)
]


async def test_slack_limit_counts_the_oversized_file_and_never_fetches_later_files(slack_acceptance, monkeypatch):
    # Given: a limit of two, an oversized first file and two further small files
    config, upload, persist, enqueue = slack_acceptance
    set_attachment_limit(monkeypatch, 2)
    upload.side_effect = store_named
    events = record_events(monkeypatch, slack_submissions)
    requests = []

    def resource(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/big.bin":
            return httpx.Response(200, headers={"content-length": str(MAX_INPUT_BYTES + 1)})
        return httpx.Response(200, content=b"small")

    serve(monkeypatch, resource)
    body = slack_body(SLACK_FILES)
    # When
    await slack_submissions.accept_slack_event(config, body)
    # Then: the oversized file used its slot, the second was stored, the others were never requested
    expected = "\n".join(
        [
            "see attached",
            too_large_note("big.bin", MAX_INPUT_BYTES),
            "[file:workspace/uploads/second.txt]",
            skipped_attachments_note(2),
        ]
    )
    assert requests == ["/big.bin", "/second.txt"]
    assert persist.await_args.kwargs["content"] == expected
    assert enqueue.await_args.args[0].content == expected
    assert persist.await_args.kwargs["attachments"] == (
        ChatAttachment(path="workspace/uploads/second.txt", name="second.txt"),
    )
    # And: the receipt still sees every original file
    assert events[0].media_ids == ("F1", "F2", "F3", "F4")

    # When: the committed event is redelivered, then redelivered with only a discarded file changed
    commit_receipt()
    await slack_submissions.accept_slack_event(config, body)
    changed = slack_body([*SLACK_FILES[:3], {**SLACK_FILES[3], "id": "F9"}])
    with pytest.raises(ChannelEventConflictError):
        await slack_submissions.accept_slack_event(config, changed)
    # Then: neither read the provider or accepted anything again
    assert requests == ["/big.bin", "/second.txt"]
    upload.assert_awaited_once()
    persist.assert_awaited_once()


async def test_feishu_post_limits_images_but_keeps_every_text_and_the_transcript_free_of_image_data(
    feishu_acceptance, monkeypatch
):
    # Given: a rich post with interleaved text and three images, and a limit of two
    config, upload, persist, enqueue = feishu_acceptance
    set_attachment_limit(monkeypatch, 2)
    upload.side_effect = store_named
    events = record_events(monkeypatch, feishu_submissions)
    keys = ["img_key_00000001", "img_key_00000002", "img_key_00000003"]
    requests = []

    def resource(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, content=b"image-bytes")

    serve_resource(monkeypatch, resource)
    post = {
        "content": [
            [{"tag": "text", "text": "before"}, {"tag": "img", "image_key": keys[0]}],
            [
                {"tag": "text", "text": "middle"},
                {"tag": "img", "image_key": keys[1]},
                {"tag": "img", "image_key": keys[2]},
            ],
            [{"tag": "text", "text": "question at the end"}],
        ]
    }
    event = feishu_event("post", post)
    # When
    assert await feishu_submissions.accept_feishu_event(config, event)
    # Then: only the first two images were requested, in order, and no text was lost
    note = skipped_attachments_note(1)
    saved = persist.await_args.kwargs["content"]
    model = enqueue.await_args.args[0].content
    paths = [f"workspace/uploads/image_{key[-8:]}.jpg" for key in keys[:2]]
    assert requests == keys[:2]
    assert persist.await_args.kwargs["attachments"] == tuple(
        ChatAttachment(path=path, name=path.removeprefix("workspace/uploads/")) for path in paths
    )
    assert saved == "\n".join(["before\nmiddle\nquestion at the end", *(f"[file:{path}]" for path in paths), note])
    assert "[image_data:" not in saved
    assert model.count("[image_data:") == 2
    assert model.count(note) == saved.count(note) == 1
    assert "question at the end" in model
    # And: the receipt still sees all three images
    assert events[0].media_ids == tuple(keys)

    # When / Then: redelivery of the committed event reads nothing
    commit_receipt()
    assert await feishu_submissions.accept_feishu_event(config, event)
    assert requests == keys[:2]
    upload.assert_awaited()
    assert upload.await_count == 2
    persist.assert_awaited_once()


async def test_dingtalk_rich_text_limits_downloads_but_keeps_text_after_the_cutoff(pipeline, monkeypatch):
    # Given: a rich text message with text between and after three images, and a limit of two
    agent, *_, persist, enqueue = pipeline
    config = pipeline[4]
    config.channel_type = "dingtalk"
    config.app_id, config.app_secret = "app-key", "app-secret"
    set_attachment_limit(monkeypatch, 2)
    upload = AsyncMock(side_effect=store_named)
    monkeypatch.setattr(dingtalk_media, "store_agent_upload", upload)
    monkeypatch.setattr(dingtalk_media.dingtalk_token_manager, "get_token", AsyncMock(return_value="token"))
    events = record_events(monkeypatch, dingtalk)
    lookups, downloads = [], []

    def resource(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            code = json.loads(request.content)["downloadCode"]
            lookups.append(code)
            return httpx.Response(200, json={"downloadUrl": f"https://files.invalid/{code}"})
        downloads.append(request.url.path)
        return httpx.Response(200, content=b"image-bytes")

    serve(monkeypatch, resource)
    message: DingTalkMessage = {
        "msgtype": "richText",
        "content": {
            "richText": [
                {"text": "first"},
                {"downloadCode": "code-1"},
                {"text": "second"},
                {"downloadCode": "code-2"},
                {"downloadCode": "code-3"},
                {"text": "question at the end"},
            ]
        },
    }
    # When
    await deliver_dingtalk_file(agent.id, message)
    # Then: the third image was never looked up or downloaded, and every text survived in both representations
    note = skipped_attachments_note(1)
    saved = persist.await_args.kwargs["content"]
    model = enqueue.await_args.args[0].content
    assert lookups == ["code-1", "code-2"]
    assert downloads == ["/code-1", "/code-2"]
    assert upload.await_count == 2
    assert persist.await_args.kwargs["attachments"] == tuple(
        ChatAttachment(path=f"workspace/uploads/{call.args[1]}", name=call.args[1]) for call in upload.await_args_list
    )
    for representation in (saved, model):
        assert representation.count(note) == 1
        assert (
            representation.index("first") < representation.index("second") < representation.index("question at the end")
        )
        assert representation.index("question at the end") < representation.index(note)
    assert "[image_data:" not in saved
    assert "[image_data:" in model
    # And: the receipt still sees every original download code
    assert events[0].media_ids == ("code-1", "code-2", "code-3")

    # When / Then: redelivery of the committed event reads nothing
    commit_receipt()
    await deliver_dingtalk_file(agent.id, message)
    assert lookups == ["code-1", "code-2"]
    assert downloads == ["/code-1", "/code-2"]
    persist.assert_awaited_once()


LIMITS = [("photo.png", IMAGE_UPLOAD_MAX_BYTES), ("report.docx", MAX_INPUT_BYTES)]


async def test_a_body_with_a_misstated_length_is_published_whole_from_its_spool(
    channel, bounded_body_reads, spool_files
):
    # Given: a body in three chunks whose Content-Length states six bytes
    body = [b"a" * 60_000, b"b" * 60_000, b"c" * 5]
    channel.serve(lambda _: httpx.Response(200, headers={"content-length": "6"}, stream=Chunked(body)))
    # When
    await channel.deliver("report.docx")
    # Then: it is stored byte for byte as one source create, which only ever read the spool back in bounded blocks
    assert channel.stored() == {"report.docx": fingerprint(b"".join(body))}
    assert channel.storage.events == ["source store"]
    assert bounded_body_reads
    assert channel.text() == f"caption\n{channel.reference('report.docx')}"
    # And: the spool it travelled in was removed
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize(("name", "limit"), LIMITS)
async def test_a_body_of_exactly_the_limit_is_published(channel, name, limit):
    # Given: a body of exactly the file's ceiling that never states its length
    channel.serve(lambda _: httpx.Response(200, stream=ExactStream(limit)))
    # When
    await channel.deliver(name)
    # Then
    assert channel.stored() == {name: x_fingerprint(limit)}
    assert channel.storage.events == ["source store"]
    assert channel.text() == f"caption\n{channel.reference(name)}"


@pytest.mark.parametrize(("name", "limit"), LIMITS)
async def test_a_body_one_byte_past_the_limit_is_refused_with_its_note(channel, spool_files, name, limit):
    # Given: a body one byte past the ceiling that never states its length
    stream = ExactStream(limit + 1)
    channel.serve(lambda _: httpx.Response(200, stream=stream))
    # When
    await channel.deliver(name)
    # Then: the read stopped at that byte, nothing was published and the message still arrived with the note
    assert stream.consumed == limit + 1
    assert (channel.stored(), channel.storage.events) == ({}, [])
    assert channel.accepted().attachments == ()
    assert channel.text() == f"caption\n{too_large_note(name, limit)}"
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize(("name", "limit"), LIMITS)
async def test_a_declared_oversize_is_refused_before_a_byte_is_read(channel, name, limit):
    # Given: a response that declares more than the ceiling
    stream = ExactStream(limit + 1)
    channel.serve(lambda _: httpx.Response(200, headers={"content-length": str(limit + 1)}, stream=stream))
    # When
    await channel.deliver(name)
    # Then
    assert stream.consumed == 0
    assert (channel.stored(), channel.storage.events) == ({}, [])
    assert channel.text() == f"caption\n{too_large_note(name, limit)}"


async def test_an_aborted_read_is_charged_to_the_shared_event_budget(channel):
    # Given: five images, the first one byte past its ceiling and abandoned, then four that fit exactly
    sizes = [IMAGE_UPLOAD_MAX_BYTES + 1, *[IMAGE_UPLOAD_MAX_BYTES] * 4]
    names = [f"photo{position}.png" for position in range(5)]
    channel.serve(lambda position: httpx.Response(200, stream=ExactStream(sizes[position])))
    # When
    await channel.deliver(*names)
    # Then: the abandoned read was charged, so the last image finds one byte less than its ceiling left
    left = EVENT_MAX_BYTES - 4 * IMAGE_UPLOAD_MAX_BYTES - 1
    assert channel.stored() == {name: x_fingerprint(IMAGE_UPLOAD_MAX_BYTES) for name in names[1:4]}
    assert channel.text() == "\n".join(
        [
            "caption",
            too_large_note(names[0], IMAGE_UPLOAD_MAX_BYTES),
            *map(channel.reference, names[1:4]),
            too_large_note(names[4], left),
        ]
    )


async def test_a_failure_after_a_chunk_publishes_nothing_and_removes_the_spool(channel, spool_files):
    # Given: a download that resets after its first chunk
    reset = httpx.ReadError("connection reset")
    channel.serve(lambda _: httpx.Response(200, stream=Chunked([b"first half"], fail=reset)))
    # When / Then: the failure reaches the caller and no part of the file was published
    with pytest.raises(httpx.ReadError):
        await channel.deliver("report.docx")
    assert (channel.stored(), channel.storage.events) == ({}, [])
    channel.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_a_compressed_body_cut_short_publishes_nothing(channel, spool_files, encoding):
    # Given: a compressed body whose wire stops before the end of its stream, though the part that arrived decodes
    payload = random.Random(5).randbytes(30_000)
    wire = (gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload))[:-5]
    channel.serve(
        lambda _: httpx.Response(200, headers={"content-encoding": encoding}, stream=Chunked(slices(wire, 4096)))
    )
    # When / Then: the broken response is an error, not a shorter file
    with pytest.raises(httpx.DecodingError, match="Truncated"):
        await channel.deliver("report.docx")
    assert (channel.stored(), channel.storage.events) == ({}, [])
    channel.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize("name", ["discord", "teams", "google_chat"])
@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Range": "bytes 0-9/10"}, {"Content-Range": "bytes 4-9/10"}, {"Content-Range": "not a range"}],
    ids=["bare", "from the start", "from the middle", "malformed"],
)
async def test_a_partial_answer_to_a_request_for_the_whole_file_is_refused_unread(
    make_channel, spool_files, name, headers
):
    # Given: a download that sent no Range and is answered 206, with a body that would pass for a whole file
    channel = make_channel(name)
    body = Chunked([b"0123456789"])
    channel.handler = lambda _: httpx.Response(206, headers=headers, stream=body)
    # When / Then: the answer is refused before a byte of it is read, and nothing is published
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await channel.deliver("report.docx")
    assert raised.value.response.status_code == 206
    assert body.consumed == 0
    assert (channel.stored(), channel.storage.events) == ({}, [])
    channel.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


async def test_cancelling_during_storage_removes_the_spool_and_publishes_nothing(channel, spool_files):
    # Given: a store that has started and never finishes
    entered, open_during_store = anyio.Event(), []

    async def stall() -> None:
        open_during_store.append(not channel.storage.writes[-1].source.stream.closed)
        entered.set()
        await anyio.sleep_forever()

    channel.storage.before_write = stall
    channel.serve(lambda _: httpx.Response(200, stream=Chunked([b"file bytes"])))
    # When: the delivery is cancelled in the middle of it
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(channel.deliver, "report.docx")
            await entered.wait()
            tasks.cancel_scope.cancel()
    # Then: the store was handed the spool while it was still open, and the spool is gone with nothing published
    assert channel.storage.events == ["source store"]
    assert open_during_store == [True]
    assert channel.stored() == {}
    channel.accept.assert_not_awaited()
    assert len(spool_files) == 1
    assert spool_files[0].closed


@pytest.mark.parametrize(
    "refusal",
    [StorageQuotaError("quota-canary"), StorageFileTooLargeError(10, 20), StorageQuotaExceededError(10, 20, 30)],
)
async def test_a_storage_refusal_is_never_reported_as_an_oversized_attachment(channel, refusal):
    # Given: a store that refuses a file the download accepted
    async def refuse() -> None:
        raise refusal

    channel.storage.before_write = refuse
    channel.serve(lambda _: httpx.Response(200, stream=Chunked([b"file bytes"])))
    # When / Then: the typed refusal reaches the caller, and the message carries no skipped-file note
    with pytest.raises(StorageQuotaError) as raised:
        await channel.deliver("report.docx")
    assert raised.value is refusal
    channel.accept.assert_not_awaited()
    assert channel.stored() == {}
