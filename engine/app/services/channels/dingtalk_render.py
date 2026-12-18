"""What a DingTalk media message becomes: the files it fetches, and the turn text, images and saved paths it renders to.

Pure: nothing here touches the network, the database or the clock. ``plan`` is the one place that decides which files a
message fetches, so it fixes the ordinals a row's confirmed outcomes are keyed by; ``render`` tells the message from those
outcomes with the wording the stream has always used.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from uuid import uuid4

from app.records.dingtalk_intake import ConfirmedMedia, DingTalkDescriptor, SkippedMedia, StoredMedia
from app.services.channels.media_limits import limit_attachments, skipped_attachments_note

_UNKNOWN_FILE = "unknown_file"


@dataclass(frozen=True, slots=True)
class Slot:
    """One file to fetch: its place in the message, the name it is stored under and the name a note calls it."""

    ordinal: int
    code: str
    filename: str
    label: str
    image: bool


@dataclass(frozen=True, slots=True)
class Rendered:
    """The turn: the text, the images (data URIs) and the saved workspace paths, ``None`` when there are none."""

    user_text: str
    images: list[str] | None
    paths: list[str] | None


def _slot(ordinal: int, code: str, filename: str, *, label: str | None = None, image: bool = False) -> Slot:
    return Slot(ordinal, code, filename, filename if label is None else label, image)


def _nonce() -> str:
    return uuid4().hex[:8]


def _file_name(descriptor: DingTalkDescriptor) -> str:
    return _UNKNOWN_FILE if descriptor.file_name is None else descriptor.file_name


def plan(descriptor: DingTalkDescriptor) -> tuple[tuple[Slot, ...], int]:
    """The files the message fetches, in provider order, and how many the attachment limit leaves out."""
    code = descriptor.code
    match descriptor.msgtype:
        case "picture" if code:
            return (_slot(0, code, f"dingtalk_img_{_nonce()}.jpg", image=True),), 0
        case "richText":
            fetched, skipped = limit_attachments([item for item in descriptor.items if item.text is None and item.code])
            slots = tuple(
                _slot(ordinal, item.code, f"dingtalk_richimg_{_nonce()}.jpg", image=True)
                for ordinal, item in enumerate(fetched)
            )
            return slots, skipped
        case "audio" if code and not descriptor.recognition:
            return (_slot(0, code, f"dingtalk_audio_{_nonce()}.amr"),), 0
        case "video" if code:
            return (_slot(0, code, f"dingtalk_video_{_nonce()}.mp4"),), 0
        case "file" if code:
            original = _file_name(descriptor)
            return (_slot(0, code, f"dingtalk_{_nonce()}_{original}", label=original),), 0
        case _:
            return (), 0


def render(
    descriptor: DingTalkDescriptor, outcomes: Sequence[ConfirmedMedia], images: Mapping[int, str], skipped: int
) -> Rendered:
    """Tell the message from its files' outcomes, in slot order; ``images`` maps a stored image's ordinal to its data URI."""
    outcome = outcomes[0] if outcomes else None
    duration = "unknown" if descriptor.duration is None else descriptor.duration
    match descriptor.msgtype:
        case "picture":
            return _picture(outcome, images)
        case "richText":
            return _rich_text(descriptor, outcomes, images, skipped)
        case "audio":
            if descriptor.recognition:
                return Rendered(f"[Voice message] {descriptor.recognition}", None, None)
            return _single(
                outcome,
                "[User sent a voice message, but it could not be processed]",
                lambda stored: f"[User sent a voice message, duration {duration}ms, saved to {stored.name}]",
            )
        case "video":
            return _single(
                outcome,
                "[User sent a video, but it could not be downloaded]",
                lambda stored: f"[User sent a video, duration {duration}ms, saved to {stored.name}]",
            )
        case "file":
            original = _file_name(descriptor)
            return _single(
                outcome, f"[User sent file {original}, but it could not be downloaded]", lambda _: f"[file:{original}]"
            )
        case msgtype:
            return Rendered(f"[User sent a {msgtype} message, which is not yet supported]", None, None)


def _single(outcome: ConfirmedMedia | None, absent: str, told: Callable[[StoredMedia], str]) -> Rendered:
    """A message with one file: its saved path when stored, only the note when skipped, else the fallback."""
    match outcome:
        case StoredMedia():
            return Rendered(told(outcome), None, [outcome.path])
        case SkippedMedia():
            return Rendered(outcome.note, None, None)
        case _:
            return Rendered(absent, None, None)


def _picture(outcome: ConfirmedMedia | None, images: Mapping[int, str]) -> Rendered:
    match outcome:
        case None:
            return Rendered("[User sent an image, but it could not be downloaded]", None, None)
        case SkippedMedia():
            return Rendered(outcome.note, None, None)
        case StoredMedia():
            uri = images[outcome.ordinal]
            return Rendered(f"[User sent an image]\n[image_data:{uri}]", [uri], [outcome.path])
        case _:
            return Rendered("[User sent an image, but download failed]", None, None)


def _rich_text(
    descriptor: DingTalkDescriptor, outcomes: Sequence[ConfirmedMedia], images: Mapping[int, str], skipped: int
) -> Rendered:
    by_ordinal = {outcome.ordinal: outcome for outcome in outcomes}
    parts: list[str] = []
    uris: list[str] = []
    paths: list[str] = []
    ordinal = 0
    for item in descriptor.items:
        if item.text is not None:
            parts.append(item.text)
        elif item.code and ordinal < len(by_ordinal):
            # Eligible parts take their slots in provider order; the ones past the limit have no outcome and are dropped.
            outcome = by_ordinal[ordinal]
            ordinal += 1
            match outcome:
                case StoredMedia():
                    uri = images[outcome.ordinal]
                    parts.append(f"[image_data:{uri}]")
                    uris.append(uri)
                    paths.append(outcome.path)
                case SkippedMedia():
                    parts.append(outcome.note)
                case _:
                    pass
    if skipped:
        parts.append(skipped_attachments_note(skipped))
    return Rendered("\n".join(parts).strip() or "[User sent a rich text message]", uris or None, paths or None)
