import hashlib
from collections.abc import Generator
from contextlib import asynccontextmanager, closing, contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.dao.openclaw_turn_input_dao import TurnInput
from app.records.agent import AgentRecord
from app.records.channel_media import StoredFile
from app.records.chat_attachment import ChatAttachment
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_channel_media
from app.services.agent_manager import agent_manager
from app.services.channels import channel_media as media
from app.services.channels.media_spool import MediaSpool, media_spool
from app.services.openclaw_transcript import ReplyMediaError
from app.services.openclaw_turns import runtime_session_key
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import StorageLinkRefusedError, WriteCondition
from app.services.storage_runtime.local import LocalStorageBackend
from test_openclaw_delayed_replies import append, transcript


@contextmanager
def spool_of(data: bytes, *, repeat: int = 1) -> Generator[MediaSpool]:
    """A spool holding ``data`` ``repeat`` times, as the bridge's transfer leaves it."""
    with media_spool() as spool:
        for _ in range(repeat):
            spool.write(data)
        yield spool


@pytest.fixture
def local_media(monkeypatch, tmp_path):
    agent = AgentRecord(id=uuid4(), name="Media", creator_id=uuid4())
    root = tmp_path / str(agent.id)
    root.mkdir()
    backend = LocalStorageBackend(str(tmp_path))

    @asynccontextmanager
    async def exclusion(_id):
        yield

    monkeypatch.setattr(media, "guest_write_section", exclusion)
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda _id: root)
    monkeypatch.setattr(facade, "_storage_backend", backend)
    return agent, root, backend


async def test_reply_snapshot_is_immutable_when_guest_rewrites_original(local_media):
    agent, root, _storage = local_media
    source = root / "workspace/report.pdf"
    source.parent.mkdir()
    source.write_bytes(b"first revision")
    result = "Ready\nMEDIA:/home/node/custom-state/workspace/report.pdf"
    text, files = await media.snapshot_reply_media(agent, result)
    assert text == "Ready"
    assert len(files) == 1
    source.write_bytes(b"second revision")
    assert await media.read_stored_media(agent, files[0]) == b"first revision"
    assert (await media.snapshot_reply_media(agent, result))[1][0].storage_key != files[0].storage_key


@pytest.mark.parametrize("source", ["foreign", "symlink_file", "symlink_parent", "missing"])
async def test_outbound_source_containment_fails_explicitly(local_media, tmp_path, source):
    agent, root, _storage = local_media
    workspace = root / "workspace"
    workspace.mkdir()
    other = tmp_path / "another-agent"
    other.mkdir()
    (other / "secret.pdf").write_bytes(b"another tenant")
    marker = "/home/node/custom-state/workspace/secret.pdf"
    if source == "foreign":
        marker = f"{other}/secret.pdf"
    elif source == "symlink_file":
        (workspace / "secret.pdf").symlink_to(other / "secret.pdf")
    elif source == "symlink_parent":
        (workspace / "shared").symlink_to(other, target_is_directory=True)
        marker = "/home/node/custom-state/workspace/shared/secret.pdf"
    with pytest.raises(ReplyMediaError):
        await media.snapshot_reply_media(agent, f"MEDIA:{marker}")
    assert (other / "secret.pdf").read_bytes() == b"another tenant"


async def test_descriptor_digest_owner_and_actual_byte_limit_are_enforced(local_media):
    agent, root, storage = local_media
    source = root / "workspace/document.txt"
    source.parent.mkdir()
    source.write_bytes(b"original")
    file = await media.snapshot_reply_file(agent, ChatAttachment(path="workspace/document.txt", name="document.txt"))
    foreign = AgentRecord(id=uuid4(), name="Other", creator_id=uuid4())
    with pytest.raises(media.ChannelMediaError, match="foreign_storage_key"):
        await media.read_stored_media(foreign, file)
    await storage.write_bytes(file.storage_key, b"altered!")
    with pytest.raises(media.ChannelMediaError, match="stored_file_changed"):
        await media.read_stored_media(agent, file)
    await storage.write_bytes(file.storage_key, b"too many bytes")
    with pytest.raises(media.ChannelMediaError, match="stored_file_changed"):
        await media.read_stored_media(agent, file)


