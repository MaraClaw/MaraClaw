"""STORAGE_BACKEND=gcs end to end: the facade's real backend, client and transport over a fake Google wire.

Only the HTTP exchange (``httpx.MockTransport`` behind ``HTTPTransport.handle_request``) and the Google credentials are
faked. Every key sits outside an agent prefix, so no byte ledger or database is involved.
"""

import hashlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError

from app.config import Settings
from app.services.storage_runtime import facade
from app.services.storage_runtime.base import (
    StorageBackend,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    WriteCondition,
)
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.gcs import ManagedGCSStorageBackend
from app.services.storage_runtime.gcs_auth import GCSAuth

BUCKET, ROOT, TOKEN = "gcs-it", "mara", "Bearer adc-token"
OBJECTS = f"/storage/v1/b/{BUCKET}/o"
PAYLOADS = {"empty": b"", "small": b"\x00\xffgcs", "over one download chunk": bytes(range(256)) * 4097}


class Call(NamedTuple):
    kind: str
    request: httpx.Request
    status: int

    @property
    def params(self) -> dict[str, str]:
        return dict(self.request.url.params)


class FakeGCS:
    """A bucket that numbers every write with a fresh generation: a stale match is a 412, a missing object a 404."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {}
        self.sent: list[Call] = []
        self.failing: dict[str, int] = {}
        self.clock = 1000

    def stored(self, key: str) -> bytes | None:
        held = self.objects.get(f"{ROOT}/{key}")
        return held[0] if held else None

    def generation(self, key: str) -> str:
        return str(self.objects[f"{ROOT}/{key}"][1])

    def calls(self, kind: str) -> list[Call]:
        return [call for call in self.sent if call.kind == kind]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/upload{OBJECTS}":
            kind, name = "upload", request.url.params["name"]
        elif path == OBJECTS:
            kind, name = "list", ""
        elif path.startswith(f"{OBJECTS}/"):
            kind, name = ("delete" if request.method == "DELETE" else "metadata"), path.removeprefix(f"{OBJECTS}/")
        else:
            kind, name = "media", path.removeprefix(f"/{BUCKET}/")
        response = httpx.Response(self.failing.pop(kind)) if kind in self.failing else self.answer(kind, name, request)
        self.sent.append(Call(kind, request, response.status_code))
        return response

    def answer(self, kind: str, name: str, request: httpx.Request) -> httpx.Response:
        query, held = request.url.params, self.objects.get(name)
        match = query.get("ifGenerationMatch") or request.headers.get("x-goog-if-generation-match")
        if kind == "list":
            names = sorted(n for n in self.objects if n.startswith(query["prefix"]))
            return httpx.Response(200, json={"items": [self.resource(n) for n in names]})
        if match == "0" and held is not None:
            return httpx.Response(412)
        if match not in (None, "0") and (held is None or str(held[1]) != match):
            return httpx.Response(404 if held is None else 412)
        if kind == "upload":
            self.clock += 1
            self.objects[name] = (request.content, self.clock)
            return httpx.Response(200, json=self.resource(name))
        if held is None:
            return httpx.Response(404)
        if kind == "delete":
            del self.objects[name]
            return httpx.Response(204)
        if kind == "metadata":
            return httpx.Response(200, json=self.resource(name))
        headers = {
            "content-length": str(len(held[0])),
            "x-goog-generation": str(held[1]),
            "last-modified": "Mon, 14 Dec 2026 07:00:00 GMT",
        }
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(held[0]))

    def resource(self, name: str) -> dict[str, str]:
        data, generation = self.objects[name]
        return {"name": name, "size": str(len(data)), "generation": str(generation), "updated": "2026-12-14T07:00:00Z"}


@pytest.fixture
def gcs(monkeypatch: pytest.MonkeyPatch) -> FakeGCS:
    fake = FakeGCS()
    wire = httpx.MockTransport(fake.handle)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _transport, request: wire.handle_request(request))
    monkeypatch.setattr(GCSAuth, "authorize", lambda _auth, _method, _url, headers: headers.update(Authorization=TOKEN))
    return fake


@pytest.fixture
def open_storage(
    gcs: FakeGCS, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Callable[..., StorageBackend]]:
    """Builds the backend the way the facade does for STORAGE_BACKEND=gcs and closes its lane when the test ends."""
    lanes: list[ManagedGCSStorageBackend] = []

    def build(*, fallback: bool = False, root: Path = tmp_path / "legacy") -> StorageBackend:
        settings = Settings.model_construct(
            STORAGE_BACKEND="gcs",
            GCS_BUCKET=BUCKET,
            GCS_PREFIX=ROOT,
            STORAGE_LOCAL_ROOT=str(root),
            STORAGE_LOCAL_FALLBACK_ENABLED=fallback,
            WORKSPACE_MIRROR_ENABLED=False,
        )
        monkeypatch.setattr(facade, "get_settings", lambda: settings)
        backend = facade._new_storage_backend()
        primary = backend.primary if isinstance(backend, FallbackStorageBackend) else backend
        assert isinstance(primary, ManagedGCSStorageBackend)
        lanes.append(primary)
        return backend

    yield build
    for primary in lanes:
        primary.lane.close()


@pytest.fixture
def storage(open_storage: Callable[..., StorageBackend]) -> StorageBackend:
    return open_storage()


def snapshot_key() -> tuple[str, str]:
    parent = f"state-snapshots/{uuid4()}"
    return parent, f"{parent}/object.bin"


@pytest.mark.parametrize("data", PAYLOADS.values(), ids=PAYLOADS)
async def test_create_list_stat_and_download_name_one_generation_and_the_exact_bytes(
    gcs: FakeGCS, storage: StorageBackend, tmp_path: Path, data: bytes
) -> None:
    parent, key = snapshot_key()

    created = await storage.create_bytes_if_absent(key, data, "application/x-test")
    listed = (await storage.list_dir(parent))[0].version()
    with (tmp_path / "out.bin").open("wb") as out:
        downloaded = await storage.download_to(key, out, expected=listed, max_bytes=len(data))

    generation = gcs.generation(key)
    assert created.ok
    assert created.current_version is not None
    assert {created.current_version.token, listed.token, (await storage.get_version(key)).token} == {generation}
    assert (downloaded.version.token, downloaded.sha256) == (generation, hashlib.sha256(data).hexdigest())
    assert ((tmp_path / "out.bin").read_bytes(), gcs.stored(key), listed.size) == (data, data, len(data))
    (upload,), (listing,), (media,) = gcs.calls("upload"), gcs.calls("list"), gcs.calls("media")
    assert upload.params == {"uploadType": "media", "name": f"{ROOT}/{key}", "ifGenerationMatch": "0"}
    assert upload.request.headers["content-type"] == "application/x-test"
    assert upload.request.headers["content-length"] == str(len(data))
    assert (listing.params["prefix"], listing.params["delimiter"]) == (f"{ROOT}/{parent}/", "/")
    assert media.request.headers["x-goog-if-generation-match"] == generation
    assert {call.request.headers["authorization"] for call in gcs.sent} == {TOKEN}


@pytest.mark.parametrize(
    ("change", "error", "status"),
    [("replace", StorageReadChangedError, 412), ("delete", FileNotFoundError, 404)],
)
async def test_a_listed_version_never_downloads_what_replaced_or_removed_it(
    gcs: FakeGCS, storage: StorageBackend, tmp_path: Path, change: str, error: type[Exception], status: int
) -> None:
    parent, key = snapshot_key()
    data = b"identical bytes"
    _ = await storage.create_bytes_if_absent(key, data)
    listed = (await storage.list_dir(parent))[0].version()
    condition = WriteCondition(version_token=listed.token)

    if change == "replace":
        changed = await storage.write_bytes_if_match(key, data, condition=condition)
        assert changed.current_version is not None
        assert changed.current_version.token != listed.token
        assert gcs.stored(key) == data
    else:
        changed = await storage.delete_if_match(key, condition=condition)
        assert gcs.stored(key) is None
    matched = gcs.calls("upload" if change == "replace" else "delete")[-1]
    assert (changed.ok, matched.params["ifGenerationMatch"]) == (True, listed.token)

    with (tmp_path / "out.bin").open("wb") as out, pytest.raises(error):
        _ = await storage.download_to(key, out, expected=listed, max_bytes=len(data))
    (media,) = gcs.calls("media")
    assert (tmp_path / "out.bin").read_bytes() == b""
    assert (media.request.headers["x-goog-if-generation-match"], media.status) == (listed.token, status)


@pytest.mark.parametrize(
    ("operation", "state", "kind", "status"),
    [
        ("create", "occupied", "upload", 412),
        ("require_absent", "occupied", "upload", 412),
        ("write", "stale", "upload", 412),
        ("write", "missing", "upload", 404),
        ("delete", "stale", "delete", 412),
        ("delete", "missing", "delete", 404),
    ],
)
async def test_a_send_the_provider_refuses_is_a_conflict_that_changes_nothing(
    gcs: FakeGCS, storage: StorageBackend, operation: str, state: str, kind: str, status: int
) -> None:
    _, key = snapshot_key()
    _ = await storage.create_bytes_if_absent(key, b"v1")
    token = gcs.generation(key)
    if state == "stale":
        await storage.write_bytes(key, b"v2")
    elif state == "missing":
        await storage.delete(key)
    left, generation = gcs.stored(key), None if state == "missing" else gcs.generation(key)
    matched, absent = WriteCondition(version_token=token), WriteCondition(require_absent=True)

    match operation:
        case "create":
            result = await storage.create_bytes_if_absent(key, b"v3")
        case "require_absent":
            result = await storage.write_bytes_if_match(key, b"v3", condition=absent)
        case "write":
            result = await storage.write_bytes_if_match(key, b"v3", condition=matched)
        case _:
            result = await storage.delete_if_match(key, condition=matched)

    assert (result.ok, result.conflict) == (False, True)
    if state != "occupied":
        assert result.current_version is not None
        assert result.current_version.exists == (state == "stale")
    assert (gcs.stored(key), None if left is None else gcs.generation(key)) == (left, generation)
    refused = gcs.calls(kind)[-1]
    assert (refused.params["ifGenerationMatch"], refused.status) == ("0" if state == "occupied" else token, status)


async def test_a_failing_provider_raises_from_the_one_send_and_is_never_a_conflict(
    gcs: FakeGCS, storage: StorageBackend
) -> None:
    _, key = snapshot_key()
    gcs.failing["upload"] = 503

    with pytest.raises(ClientError):
        _ = await storage.create_bytes_if_absent(key, b"data")

    assert ([call.status for call in gcs.calls("upload")], gcs.stored(key)) == ([503], None)


async def test_a_download_over_its_bound_writes_no_byte(gcs: FakeGCS, storage: StorageBackend, tmp_path: Path) -> None:
    parent, key = snapshot_key()
    _ = await storage.create_bytes_if_absent(key, b"0123456789")
    listed = (await storage.list_dir(parent))[0].version()

    with (tmp_path / "out.bin").open("wb") as out, pytest.raises(StorageReadLimitExceededError):
        _ = await storage.download_to(key, out, expected=listed, max_bytes=9)

    assert (tmp_path / "out.bin").read_bytes() == b""


async def test_a_local_only_file_is_promoted_by_one_atomic_create_and_then_served_from_the_bucket(
    gcs: FakeGCS, open_storage: Callable[..., StorageBackend], tmp_path: Path
) -> None:
    key = f"enterprise_info_{uuid4()}/handbook.md"
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_bytes(b"legacy")
    storage = open_storage(fallback=True, root=tmp_path)
    assert isinstance(storage, FallbackStorageBackend)
    assert storage.promote

    first = await storage.read_snapshot_bounded(key, 100)
    again = await storage.read_snapshot_bounded(key, 100)

    (promotion,) = gcs.calls("upload")
    assert (promotion.params["ifGenerationMatch"], promotion.status) == ("0", 200)
    assert (first.data, again.data, gcs.stored(key)) == (b"legacy",) * 3
    assert first.version.token == again.version.token == gcs.generation(key)
    assert (tmp_path / key).read_bytes() == b"legacy"
