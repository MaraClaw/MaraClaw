"""GCSAuth: request authorization and V4 signed URLs, offline against throwaway keys and an in-memory Google wire."""

import base64
import hashlib
import json
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from google.auth.transport import requests as transport_requests
from google.oauth2 import service_account

from app.services.storage_runtime.gcs_auth import GCSAuth

ENGINE_ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "engine@demo.iam.gserviceaccount.com"
SIGNER = "signer@demo.iam.gserviceaccount.com"
TOKEN_URL = "https://oauth2.googleapis.com/token"
STORAGE_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"
PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
IAM_URL = f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{SIGNER}:signBlob?alt=json"
OBJECT_URL = "https://storage.googleapis.com/media-bucket/report.txt"
AUTHORIZED_USER = json.dumps({"type": "authorized_user", "client_id": "c", "client_secret": "s", "refresh_token": "r"})
BAD_KEY = json.dumps({"private_key": "not a key", "client_email": ACCOUNT, "token_uri": TOKEN_URL})
# The generic google.auth file loader is deprecated; no path through GCSAuth may reach it.
pytestmark = pytest.mark.filterwarnings("error::DeprecationWarning")


class FakeResponse:
    def __init__(self, status: int, body: dict[str, object]) -> None:
        self.status = status
        self.data = json.dumps(body).encode()


class Wire:
    """Answers every google-auth HTTP exchange in memory; a request to any other URL fails the test."""

    def __init__(self, iam_key: rsa.RSAPrivateKey) -> None:
        self.iam_key = iam_key
        self.token_status = 200
        self.iam_status = 200
        self.urls: list[str] = []
        self.token_scopes: list[set[str]] = []
        self.iam_authorizations: list[str] = []

    def answer(self, url: str, body: bytes | None, headers: Mapping[str, str]) -> FakeResponse:
        self.urls.append(url)
        if url == TOKEN_URL:
            return self._token(body or b"")
        if url.endswith(":signBlob?alt=json"):
            return self._sign_blob(url, body or b"", headers)
        raise AssertionError(f"unexpected request to {url}")

    def _token(self, body: bytes) -> FakeResponse:
        if self.token_status != 200:
            return FakeResponse(self.token_status, {"error": "invalid_grant", "error_description": "key revoked"})
        assertion = urllib.parse.parse_qs(body.decode())["assertion"][0]
        claims = assertion.split(".")[1]
        scope = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["scope"]
        self.token_scopes.append(set(scope.split()))
        return FakeResponse(200, {"access_token": f"token-{len(self.token_scopes)}", "expires_in": 3600})

    def _sign_blob(self, url: str, body: bytes, headers: Mapping[str, str]) -> FakeResponse:
        self.iam_authorizations.append(headers["Authorization"])
        if self.iam_status != 200:
            return FakeResponse(self.iam_status, {"error": {"message": "iam secret detail"}})
        payload = base64.b64decode(json.loads(body)["payload"])
        signature = self.iam_key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
        return FakeResponse(200, {"keyId": "iam-key", "signedBlob": base64.b64encode(signature).decode()})


@pytest.fixture(scope="module")
def account_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def iam_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def isolated_adc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gcloud"))
    monkeypatch.setattr("google.auth.compute_engine._metadata.is_on_gce", lambda request=None: False)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, iam_key: rsa.RSAPrivateKey) -> Wire:
    fake = Wire(iam_key)

    def call(
        self: object, *, url: str, body: bytes | None = None, headers: Mapping[str, str] | None = None, **rest: object
    ) -> FakeResponse:
        return fake.answer(url, body, headers or {})

    monkeypatch.setattr(transport_requests.Request, "__call__", call)
    return fake


def write_account(directory: Path, key: rsa.RSAPrivateKey, email: str = ACCOUNT) -> str:
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    info = {"type": "service_account", "private_key": pem.decode(), "client_email": email, "token_uri": TOKEN_URL}
    path = directory / "credentials.json"
    path.write_text(json.dumps(info))
    return str(path)


def bearer(headers: Mapping[str, str]) -> str:
    return {name.lower(): value for name, value in headers.items()}["authorization"]