async def test_snapshot_conflict_preserves_typed_digest_error_through_write_exclusion(local_media):
    agent, root, storage = local_media
    source = root / "workspace/document.txt"
    source.parent.mkdir()
    source.write_bytes(b"original")
    attachment = ChatAttachment(path="workspace/document.txt", name="document.txt")
    file = await media.snapshot_reply_file(agent, attachment)
    await storage.write_bytes(file.storage_key, b"tampered")
    with pytest.raises(media.ChannelMediaError, match="stored_file_changed"):
        await media.snapshot_reply_file(agent, attachment)


async def test_local_atomic_creation_refuses_symlink_parent(local_media, tmp_path):
    agent, root, _storage = local_media
    other = tmp_path / "other"
    other.mkdir()
    (root / "workspace").symlink_to(other, target_is_directory=True)
    with spool_of(b"private") as spool, pytest.raises(StorageLinkRefusedError):
        await media.store_inbound_media(agent, ChatAttachment(path="workspace/a.pdf", name="a.pdf"), spool, kind="file")
    assert list(other.iterdir()) == []


async def test_attempt_cleanup_never_follows_replaced_directory(local_media, tmp_path):
    _agent, root, storage = local_media
    (root / "workspace").mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / "report.pdf").write_bytes(b"another tenant")
    (root / "workspace/attempt").symlink_to(other, target_is_directory=True)
    with pytest.raises(StorageLinkRefusedError):
        await storage.delete(f"{root.name}/workspace/attempt/report.pdf")
    assert (other / "report.pdf").read_bytes() == b"another tenant"


@pytest.mark.parametrize(("kind", "size"), [("image", 10 * 1024 * 1024 + 1), ("file", 50 * 1024 * 1024 + 1)])
async def test_inbound_actual_bytes_cap_before_creation(local_media, kind, size):
    agent, root, _storage = local_media
    block = 1024 * 1024
    with spool_of(b"a" * block, repeat=size // block) as spool:
        spool.write(b"a" * (size % block))
        with pytest.raises(media.ChannelMediaError, match="too_large"):
            await media.store_inbound_media(
                agent, ChatAttachment(path="workspace/a.bin", name="a.bin"), spool, kind=kind
            )
    assert list(root.iterdir()) == []


async def test_inbound_media_is_created_from_the_spool_by_a_conditional_streamed_write(local_media, monkeypatch):
    agent, root, storage = local_media
    data = b"%PDF-1.7\n" + bytes(range(256)) * 40
    calls: list[tuple[str, WriteCondition | None, int, str | None]] = []
    write_source = storage.write_source_if_match

    async def recording(key, source, *, condition=None, content_type=None):
        calls.append((key, condition, source.size, content_type))
        return await write_source(key, source, condition=condition, content_type=content_type)

    async def whole_file_write(*_args, **_kwargs):
        pytest.fail("the body was published by a write that holds it whole")

    monkeypatch.setattr(storage, "write_source_if_match", recording)
    for name in ("create_bytes_if_absent", "create_file_if_absent", "write_bytes", "write_bytes_if_match"):
        monkeypatch.setattr(storage, name, whole_file_write)
    with spool_of(data) as spool:
        file = await media.store_inbound_media(
            agent, ChatAttachment(path="workspace/offer.pdf", name="offer.pdf"), spool, kind="file"
        )
    assert calls == [(file.storage_key, WriteCondition(require_absent=True), len(data), "application/pdf")]
    assert (file.size, file.sha256, file.kind) == (len(data), hashlib.sha256(data).hexdigest(), "file")
    assert (root / file.path).read_bytes() == data


async def test_a_key_collision_sends_the_same_spool_again_under_another_name(local_media, monkeypatch):
    agent, root, _storage = local_media
    first, second = uuid4(), uuid4()
    attempts = iter([first, second])
    monkeypatch.setattr(media, "uuid4", lambda: next(attempts))
    taken = root / f"workspace/uploads/zalo/inbound/{first.hex}/offer.pdf"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"someone else")
    with spool_of(b"mine") as spool:
        file = await media.store_inbound_media(
            agent, ChatAttachment(path="workspace/offer.pdf", name="offer.pdf"), spool, kind="file"
        )
    assert file.path == f"workspace/uploads/zalo/inbound/{second.hex}/offer.pdf"
    assert taken.read_bytes() == b"someone else"
    assert (root / file.path).read_bytes() == b"mine"


