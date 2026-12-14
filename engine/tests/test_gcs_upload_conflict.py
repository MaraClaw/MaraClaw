"""A 409 from a native GCS upload is the provider's refusal: it is raised once, never replayed as an S3 race.

S3 answers `ConditionalRequestConflict` (409) when a concurrent write is in flight and the same request may be sent
again, so its create path replays it up to three times. A GCS write is never replayed (the client sends it once), and
the managed ledger needs the provider's own `ClientError` to know the request was definitely refused.
"""

from pathlib import Path
from typing import Literal, assert_never

import pytest
from botocore.exceptions import ClientError

from app.services.storage_runtime.base import ConditionalWriteResult, StorageConditionalRaceError
from app.services.storage_runtime.gcs import GCSStorageBackend
from app.services.storage_runtime.s3 import S3StorageBackend
from app.services.storage_runtime.upload_source import open_upload_source

type Upload = Literal["create_bytes", "create_file", "create_source", "put_source"]

UPLOADS: tuple[Upload, ...] = ("create_bytes", "create_file", "create_source", "put_source")
CREATES: tuple[Upload, ...] = ("create_bytes", "create_file", "create_source")
DATA = b"streamed content"


def refusal(status: int) -> ClientError:
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject")


class RefusingClient:
    """The provider client: every upload is answered with the same refusal, and the sends are counted."""

    def __init__(self, refused: ClientError) -> None:
        self.refused: ClientError = refused
        self.sends: int = 0

    def put_object(self, **_: object) -> dict[str, object]:
        self.sends += 1
        raise self.refused


def refusing(backend: S3StorageBackend, monkeypatch: pytest.MonkeyPatch, status: int) -> RefusingClient:
    client = RefusingClient(refusal(status))
    monkeypatch.setattr(backend, "_client_or_raise", lambda: client)
    return client


async def upload(backend: S3StorageBackend, how: Upload, path: Path) -> ConditionalWriteResult:
    match how:
        case "create_bytes":
            return await backend.create_bytes_if_absent("file", DATA)
        case "create_file":
            return await backend.create_file_if_absent("file", path)
        case "create_source":
            with open_upload_source(path, with_md5=False) as source:
                return await backend.create_from_source("file", source, None)
        case "put_source":
            with open_upload_source(path, with_md5=False) as source:
                return await backend.put_source("file", source, None)
        case unreachable:
            assert_never(unreachable)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    file = tmp_path / "data"
    _ = file.write_bytes(DATA)
    return file


@pytest.mark.parametrize("how", UPLOADS)
async def test_gcs_raises_the_first_409_verbatim_and_never_replays_it(how, path, monkeypatch):
    backend = GCSStorageBackend(bucket="gcs-bucket")
    client = refusing(backend, monkeypatch, 409)

    with pytest.raises(ClientError) as raised:
        await upload(backend, how, path)

    assert raised.value is client.refused
    assert client.sends == 1


@pytest.mark.parametrize("how", CREATES)
async def test_gcs_still_reports_a_412_as_an_occupied_key(how, path, monkeypatch):
    backend = GCSStorageBackend(bucket="gcs-bucket")
    client = refusing(backend, monkeypatch, 412)

    result = await upload(backend, how, path)

    assert result.conflict
    assert not result.ok
    assert client.sends == 1


@pytest.mark.parametrize("how", UPLOADS)
async def test_s3_replays_a_409_three_times_then_reports_the_race(how, path, monkeypatch):
    backend = S3StorageBackend(bucket="bucket")
    client = refusing(backend, monkeypatch, 409)

    with pytest.raises(StorageConditionalRaceError) as raised:
        await upload(backend, how, path)

    assert raised.value.attempts == 3
    assert client.sends == 3
