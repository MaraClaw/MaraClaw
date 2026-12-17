"""WeCom AI bot attachments arrive as AES-256-CBC ciphertext; this stage decrypts them while they are downloaded.

The key is the descriptor's base64 ``aeskey`` (32 bytes, its padding left off) and the IV is its first 16 bytes. The
plaintext is padded PKCS#7 to 32 bytes, so the padding can span two cipher blocks and only the stream's end shows where
the file stops. The last 32 plaintext bytes are therefore held back until ``finish`` has checked them: padding never
reaches the spool, a body that fails the check is never taken for a file, and memory stays at one chunk.
"""

import base64
from typing import Final, final

from Crypto.Cipher import AES

from app.services.channels.media_spool import MediaSpool

_CIPHER_BLOCK: Final = 16
_PADDING_BLOCK: Final = 32


@final
class WeComPlaintext:
    """A ``ChunkSink`` that decrypts what it is given into ``spool`` and checks the padding when the stream ends.

    ``size`` counts the ciphertext received, which is what ``spool_capped`` bounds; ``spool.size`` counts the plaintext
    written. Every failure is a ``ValueError`` raised before anything is published, as the SDK's ``decrypt_file`` raises.
    """

    def __init__(self, aes_key: str, spool: MediaSpool) -> None:
        key = base64.b64decode(aes_key + "=" * (-len(aes_key) % 4), validate=True)
        if len(key) != 32:
            raise ValueError("WeCom attachment AES key must contain 32 bytes")
        self._cipher = AES.new(key, AES.MODE_CBC, key[:_CIPHER_BLOCK])
        self._spool: MediaSpool = spool
        self._partial: bytes = b""
        self._held: bytes = b""
        self._size: int = 0

    @property
    def size(self) -> int:
        return self._size

    def write(self, chunk: bytes | memoryview) -> None:
        self._size += len(chunk)
        data = self._partial + bytes(chunk)
        whole = len(data) - len(data) % _CIPHER_BLOCK
        self._partial = data[whole:]
        if not whole:
            return
        plain = self._held + self._cipher.decrypt(data[:whole])
        released = max(0, len(plain) - _PADDING_BLOCK)
        if released:
            self._spool.write(memoryview(plain)[:released])
        self._held = plain[released:]

    def finish(self) -> None:
        """Check the padding and write the last of the plaintext; call it once, after the final chunk."""
        if not self._size:
            raise ValueError("WeCom attachment is empty")
        if self._partial:
            raise ValueError("WeCom attachment ends inside a cipher block")
        padding = self._held[-1]
        if (
            not 1 <= padding <= min(_PADDING_BLOCK, len(self._held))
            or self._held[-padding:] != bytes([padding]) * padding
        ):
            raise ValueError("WeCom attachment has invalid PKCS#7 padding")
        self._spool.write(memoryview(self._held)[:-padding])
