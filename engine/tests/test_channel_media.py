from contextlib import asynccontextmanager, closing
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
from app.services.openclaw_transcript import ReplyMediaError
from app.services.openclaw_turns import runtime_session_key
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import StorageLinkRefusedError
from app.services.storage_runtime.local import LocalStorageBackend
from test_openclaw_delayed_replies import append, transcript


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
    with pytest.raises(StorageLinkRefusedError):
        await media.store_inbound_media(
            agent, ChatAttachment(path="workspace/a.pdf", name="a.pdf"), b"private", kind="file"
        )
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
    with pytest.raises(media.ChannelMediaError, match="too_large"):
        await media.store_inbound_media(
            agent, ChatAttachment(path="workspace/a.bin", name="a.bin"), b"a" * size, kind=kind
        )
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
    assert instruction == ""


@pytest.mark.parametrize("zalo", [False, True])
async def test_zalo_instruction_follows_the_projection_even_without_attachments(materialized, zalo):
    agent = AgentRecord(id=uuid4(), name="Media", creator_id=uuid4())
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="no files")
    content, instruction = await openclaw_channel_media.channel_input(
        agent, message, TurnInput(None, False, zalo, zalo, ())
    )
    assert (content, materialized) == ("no files", [])
    assert ("MEDIA:/home/node/custom-state/workspace/" in instruction) is zalo
    assert (instruction == "") is not zalo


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
