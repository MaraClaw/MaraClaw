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
    CopyRequest,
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
        self.rewrite_rounds = 1  # how many rewrite calls the provider needs before it is done
        self.between_rounds: Callable[[], None] | None = None  # runs once, after a round that is not the last one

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
        elif "/rewriteTo/b/" in path:
            kind, name = "rewrite", path.removeprefix(f"{OBJECTS}/").partition("/rewriteTo/b/")[0]
        elif path.startswith(f"{OBJECTS}/"):
            kind, name = ("delete" if request.method == "DELETE" else "metadata"), path.removeprefix(f"{OBJECTS}/")
        else:
            kind, name = "media", path.removeprefix(f"/{BUCKET}/")
        response = httpx.Response(self.failing.pop(kind)) if kind in self.failing else self.answer(kind, name, request)
        self.sent.append(Call(kind, request, response.status_code))
        return response

    def rewrite(self, source: str, request: httpx.Request) -> httpx.Response:
        """One call of a rewrite: both generations are checked afresh each time, the copy lands with the last call."""
        query, destination = request.url.params, request.url.path.partition("/rewriteTo/b/")[2].partition("/o/")[2]
        held, target = self.objects.get(source), self.objects.get(destination)
        if held is None:
            return httpx.Response(404)
        if query["ifSourceGenerationMatch"] != str(held[1]):
            return httpx.Response(412)
        match = query["ifGenerationMatch"]
        if match == "0" and target is not None:
            return httpx.Response(412)
        if match != "0" and (target is None or str(target[1]) != match):
            return httpx.Response(404 if target is None else 412)
        round_ = int(query.get("rewriteToken", "r0").removeprefix("r")) + 1
        if round_ < self.rewrite_rounds:
            rival, self.between_rounds = self.between_rounds, None
            if rival is not None:
                rival()
            return httpx.Response(200, json={"done": False, "rewriteToken": f"r{round_}"})
        self.clock += 1
        self.objects[destination] = (held[0], self.clock)
        return httpx.Response(200, json={"done": True, "resource": self.resource(destination)})

    def answer(self, kind: str, name: str, request: httpx.Request) -> httpx.Response:
        if kind == "rewrite":
            return self.rewrite(name, request)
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

    def build(*, fallback: bool = False, root: Path = tmp_path / "legacy", mirror: bool = False) -> StorageBackend:
        settings = Settings.model_construct(
            STORAGE_BACKEND="gcs",
            GCS_BUCKET=BUCKET,
            GCS_PREFIX=ROOT,
            STORAGE_LOCAL_ROOT=str(root),
            STORAGE_LOCAL_FALLBACK_ENABLED=fallback,
            WORKSPACE_MIRROR_ENABLED=mirror,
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


async def test_existence_checks_use_the_retried_listing(gcs: FakeGCS, storage: StorageBackend) -> None:
    parent, key = snapshot_key()
    _ = await storage.create_bytes_if_absent(key, b"data")
    missing = f"{parent}/missing.bin"
    gcs.sent.clear()

    stored = (await storage.exists(key), await storage.is_file(key))
    absent = (await storage.exists(missing), await storage.is_file(missing))

    assert (stored, absent) == ((True, True), (False, False))
    assert [call.kind for call in gcs.sent] == ["list"] * 4


async def test_a_listed_object_is_deleted_and_looked_for_under_its_own_key(
    gcs: FakeGCS, storage: StorageBackend
) -> None:
    # Given: two objects whose keys read again are one, with other bytes in each
    parent, _ = snapshot_key()
    canonical, listed_as = f"{parent}/x.bin", f"{parent}//x.bin"
    gcs.objects.update({f"{ROOT}/{canonical}": (b"kept", 1), f"{ROOT}/{listed_as}": (b"goes", 2)})
    versions = {entry.key: entry.version() async for entry in storage.list_files_flat(parent)}
    before = await storage.gone_among([versions[listed_as]])
    # When
    result = (await storage.delete_batch_if_match([versions[listed_as]]))[listed_as]
    # Then
    assert (result.ok, gcs.stored(canonical), gcs.stored(listed_as)) == (True, b"kept", None)
    assert (before, await storage.gone_among(list(versions.values()))) == (frozenset(), {listed_as})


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


async def seed_copy(gcs: FakeGCS, storage: StorageBackend, *, report: bytes | None) -> tuple[str, str, CopyRequest]:
    """The draft and the report key under one folder, plus the request that moves the draft over the report as read."""
    parent, draft = snapshot_key()
    destination = f"{parent}/report.bin"
    _ = await storage.create_bytes_if_absent(draft, b"the draft")
    if report is not None:
        _ = await storage.create_bytes_if_absent(destination, report)
    request = CopyRequest(await storage.get_version(draft), destination, await storage.get_version(destination))
    return draft, destination, request


@pytest.mark.parametrize("report", [None, b"yesterday's report"], ids=["absence", "version"])
async def test_a_multi_step_rewrite_pins_both_generations_on_every_round(
    gcs: FakeGCS, storage: StorageBackend, report: bytes | None
) -> None:
    draft, destination, request = await seed_copy(gcs, storage, report=report)
    pinned = {
        "ifSourceGenerationMatch": gcs.generation(draft),
        "ifGenerationMatch": "0" if report is None else gcs.generation(destination),
    }
    gcs.rewrite_rounds = 3

    result = (await storage.copy_batch_if_match([request]))[draft]

    assert (result.ok, result.destination_conflict) == (True, False)
    assert (gcs.stored(destination), gcs.stored(draft)) == (b"the draft", b"the draft")
    rounds = [call.params for call in gcs.calls("rewrite")]
    assert [{name: value for name, value in params.items() if name != "rewriteToken"} for params in rounds] == [
        pinned
    ] * 3
    assert [params.get("rewriteToken") for params in rounds] == [None, "r1", "r2"]


@pytest.mark.parametrize("rival", ["create", "replace", "delete"])
async def test_a_destination_changed_between_rewrite_rounds_is_never_overwritten(
    gcs: FakeGCS, storage: StorageBackend, rival: str
) -> None:
    draft, destination, request = await seed_copy(
        gcs, storage, report=None if rival == "create" else b"yesterday's report"
    )
    gcs.rewrite_rounds = 3

    def another_writer() -> None:
        if rival == "delete":
            del gcs.objects[f"{ROOT}/{destination}"]
        else:
            gcs.clock += 1
            gcs.objects[f"{ROOT}/{destination}"] = (b"their report", gcs.clock)

    gcs.between_rounds = another_writer

    result = (await storage.copy_batch_if_match([request]))[draft]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    assert result.current_version is not None
    assert result.current_version.exists == (rival != "delete")
    assert gcs.stored(destination) == (None if rival == "delete" else b"their report")
    assert gcs.stored(draft) == b"the draft"
    assert [call.status for call in gcs.calls("rewrite")] == [200, 404 if rival == "delete" else 412]


async def test_a_source_replaced_between_rewrite_rounds_is_a_source_conflict_that_leaves_the_destination(
    gcs: FakeGCS, storage: StorageBackend
) -> None:
    draft, destination, request = await seed_copy(gcs, storage, report=b"yesterday's report")
    gcs.rewrite_rounds = 3

    def edit_the_draft() -> None:
        gcs.clock += 1
        gcs.objects[f"{ROOT}/{draft}"] = (b"the draft, edited meanwhile", gcs.clock)

    gcs.between_rounds = edit_the_draft

    result = (await storage.copy_batch_if_match([request]))[draft]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert result.current_version is not None
    assert result.current_version.exists
    assert (gcs.stored(destination), gcs.stored(draft)) == (b"yesterday's report", b"the draft, edited meanwhile")


async def test_a_provider_failure_mid_rewrite_raises_and_is_never_reported_as_a_conflict(
    gcs: FakeGCS, storage: StorageBackend
) -> None:
    draft, destination, request = await seed_copy(gcs, storage, report=b"yesterday's report")
    gcs.rewrite_rounds = 3

    def fail_the_next_round() -> None:
        gcs.failing["rewrite"] = 503

    gcs.between_rounds = fail_the_next_round

    with pytest.raises(ClientError):
        _ = await storage.copy_batch_if_match([request])

    assert [call.status for call in gcs.calls("rewrite")] == [200, 503]
    assert (gcs.stored(destination), gcs.stored(draft)) == (b"yesterday's report", b"the draft")


@pytest.mark.parametrize("report", [None, b"yesterday's report"], ids=["absence", "version"])
@pytest.mark.parametrize("rival", [False, True], ids=["unchanged", "rival"])
async def test_a_legacy_only_source_lands_in_the_bucket_only_while_the_destination_is_as_it_was_read(
    gcs: FakeGCS, open_storage: Callable[..., StorageBackend], tmp_path: Path, report: bytes | None, rival: bool
) -> None:
    parent = f"state-snapshots/{uuid4()}"
    draft, destination = f"{parent}/draft.md", f"{parent}/report.md"
    (tmp_path / draft).parent.mkdir(parents=True)
    (tmp_path / draft).write_bytes(b"legacy draft")
    storage = open_storage(fallback=True, root=tmp_path, mirror=True)
    if report is not None:
        _ = await storage.create_bytes_if_absent(destination, report)
    # The mirror serves the legacy file by its own version, whose ETag is a SHA-256 and so no generation of the bucket.
    request = CopyRequest(await storage.get_version(draft), destination, await storage.get_version(destination))
    assert len(request.source.etag) == 64
    read_as = "0" if report is None else gcs.generation(destination)
    if rival:
        await storage.write_bytes(destination, b"their report, written while the move ran")

    result = (await storage.copy_batch_if_match([request]))[draft]

    assert (result.ok, result.conflict, result.destination_conflict) == (not rival, rival, rival)
    assert gcs.stored(destination) == (b"their report, written while the move ran" if rival else b"legacy draft")
    assert (tmp_path / draft).read_bytes() == b"legacy draft"
    assert gcs.calls("rewrite") == []
    assert gcs.calls("upload")[-1].params["ifGenerationMatch"] == read_as
    assert_only_generations_matched(gcs)


def assert_only_generations_matched(gcs: FakeGCS) -> None:
    """Every generation any request asked the bucket to match is one a bucket can number an object with."""
    names = ("ifGenerationMatch", "ifSourceGenerationMatch")
    matched = {value for call in gcs.sent for name in names if (value := call.params.get(name)) is not None}
    assert all(value.isdigit() and len(value) <= 19 for value in matched)


@pytest.mark.parametrize("edited", [False, True])
async def test_a_legacy_only_file_is_deleted_by_its_own_version_and_the_bucket_is_never_asked(
    gcs: FakeGCS, open_storage: Callable[..., StorageBackend], tmp_path: Path, edited: bool
) -> None:
    key = f"state-snapshots/{uuid4()}/draft.md"
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_bytes(b"legacy draft")
    storage = open_storage(fallback=True, root=tmp_path, mirror=True)
    version = await storage.get_version(key)
    if edited:
        (tmp_path / key).write_bytes(b"legacy draft, edited meanwhile")

    result = (await storage.delete_batch_if_match([version]))[key]

    assert (result.ok, result.conflict) == (not edited, edited)
    assert (tmp_path / key).exists() == edited
    assert gcs.calls("delete") == []
    assert_only_generations_matched(gcs)
