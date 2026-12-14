"""The native GCS JSON API transport: one pooled client, a fixed origin, read-only retries, typed failures."""

import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import override

import httpx
import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError

from app.services.storage_runtime import gcs_transport
from app.services.storage_runtime.gcs_auth import GCSAuth
from app.services.storage_runtime.gcs_transport import READ_ATTEMPTS, GCSTransport, generation, object_path

PATH = object_path("bucket", "dir/a.txt")
PROVIDER_TEXT = "Bucket secret-bucket key tenants/42/x.txt denied for ya29.secret-token"

type Step = httpx.Response | Exception


class FakeAuth(GCSAuth):
    """Signs by setting a numbered bearer header, so a request shows which signature it carries."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.failure: ClientError | None = None

    @override
    def authorize(self, method: str, url: str, headers: dict[str, str]) -> None:
        self.calls.append((method, url, dict(headers)))
        if self.failure is not None:
            raise self.failure
        headers["Authorization"] = f"Bearer fake-{len(self.calls)}"


@dataclass(frozen=True, slots=True)
class BuiltClient:
    """The settings one `httpx.Client` was built with."""

    headers: Mapping[str, str]
    timeout: httpx.Timeout
    limits: httpx.Limits
    follow_redirects: bool
    trust_env: bool


class Wire:
    """Stands in for the network: records every client built and request sent, answers from a script."""

    def __init__(self) -> None:
        self.clients: list[BuiltClient] = []
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.on_build: Callable[[], None] = lambda: None
        self._steps: deque[Step] = deque()
        self._lock = threading.Lock()

    def script(self, *steps: Step) -> None:
        self._steps.extend(steps)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        with self._lock:
            self.requests.append(request)
            self.bodies.append(body)
            step = self._steps.popleft() if self._steps else reply(200)
        if isinstance(step, Exception):
            raise step
        return step


def reply(status: int, body: str = "") -> httpx.Response:
    """A response whose body is a stream nobody has read yet."""
    return httpx.Response(status, content=iter((body.encode(),)))


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    network = Wire()
    real = httpx.Client

    def factory(
        *,
        headers: Mapping[str, str],
        timeout: httpx.Timeout,
        limits: httpx.Limits,
        follow_redirects: bool,
        trust_env: bool,
    ) -> httpx.Client:
        network.clients.append(BuiltClient(headers, timeout, limits, follow_redirects, trust_env))
        network.on_build()
        return real(
            transport=httpx.MockTransport(network.handle),
            headers=headers,
            timeout=timeout,
            limits=limits,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
        )

    monkeypatch.setattr(httpx, "Client", factory)
    return network


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The delays between attempts; they are recorded instead of waited for."""
    delays: list[float] = []
    monkeypatch.setattr(gcs_transport, "sleep", delays.append)
    return delays


@pytest.fixture
def auth() -> FakeAuth:
    return FakeAuth()


@pytest.fixture
def transport(wire: Wire, auth: FakeAuth, sleeps: list[float]) -> GCSTransport:
    return GCSTransport(auth, 8)


def test_object_path_encodes_every_reserved_character_including_the_slash() -> None:
    assert object_path("my-bucket", "dir/a b#?%+é.txt") == "/storage/v1/b/my-bucket/o/dir%2Fa%20b%23%3F%25%2B%C3%A9.txt"


@pytest.mark.parametrize("value", ["1", "42", "1700000000000000", "9223372036854775807"])
def test_generation_accepts_a_positive_decimal(value: str) -> None:
    assert generation(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0",
        "-1",
        "+1",
        "01",
        "1.5",
        " 1",
        "1 ",
        "1\n",
        "1_0",
        "0x10",
        "٣",
        "9223372036854775808",
        None,
        5,
        True,
        b"1",
    ],
)
def test_generation_refuses_anything_else_without_echoing_it(value: object) -> None:
    with pytest.raises(OSError) as raised:
        generation(value)
    assert repr(value) not in str(raised.value)


def test_construction_builds_no_client_and_keeps_the_auth(wire: Wire, auth: FakeAuth) -> None:
    transport = GCSTransport(auth, 8)

    assert transport.auth is auth
    assert wire.clients == []


def test_the_client_is_pooled_bounded_proxy_free_and_never_follows_redirects(wire: Wire, auth: FakeAuth) -> None:
    GCSTransport(auth, 7).request("GET", PATH)

    (built,) = wire.clients
    assert built.follow_redirects is False
    assert built.trust_env is False
    assert built.limits.max_connections == 7
    assert built.limits.max_keepalive_connections == 7
    phases = (built.timeout.connect, built.timeout.read, built.timeout.write, built.timeout.pool)
    assert all(phase is not None and 0 < phase <= 60 for phase in phases)