def assert_denied(error: ClientError, status: int, *leaks: str) -> None:
    assert error.operation_name == "Authenticate"
    assert error.response["ResponseMetadata"]["HTTPStatusCode"] == status
    assert not any(leak in str(error) for leak in leaks)


def verified_v4_params(url: str, public_key: rsa.RSAPublicKey) -> dict[str, str]:
    """Rebuild the V4 string to sign from the URL itself and check the signature over it."""
    parts = urllib.parse.urlsplit(url)
    canonical_query, _, signature = parts.query.rpartition("&X-Goog-Signature=")
    params = dict(urllib.parse.parse_qsl(canonical_query))
    scope = params["X-Goog-Credential"].split("/", 1)[1]
    request = "\n".join(["GET", parts.path, canonical_query, f"host:{parts.netloc}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(
        ["GOOG4-RSA-SHA256", params["X-Goog-Date"], scope, hashlib.sha256(request.encode()).hexdigest()]
    )
    try:
        public_key.verify(bytes.fromhex(signature), to_sign.encode(), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        pytest.fail("the X-Goog-Signature does not verify against the V4 string to sign")
    return params


def test_importing_and_constructing_loads_no_google_package() -> None:
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from app.services.storage_runtime.gcs_auth import GCSAuth; GCSAuth(credentials_file='/m.json'); print([m for m in sys.modules if m in ('google.auth', 'google.cloud.storage')])",
        ],
        cwd=ENGINE_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "[]"


def test_authorize_sends_a_cached_bearer_token_with_the_storage_scope_only(
    tmp_path: Path, wire: Wire, account_key: rsa.RSAPrivateKey
) -> None:
    auth = GCSAuth(credentials_file=write_account(tmp_path, account_key))
    first: dict[str, str] = {"x-keep": "1"}
    second: dict[str, str] = {}

    auth.authorize("GET", OBJECT_URL, first)
    auth.authorize("PUT", OBJECT_URL, second)

    assert bearer(first) == bearer(second) == "Bearer token-1"
    assert first["x-keep"] == "1"
    assert wire.token_scopes == [{STORAGE_SCOPE}]


@pytest.mark.parametrize("configured", [True, False])
def test_a_configured_file_wins_and_the_environment_serves_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wire: Wire, account_key: rsa.RSAPrivateKey, configured: bool
) -> None:
    usable = write_account(tmp_path, account_key)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing.json") if configured else usable)
    headers: dict[str, str] = {}

    GCSAuth(credentials_file=usable if configured else "").authorize("GET", OBJECT_URL, headers)

    assert bearer(headers) == "Bearer token-1"


@pytest.mark.parametrize("content", [None, "{not json", '{"type": "service_account"}', AUTHORIZED_USER, BAD_KEY])
def test_unusable_credentials_are_a_403_that_names_neither_path_nor_content(
    tmp_path: Path, wire: Wire, content: str | None
) -> None:
    path = tmp_path / "secret-location.json"
    if content is not None:
        path.write_text(content)
    headers: dict[str, str] = {}

    with pytest.raises(ClientError) as raised:
        GCSAuth(credentials_file=str(path)).authorize("GET", OBJECT_URL, headers)

    assert_denied(raised.value, 403, "secret-location", "service_account", "authorized_user", "not a key")
    assert headers == {}


def test_missing_application_default_credentials_are_a_403(wire: Wire) -> None:
    with pytest.raises(ClientError) as raised:
        GCSAuth().authorize("GET", OBJECT_URL, {})

    assert_denied(raised.value, 403)


def test_a_refused_refresh_is_a_401_that_leaks_nothing_and_the_next_call_retries(
    tmp_path: Path, wire: Wire, account_key: rsa.RSAPrivateKey
) -> None:
    auth = GCSAuth(credentials_file=write_account(tmp_path, account_key))
    wire.token_status = 400
    refused: dict[str, str] = {}

    with pytest.raises(ClientError) as raised:
        auth.authorize("GET", OBJECT_URL, refused)
    wire.token_status = 200
    recovered: dict[str, str] = {}
    auth.authorize("GET", OBJECT_URL, recovered)

    assert_denied(raised.value, 401, "key revoked", "invalid_grant")
    assert refused == {}
    assert bearer(recovered) == "Bearer token-1"


