"""Google credentials and V4 signed download URLs for the native GCS backend.

Credentials are the standard Application Default Credentials (`GOOGLE_APPLICATION_CREDENTIALS`, the gcloud login, the
metadata server), or the service-account key file at `credentials_file` when one is configured. That file must be a
service-account key; any other credential type, such as an authorized user or workload identity, comes through ADC.
They load on the first call, on a storage lane thread: importing this module and building a `GCSAuth` touch no
credentials, file, network or Google package, because the Google libraries cost a second of imports. One `GCSAuth`
shares one credentials object and one token across threads; the load and every refresh run under one lock, so a burst
of callers makes one token request.

A failure to load or refresh credentials, or to sign, leaves as a `ClientError` for operation `Authenticate` that carries
only the exception class: 401 when Google refused or could not renew the token, 403 when the credentials are unusable or
the signature was refused. The library's message can name a file path or echo a response body and is never forwarded.
"""

import threading
from collections.abc import Sequence
from datetime import timedelta
from importlib import import_module
from typing import TYPE_CHECKING, Final, Protocol, cast

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from google.auth.transport.requests import Request

_STORAGE_SCOPE: Final = "https://www.googleapis.com/auth/devstorage.read_write"
# Only signing through the IAM Credentials API needs this broader scope.
_PLATFORM_SCOPE: Final = "https://www.googleapis.com/auth/cloud-platform"


class _Credentials(Protocol):
    """The credentials calls used here; `google.auth.credentials.Credentials` leaves its method signatures unannotated."""

    @property
    def valid(self) -> bool: ...

    @property
    def token(self) -> str:
        """Read only once the credentials are valid or refreshed."""
        ...

    def refresh(self, request: Request) -> None: ...

    def before_request(self, request: Request, method: str, url: str, headers: dict[str, str]) -> None: ...


class _GoogleAuth(Protocol):
    """`google.auth.default`, which is likewise unannotated."""

    def default(self, *, scopes: Sequence[str]) -> tuple[_Credentials, str | None]: ...


class _ServiceAccountCredentials(Protocol):
    def from_service_account_file(self, filename: str, *, scopes: Sequence[str]) -> _Credentials: ...


class _ServiceAccountModule(Protocol):
    """`google.oauth2.service_account`: only the credentials class used here."""

    Credentials: _ServiceAccountCredentials


class _Blob(Protocol):
    def generate_signed_url(
        self,
        *,
        expiration: timedelta,
        method: str,
        version: str,
        response_disposition: str | None,
        credentials: _Credentials,
        service_account_email: str | None,
        access_token: str | None,
    ) -> str: ...


class _Bucket(Protocol):
    def blob(self, blob_name: str) -> _Blob: ...


class _StorageClient(Protocol):
    def bucket(self, bucket_name: str) -> _Bucket: ...


class _StorageClientFactory(Protocol):
    def __call__(self, *, project: str | None, credentials: _Credentials) -> _StorageClient: ...


class _StorageModule(Protocol):
    """`google.cloud.storage`, which ships no type information: only the one class used here."""

    Client: _StorageClientFactory


def _denied(status: int, code: str, cause: Exception) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": f"Google credentials failed: {type(cause).__name__}"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "Authenticate",
    )


class GCSAuth:
    def __init__(self, *, credentials_file: str = "", signing_service_account: str = "") -> None:
        self._credentials_file: str = credentials_file
        self._signing_account: str = signing_service_account
        self._lock: threading.Lock = threading.Lock()
        self._credentials: _Credentials | None = None
        self._request: Request | None = None
        self._storage: _StorageClient | None = None

    def authorize(self, method: str, url: str, headers: dict[str, str]) -> None:
        """Add the bearer token for one request to `headers`; blocks on the token endpoint when the token ran out."""
        from google.auth.exceptions import GoogleAuthError

        with self._lock:
            credentials, request = self._loaded()
            try:
                credentials.before_request(request, method, url, headers)
            except GoogleAuthError as failure:
                raise _denied(401, "AuthenticationRequired", failure) from None

    def sign(self, *, bucket: str, key: str, disposition: str | None, expires: int) -> str | None:
        """A V4 URL that serves the object for `expires` seconds, or None when these credentials cannot sign.

        Service-account keys sign locally; any other credentials sign through the IAM `signBlob` call as
        `signing_service_account` when one is configured, which then wins over a local key. None sends the caller to relay
        the bytes itself. A signature Google refuses raises rather than falling back to None.
        """
        from google.auth.credentials import Signing
        from google.auth.exceptions import GoogleAuthError

        with self._lock:
            credentials, request = self._loaded()
            if not self._signing_account and not isinstance(credentials, Signing):
                return None
            storage = self._storage_client(credentials)
            token = self._iam_token(credentials, request) if self._signing_account else None
        blob = storage.bucket(bucket).blob(key)
        try:
            return blob.generate_signed_url(
                expiration=timedelta(seconds=expires),
                method="GET",
                version="v4",
                response_disposition=disposition,
                credentials=credentials,
                service_account_email=self._signing_account or None,
                access_token=token,
            )
        except GoogleAuthError as failure:
            raise _denied(403, "AccessDenied", failure) from None

    def _loaded(self) -> tuple[_Credentials, Request]:
        """The shared credentials, loaded on first use; the caller holds the lock."""
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import Request

        if self._credentials is None or self._request is None:
            try:
                self._credentials = self._load()
            except (GoogleAuthError, OSError, ValueError) as failure:
                raise _denied(403, "AccessDenied", failure) from None
            self._request = Request()
        return self._credentials, self._request

    def _load(self) -> _Credentials:
        scopes = [_STORAGE_SCOPE, _PLATFORM_SCOPE] if self._signing_account else [_STORAGE_SCOPE]
        if self._credentials_file:
            accounts = cast("_ServiceAccountModule", import_module("google.oauth2.service_account"))
            return accounts.Credentials.from_service_account_file(self._credentials_file, scopes=scopes)
        google_auth = cast("_GoogleAuth", import_module("google.auth"))
        return google_auth.default(scopes=scopes)[0]

    def _iam_token(self, credentials: _Credentials, request: Request) -> str:
        """A valid access token for the IAM call, renewed when the cached one ran out; the caller holds the lock."""
        from google.auth.exceptions import GoogleAuthError

        if not credentials.valid:
            try:
                credentials.refresh(request)
            except GoogleAuthError as failure:
                raise _denied(401, "AuthenticationRequired", failure) from None
        return credentials.token

    def _storage_client(self, credentials: _Credentials) -> _StorageClient:
        """The one offline `storage.Client` that `generate_signed_url` requires; the caller holds the lock."""
        if self._storage is None:
            storage = cast("_StorageModule", import_module("google.cloud.storage"))
            self._storage = storage.Client(project=None, credentials=credentials)
        return self._storage
