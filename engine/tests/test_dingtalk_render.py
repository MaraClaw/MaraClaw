import pytest
from tests.channel_media_fixtures import set_attachment_limit

from app.records.dingtalk_intake import DingTalkDescriptor, DingTalkItem, MissingMedia, SkippedMedia, StoredMedia
from app.services.channels.dingtalk_render import plan, render
from app.services.channels.media_limits import skipped_attachments_note, too_large_note

URI = "data:image/jpeg;base64,AAAA"


def stored(ordinal: int, name: str) -> StoredMedia:
    return StoredMedia(ordinal=ordinal, read=4, path=f"workspace/uploads/{name}", name=name)


def test_a_stored_picture_renders_its_image_and_saved_path():
    descriptor = DingTalkDescriptor(msgtype="picture", code="c")
    rendered = render(descriptor, (stored(0, "p.jpg"),), {0: URI}, 0)
    assert rendered.images == [URI]
    assert rendered.paths == ["workspace/uploads/p.jpg"]
    assert f"[image_data:{URI}]" in rendered.user_text


@pytest.mark.parametrize(
    "outcome", [SkippedMedia(ordinal=0, read=9, note=too_large_note("p.jpg", 5)), MissingMedia(ordinal=0, read=0)]
)
def test_a_picture_that_was_not_kept_renders_no_image_and_no_path(outcome: SkippedMedia | MissingMedia):
    rendered = render(DingTalkDescriptor(msgtype="picture", code="c"), (outcome,), {}, 0)
    assert (rendered.images, rendered.paths) == (None, None)
    assert rendered.user_text
    assert "[image_data:" not in rendered.user_text


def test_a_message_with_nothing_to_fetch_renders_without_any_slot():
    for descriptor in (
        DingTalkDescriptor(msgtype="picture"),
        DingTalkDescriptor(msgtype="audio", recognition="hello", code="c"),
        DingTalkDescriptor(msgtype="interactiveCard"),
    ):
        assert plan(descriptor) == ((), 0)
        rendered = render(descriptor, (), {}, 0)
        assert (rendered.images, rendered.paths) == (None, None)
    assert "hello" in render(DingTalkDescriptor(msgtype="audio", recognition="hello"), (), {}, 0).user_text
    assert "interactiveCard" in render(DingTalkDescriptor(msgtype="interactiveCard"), (), {}, 0).user_text


@pytest.mark.parametrize(
    ("descriptor", "suffix"),
    [
        (DingTalkDescriptor(msgtype="picture", code="c"), ".jpg"),
        (DingTalkDescriptor(msgtype="audio", code="c"), ".amr"),
        (DingTalkDescriptor(msgtype="video", code="c"), ".mp4"),
        (DingTalkDescriptor(msgtype="file", code="c", file_name="report.docx"), "_report.docx"),
    ],
)
def test_each_kind_plans_one_slot_with_its_own_stored_name(descriptor: DingTalkDescriptor, suffix: str):
    slots, skipped = plan(descriptor)
    assert [(slot.ordinal, slot.code) for slot in slots] == [(0, "c")]
    assert skipped == 0
    assert slots[0].filename.startswith("dingtalk_")
    assert slots[0].filename.endswith(suffix)


def test_a_file_notes_its_original_name_and_a_media_file_the_name_it_was_stored_under():
    (file_slot,), _ = plan(DingTalkDescriptor(msgtype="file", code="c", file_name="report.docx"))
    (audio_slot,), _ = plan(DingTalkDescriptor(msgtype="audio", code="c"))
    assert file_slot.label == "report.docx"
    assert audio_slot.label == audio_slot.filename


def test_a_stored_file_renders_its_marker_and_saved_path_and_a_skipped_one_only_its_note():
    descriptor = DingTalkDescriptor(msgtype="file", code="c", file_name="report.docx")
    rendered = render(descriptor, (stored(0, "dingtalk_ab_report.docx"),), {}, 0)
    assert (rendered.user_text, rendered.images, rendered.paths) == (
        "[file:report.docx]",
        None,
        ["workspace/uploads/dingtalk_ab_report.docx"],
    )
    note = too_large_note("report.docx", 5)
    skipped = render(descriptor, (SkippedMedia(ordinal=0, read=9, note=note),), {}, 0)
    assert (skipped.user_text, skipped.images, skipped.paths) == (note, None, None)


def test_rich_text_keeps_its_text_between_images_and_notes_what_the_limit_skipped(monkeypatch):
    # Given: text around three images and a limit of two
    set_attachment_limit(monkeypatch, 2)
    descriptor = DingTalkDescriptor(
        msgtype="richText",
        items=(
            DingTalkItem(text="first"),
            DingTalkItem(code="a"),
            DingTalkItem(text="second"),
            DingTalkItem(code="b"),
            DingTalkItem(code="c"),
            DingTalkItem(text="question"),
        ),
    )
    slots, skipped = plan(descriptor)
    assert ([(slot.ordinal, slot.code) for slot in slots], skipped) == ([(0, "a"), (1, "b")], 1)
    # When: the first image was stored and the second was missing
    rendered = render(descriptor, (stored(0, "a.jpg"), MissingMedia(ordinal=1, read=0)), {0: URI}, skipped)
    # Then: the text keeps its order, only the stored image has a path, and the limit note closes the message
    assert rendered.user_text.splitlines() == [
        "first",
        f"[image_data:{URI}]",
        "second",
        "question",
        skipped_attachments_note(1),
    ]
    assert (rendered.images, rendered.paths) == ([URI], ["workspace/uploads/a.jpg"])


def test_rich_text_without_any_part_renders_a_fallback_line():
    rendered = render(DingTalkDescriptor(msgtype="richText"), (), {}, 0)
    assert rendered.user_text
    assert (rendered.images, rendered.paths) == (None, None)