def test_concurrent_callers_share_one_credentials_load_and_one_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wire: Wire, account_key: rsa.RSAPrivateKey
) -> None:
    loads: list[str] = []
    load = service_account.Credentials.from_service_account_file

    def counted(filename: str, **kwargs: object) -> object:
        loads.append(filename)
        return load(filename, **kwargs)

    monkeypatch.setattr(service_account.Credentials, "from_service_account_file", counted)
    auth = GCSAuth(credentials_file=write_account(tmp_path, account_key))
    start = threading.Barrier(8)

    def work(index: int) -> None:
        start.wait(timeout=10)
        if index % 2:
            auth.authorize("GET", OBJECT_URL, {})
        else:
            assert auth.sign(bucket="media-bucket", key="report.txt", disposition=None, expires=60) is not None

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(work, range(8)))

    assert len(loads) == 1
    assert len(wire.token_scopes) == 1


def test_sign_with_a_service_account_key_is_a_verifiable_v4_url(
    tmp_path: Path, wire: Wire, account_key: rsa.RSAPrivateKey
) -> None:
    auth = GCSAuth(credentials_file=write_account(tmp_path, account_key))

    url = auth.sign(
        bucket="media-bucket", key="agent 1/ü report.txt", disposition='attachment; filename="r.txt"', expires=60
    )
    plain = auth.sign(bucket="media-bucket", key="report.txt", disposition=None, expires=3600)

    assert url is not None
    assert plain is not None
    parts = urllib.parse.urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "storage.googleapis.com",
        "/media-bucket/agent%201/%C3%BC%20report.txt",
    )
    params = verified_v4_params(url, account_key.public_key())
    assert params["X-Goog-Credential"].startswith(f"{ACCOUNT}/")
    assert params["X-Goog-Expires"] == "60"
    assert params["response-content-disposition"] == 'attachment; filename="r.txt"'
    plain_params = verified_v4_params(plain, account_key.public_key())
    assert plain_params["X-Goog-Expires"] == "3600"
    assert "response-content-disposition" not in plain_params
    assert wire.urls == []


def test_environment_credentials_that_cannot_sign_return_none_for_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wire: Wire
) -> None:
    (tmp_path / "adc.json").write_text(AUTHORIZED_USER)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "adc.json"))

    assert GCSAuth().sign(bucket="b", key="k", disposition=None, expires=60) is None
    assert wire.urls == []


def test_signing_service_account_signs_through_iam_sign_blob(
    tmp_path: Path, wire: Wire, account_key: rsa.RSAPrivateKey, iam_key: rsa.RSAPrivateKey
) -> None:
    auth = GCSAuth(credentials_file=write_account(tmp_path, account_key), signing_service_account=SIGNER)

    url = auth.sign(bucket="media-bucket", key="report.txt", disposition=None, expires=300)

    assert url is not None
    assert verified_v4_params(url, iam_key.public_key())["X-Goog-Credential"].startswith(f"{SIGNER}/")
    assert wire.urls == [TOKEN_URL, IAM_URL]
    assert wire.iam_authorizations == ["Bearer token-1"]
    assert wire.token_scopes == [{STORAGE_SCOPE, PLATFORM_SCOPE}]


def test_a_refused_sign_blob_raises_instead_of_degrading_to_relay(
    tmp_path: Path, wire: Wire, account_key: rsa.RSAPrivateKey
) -> None:
    wire.iam_status = 403
    auth = GCSAuth(credentials_file=write_account(tmp_path, account_key), signing_service_account=SIGNER)

    with pytest.raises(ClientError) as raised:
        auth.sign(bucket="media-bucket", key="report.txt", disposition=None, expires=300)

    assert_denied(raised.value, 403, "iam secret detail")


def test_signing_with_unloadable_credentials_raises_instead_of_returning_none(tmp_path: Path, wire: Wire) -> None:
    with pytest.raises(ClientError) as raised:
        GCSAuth(credentials_file=str(tmp_path / "missing.json")).sign(bucket="b", key="k", disposition=None, expires=60)

    assert_denied(raised.value, 403)
