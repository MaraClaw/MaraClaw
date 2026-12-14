"""Synchronous HTTPS transport for the native GCS JSON API.

One pooled `httpx.Client` per transport, built on first use: building it loads the TLS roots, so it happens on a storage lane
thread and never on the event loop. Every request is signed by `auth` and goes to the one fixed origin; a redirect is never
followed. Failures leave this module as the exceptions the S3 path already raises, so `quota_outcomes.failure_outcome`
classifies both alike: a refusal is a `ClientError`, a failure before anything was sent a botocore connection error and
anything that may have reached the server an `OSError`. None of them carries text from the provider or the request.
"""

import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from time import sleep
from typing import TYPE_CHECKING, Final
from urllib.parse import quote

import httpx
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError

from app.runtime.tasks import jittered_backoff
from app.services.storage_runtime.s3_types import client_error_response

if TYPE_CHECKING:
    from app.services.storage_runtime.gcs_auth import GCSAuth

ORIGIN: Final = "https://storage.googleapis.com"
# Total attempts of a retried read; the waits between them are jittered from 1 s up to 4 s.
READ_ATTEMPTS: Final = 4
_BACKOFF_BASE_SECONDS: Final = 1.0
_BACKOFF_CAP_SECONDS: Final = 4.0
_READ_METHODS: Final = frozenset({"GET", "HEAD"})
# Throttling and server-side trouble. Every other 4xx, 403, 404, 412 and 416 above all, is a definite answer.
_TRANSIENT_STATUSES: Final = frozenset({408, 429, 500, 502, 503, 504})
_TIMEOUT: Final = httpx.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0)
# An absolute, already percent-encoded path: no query, fragment, whitespace or backslash that could reshape the URL.
_PATH: Final = re.compile(r"/(?:[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[0-9A-Fa-f]{2})*")
# A generation is a positive int64 in canonical decimal form.
_GENERATION: Final = re.compile(r"[1-9][0-9]{0,18}")
_MAX_GENERATION: Final = 2**63 - 1


def object_path(bucket: str, key: str) -> str:
    """The JSON API path of one object; the key is encoded whole, its slashes included."""
    return f"/storage/v1/b/{quote(bucket, safe='')}/o/{quote(key, safe='')}"


def generation(value: object) -> str:
    """`value` as an object generation. The provider states it as a decimal string; anything else is a bad answer."""
    if isinstance(value, str) and _GENERATION.fullmatch(value) and int(value) <= _MAX_GENERATION:
        return value
    raise OSError("GCS returned an invalid generation")


@dataclass(frozen=True, slots=True)
class _Call:
    method: str
    url: httpx.URL
    headers: Mapping[str, str]
    content: bytes | Iterable[bytes]
    stream: bool


class GCSTransport:
    def __init__(self, auth: GCSAuth, max_pool_connections: int) -> None:
        self.auth: GCSAuth = auth
        self._max_pool_connections: int = max_pool_connections
        self._client: httpx.Client | None = None
        self._client_lock: threading.Lock = threading.Lock()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | Iterable[bytes] = b"",
        stream: bool = False,
        retry: bool = False,
    ) -> httpx.Response:
        """Send one signed request and return its 2xx response; a streamed body stays unread and is the caller's to close.

        `retry` is for reads only: it repeats the request that opens the response (never a body already
        handed out) up to `READ_ATTEMPTS` times while the failure is transient. A caller that supplies its own
        `Content-Length` gets exactly that, never chunked framing.
        """
        if not _PATH.fullmatch(path):
            raise ValueError("A GCS path must be absolute and percent-encoded")
        if retry and method not in _READ_METHODS:
            raise ValueError("Only a read may retry")
        call = _Call(method, httpx.URL(ORIGIN + path, params=params), headers or {}, content, stream)
        for failures in range(READ_ATTEMPTS - 1 if retry else 0):
            try:
                return self._send(call)
            except (ClientError, EndpointConnectionError, ConnectTimeoutError, OSError) as failure:
                if not _transient(failure):
                    raise
            sleep(jittered_backoff(failures, base_seconds=_BACKOFF_BASE_SECONDS, cap_seconds=_BACKOFF_CAP_SECONDS))
        return self._send(call)

    def _send(self, call: _Call) -> httpx.Response:
        signed = dict(call.headers)
        self.auth.authorize(call.method, str(call.url), signed)
        client = self._pooled_client()
        try:
            response = client.send(
                client.build_request(call.method, call.url, headers=signed, content=call.content), stream=call.stream
            )
            if response.is_success:
                return response
            status = response.status_code
            response.close()
        except httpx.ConnectError:
            raise EndpointConnectionError(endpoint_url=ORIGIN) from None
        except httpx.ConnectTimeout, httpx.PoolTimeout:
            raise ConnectTimeoutError(endpoint_url=ORIGIN) from None
        except httpx.HTTPError as failure:
            raise OSError(f"GCS transport failed: {type(failure).__name__}") from None
        raise ClientError(
            {
                "Error": {"Code": str(status), "Message": "GCS refused the request"},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            call.method,
        )

    def _pooled_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    headers={"Accept-Encoding": "identity"},
                    timeout=_TIMEOUT,
                    limits=httpx.Limits(
                        max_connections=self._max_pool_connections,
                        max_keepalive_connections=self._max_pool_connections,
                        keepalive_expiry=30.0,
                    ),
                    follow_redirects=False,
                    trust_env=False,
                )
            return self._client


def _transient(failure: ClientError | EndpointConnectionError | ConnectTimeoutError | OSError) -> bool:
    """Whether repeating a read may succeed: a throttled or failing server, or any transport failure."""
    if isinstance(failure, ClientError):
        return client_error_response(failure).get("ResponseMetadata", {}).get("HTTPStatusCode") in _TRANSIENT_STATUSES
    return True