def test_concurrent_first_requests_build_exactly_one_client(wire: Wire, auth: FakeAuth) -> None:
    workers = 8
    built = threading.Event()
    arrived = threading.Barrier(workers)

    def hold_the_first_build() -> None:
        # The first builder waits for a second one; a lock makes that wait run out, a race ends it at once.
        if len(wire.clients) > 1:
            built.set()
        else:
            _ = built.wait(0.05)

    wire.on_build = hold_the_first_build
    transport = GCSTransport(auth, 8)

    def first_request() -> int:
        _ = arrived.wait(timeout=10)
        return transport.request("GET", PATH).status_code

    with ThreadPoolExecutor(workers) as pool:
        statuses = [future.result() for future in [pool.submit(first_request) for _ in range(workers)]]

    assert statuses == [200] * workers
    assert len(wire.clients) == 1


def test_the_request_goes_to_the_fixed_origin_signed_with_an_encoded_path(
    wire: Wire, auth: FakeAuth, transport: GCSTransport
) -> None:
    headers = {"Range": "bytes=0-9"}

    transport.request(
        "GET", object_path("bkt", "dir/a b.txt"), params={"alt": "media", "ifGenerationMatch": "7"}, headers=headers
    )

    (request,) = wire.requests
    assert (request.url.scheme, request.url.host, request.url.port) == ("https", "storage.googleapis.com", None)
    assert request.url.raw_path == b"/storage/v1/b/bkt/o/dir%2Fa%20b.txt?alt=media&ifGenerationMatch=7"
    assert request.headers["Authorization"] == "Bearer fake-1"
    assert request.headers["Range"] == "bytes=0-9"
    assert request.headers["Accept-Encoding"] == "identity"
    assert headers == {"Range": "bytes=0-9"}
    assert auth.calls == [("GET", str(request.url), {"Range": "bytes=0-9"})]


@pytest.mark.parametrize(
    "path",
    [
        "",
        "storage/v1/b",
        "@evil.example/x",
        "https://evil.example/x",
        "/a?alt=media",
        "/a#fragment",
        "/a b",
        "/a\\b",
        "/a%zz",
        "/a\r\nHost: evil.example",
    ],
)
def test_a_path_that_could_leave_the_origin_is_refused_before_anything_happens(
    wire: Wire, auth: FakeAuth, transport: GCSTransport, path: str
) -> None:
    with pytest.raises(ValueError, match="path"):
        transport.request("GET", path)

    assert (wire.clients, wire.requests, auth.calls) == ([], [], [])


def test_a_redirect_is_an_error_and_is_never_followed(wire: Wire, transport: GCSTransport) -> None:
    wire.script(httpx.Response(302, headers={"Location": "https://evil.example/x"}), reply(200))

    with pytest.raises(ClientError) as raised:
        transport.request("GET", PATH, retry=True)

    assert raised.value.response["ResponseMetadata"]["HTTPStatusCode"] == 302
    assert len(wire.requests) == 1


def test_a_non_streamed_body_is_read_in_full(wire: Wire, transport: GCSTransport) -> None:
    wire.script(reply(200, "payload"))

    response = transport.request("GET", PATH)

    assert response.content == b"payload"
    assert response.is_closed


def test_a_streamed_response_is_returned_unread_for_the_caller_to_close(wire: Wire, transport: GCSTransport) -> None:
    wire.script(reply(200, "payload"))

    response = transport.request("GET", PATH, stream=True)

    assert not response.is_closed
    assert b"".join(response.iter_raw()) == b"payload"
    assert response.is_closed


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [304, 400, 401, 403, 404, 409, 412, 416, 500])
def test_a_refused_request_is_a_client_error_that_closes_the_response_and_keeps_the_provider_text_out(
    wire: Wire, transport: GCSTransport, status: int, stream: bool
) -> None:
    refused = reply(status, PROVIDER_TEXT)
    wire.script(refused)

    with pytest.raises(ClientError) as raised:
        transport.request("GET", PATH, stream=stream)

    answer = raised.value.response
    assert answer["ResponseMetadata"]["HTTPStatusCode"] == status
    assert answer["Error"]["Code"] == str(status)
    assert "secret" not in f"{raised.value}{answer}"
    assert "tenants" not in f"{raised.value}{answer}"
    assert refused.is_closed


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_a_retried_read_rides_out_a_transient_status_signing_each_attempt(
    wire: Wire, auth: FakeAuth, transport: GCSTransport, sleeps: list[float], status: int
) -> None:
    wire.script(reply(status), reply(status), reply(200, "ok"))

    response = transport.request("GET", PATH, retry=True)

    assert response.content == b"ok"
    assert [request.headers["Authorization"] for request in wire.requests] == [
        "Bearer fake-1",
        "Bearer fake-2",
        "Bearer fake-3",
    ]
    assert len(auth.calls) == 3
    assert len(sleeps) == 2
    assert all(1.0 <= delay <= 4.0 for delay in sleeps)


def test_a_retried_read_gives_up_after_the_attempt_budget(
    wire: Wire, transport: GCSTransport, sleeps: list[float]
) -> None:
    wire.script(*(reply(503) for _ in range(READ_ATTEMPTS + 2)))

    with pytest.raises(ClientError) as raised:
        transport.request("GET", PATH, retry=True)

    assert raised.value.response["ResponseMetadata"]["HTTPStatusCode"] == 503
    assert READ_ATTEMPTS == 4
    assert len(wire.requests) == READ_ATTEMPTS
    assert len(sleeps) == READ_ATTEMPTS - 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 412, 416])