@pytest.mark.parametrize(
    ("head", "accepted"),
    [
        (b"\xff\xd8\xff\xe0JFIF", True),
        (b"\x89PNG\r\n\x1a\nIHDR", True),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", True),
        (b"GIF89a\x01\x00\x01\x00", False),
        (b"short", False),
    ],
)
async def test_image_magic_is_read_from_the_head_of_the_spool(local_media, head, accepted):
    agent, root, _storage = local_media
    data = head + bytes(1000)
    attachment = ChatAttachment(path="workspace/a.png", name="a.png")
    with spool_of(data) as spool:
        if accepted:
            file = await media.store_inbound_media(agent, attachment, spool, kind="image")
            assert (root / file.path).read_bytes() == data
        else:
            with pytest.raises(media.ChannelMediaError, match="unsupported_image"):
                await media.store_inbound_media(agent, attachment, spool, kind="image")
            assert list(root.iterdir()) == []


def test_stored_file_boundary_rejects_noncanonical_paths():
    with pytest.raises(ValidationError):
        StoredFile(
            storage_key=f"{uuid4()}/workspace/../secret",
            path="workspace/../secret",
            name="secret",
            size=1,
            sha256="a" * 64,
            kind="file",
        )


def stored(agent: AgentRecord, name: str) -> StoredFile:
    return StoredFile(
        storage_key=f"{agent.id}/workspace/uploads/zalo/{name}",
        path=f"workspace/uploads/zalo/{name}",
        name=name,
        size=1,
        sha256="a" * 64,
        kind="file",
    )


@pytest.fixture
def materialized(monkeypatch) -> list[StoredFile]:
    files: list[StoredFile] = []

    async def materialize(_owner, file):
        files.append(file)
        return SimpleNamespace(path=file.path)

    monkeypatch.setattr(openclaw_channel_media, "materialize_for_guest", materialize)
    return files


async def test_channel_input_attaches_the_projections_files_in_ordinal_order(materialized):
    agent = AgentRecord(id=uuid4(), name="Media", creator_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="see files")
    first, second = stored(agent, "z-first.pdf"), stored(agent, "a-second.pdf")
    turn = TurnInput(None, False, False, False, (first, second))
    content, instruction = await openclaw_channel_media.channel_input(agent, message, turn)
    assert materialized == [first, second]
    assert content == (
        "see files\n\nAttached files available to ordinary file tools:\n"
        f"/home/node/custom-state/{first.path}\n/home/node/custom-state/{second.path}"
    )
    assert "MEDIA:/home/node/custom-state/workspace/" in instruction


@pytest.mark.parametrize("zalo", [False, True])
async def test_every_turn_is_told_how_to_return_a_file(materialized, zalo):
    """OpenClaw explains `MEDIA:` only in a turn that has a chat channel, and an `agent` request names none."""
    agent = AgentRecord(id=uuid4(), name="Media", creator_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="no files")
    content, instruction = await openclaw_channel_media.channel_input(
        agent, message, TurnInput(None, False, zalo, zalo, ())
    )
    assert (content, materialized) == ("no files", [])
    assert "MEDIA:/home/node/custom-state/workspace/" in instruction


async def test_a_locked_guest_database_leaves_the_rpc_text_as_the_reply(local_media):
    agent, root, _ = local_media
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="make a file")
    marker = "MEDIA:/home/node/custom-state/workspace/result.pdf"
    with closing(transcript(root / "agents/main/agent/openclaw-agent.sqlite")) as guest:
        _ = guest.execute("INSERT INTO session_windows VALUES ('physical', ?)", (runtime_session_key(message),))
        append(guest, "physical", 1, run=str(message.id), text=marker)
        assert await openclaw_channel_media.native_completion_result(agent, message, "Done.") == marker

        # The guest holds exclusive custody of its database, as it does while it starts, stops or migrates.
        _ = guest.execute("PRAGMA locking_mode=EXCLUSIVE")
        _ = guest.execute("BEGIN EXCLUSIVE")
        _ = guest.execute("SELECT count(*) FROM transcript_events").fetchall()
        assert await openclaw_channel_media.native_completion_result(agent, message, "Done.") == "Done."
