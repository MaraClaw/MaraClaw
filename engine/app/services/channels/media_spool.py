"""One inbound attachment body in an owned temporary file, measured and hashed as it is written.

``media_spool`` creates the file already unlinked and closes it on exit, so the body is removed exactly once however its
holder leaves, cancellation included. Storage publishes it through ``MediaSpool.source``: a rewindable view the spool
keeps owning, so a conditional create that loses a key race can send the same bytes again under another name.
"""

import hashlib
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from io import FileIO

from app.services.storage_runtime.upload_source import UploadSource


class MediaSpool:
    """Append-only body with its running size and SHA-256; callers bound each chunk and the total before writing."""

    def __init__(self, stream: FileIO) -> None:
        self._stream: FileIO = stream
        self._digest: hashlib._Hash = hashlib.sha256()
        self.size: int = 0

    def write(self, chunk: bytes | memoryview) -> None:
        view = memoryview(chunk)
        while view:
            view = view[self._stream.write(view) :]
        self._digest.update(chunk)
        self.size += len(chunk)

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()

    def source(self) -> UploadSource:
        """The bytes written so far as an upload body; sending it never closes the spool."""
        return UploadSource(self._stream, self.size, "")


@contextmanager
def media_spool() -> Generator[MediaSpool]:
    with tempfile.TemporaryFile(mode="w+b", buffering=0) as stream:
        yield MediaSpool(stream)