def test_a_retried_read_never_repeats_a_definite_answer(
    wire: Wire, transport: GCSTransport, sleeps: list[float], status: int
) -> None:
    wire.script(reply(status), reply(200))

    with pytest.raises(ClientError):
        transport.request("GET", PATH, retry=True)

    assert len(wire.requests) == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        httpx.ReadTimeout,
        httpx.ReadError,
        httpx.RemoteProtocolError,
    ],
)
def test_a_retried_read_rides_out_a_transient_transport_failure(
    wire: Wire, transport: GCSTransport, sleeps: list[float], failure: type[httpx.TransportError]
) -> None:
    wire.script(failure("down"), failure("down"), reply(200, "ok"))

    assert transport.request("GET", PATH, retry=True).content == b"ok"
    assert len(wire.requests) == 3
    assert len(sleeps) == 2


def test_a_retry_that_opens_a_stream_closes_the_refused_response_and_returns_the_next_unread(
    wire: Wire, transport: GCSTransport
) -> None:
    refused = reply(503)
    wire.script(refused, reply(200, "payload"))

    response = transport.request("GET", PATH, retry=True, stream=True)

    assert refused.is_closed
    assert not response.is_closed
    assert b"".join(response.iter_raw()) == b"payload"
    assert len(wire.requests) == 2


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_a_write_is_sent_once_whatever_goes_wrong(
    wire: Wire, transport: GCSTransport, sleeps: list[float], method: str
) -> None:
    wire.script(reply(503))
    with pytest.raises(ClientError):
        transport.request(method, PATH)

    wire.script(httpx.ReadTimeout("late"))
    with pytest.raises(OSError):
        transport.request(method, PATH)

    assert len(wire.requests) == 2
    assert sleeps == []


def test_a_read_only_retry_cannot_be_asked_for_a_write(wire: Wire, transport: GCSTransport) -> None:
    with pytest.raises(ValueError, match="retry"):
        transport.request("POST", PATH, retry=True)

    assert wire.requests == []


@pytest.mark.parametrize(
    ("failure", "translated"),
    [
        (httpx.ConnectError, EndpointConnectionError),
        (httpx.ConnectTimeout, ConnectTimeoutError),
        (httpx.PoolTimeout, ConnectTimeoutError),
    ],
)
def test_a_failure_before_anything_is_sent_is_a_botocore_never_sent_error(
    wire: Wire, transport: GCSTransport, failure: type[httpx.TransportError], translated: type[Exception]
) -> None:
    wire.script(failure(PROVIDER_TEXT))

    with pytest.raises(Exception, match=r"storage\.googleapis\.com") as raised:
        transport.request("GET", PATH)

    assert type(raised.value) is translated
    assert "secret" not in str(raised.value)
    assert "tenants" not in str(raised.value)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.CloseError,
        httpx.RemoteProtocolError,
        httpx.LocalProtocolError,
        httpx.DecodingError,
    ],
)
def test_a_failure_that_may_have_reached_the_server_is_an_os_error_without_the_cause(
    wire: Wire, transport: GCSTransport, failure: type[httpx.RequestError]
) -> None:
    wire.script(failure(PROVIDER_TEXT))

    with pytest.raises(OSError) as raised:
        transport.request("PUT", PATH, content=b"data")

    assert "secret" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


def test_a_body_that_fails_while_it_is_read_is_an_os_error(wire: Wire, transport: GCSTransport) -> None:
    def broken() -> Iterator[bytes]:
        yield b"half"
        raise httpx.ReadError(PROVIDER_TEXT)

    wire.script(httpx.Response(200, content=broken()))

    with pytest.raises(OSError) as raised:
        transport.request("GET", PATH)

    assert "secret" not in str(raised.value)


def test_an_authorization_failure_is_raised_as_it_is_and_nothing_is_sent(
    wire: Wire, auth: FakeAuth, transport: GCSTransport
) -> None:
    failure = ClientError({"Error": {"Code": "401"}, "ResponseMetadata": {"HTTPStatusCode": 401}}, "Authorize")
    auth.failure = failure

    with pytest.raises(ClientError) as raised:
        transport.request("GET", PATH)

    assert raised.value is failure
    assert wire.requests == []


def test_a_given_length_is_sent_as_content_length_never_chunked(wire: Wire, transport: GCSTransport) -> None:
    parts = (part for part in (b"ab", b"cd"))

    transport.request("PUT", PATH, headers={"Content-Length": "4"}, content=parts)

    (request,) = wire.requests
    assert request.headers["Content-Length"] == "4"
    assert "Transfer-Encoding" not in request.headers
    assert wire.bodies == [b"abcd"]


def test_bytes_and_empty_bodies_carry_their_length(wire: Wire, transport: GCSTransport) -> None:
    transport.request("POST", PATH, content=b"abc")
    transport.request("POST", PATH)

    assert [request.headers["Content-Length"] for request in wire.requests] == ["3", "0"]
    assert wire.bodies == [b"abc", b""]
