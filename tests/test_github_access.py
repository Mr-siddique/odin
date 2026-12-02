"""Chunk 3a: GitHub error classification, single-flight on failure, repo installation lookup, and
``odin.services.github_access`` (installation_for / client_for, stale installation recovery).

Written test-first against the chunk spec and the review fixes (F1 secondary rate limits, F2
connection pools, F3 public classifier, F6 failed re-lookup, F8 no retry_after on permanent
errors), not against the implementation. All HTTP goes through ``httpx.MockTransport``.
"""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import FrozenInstanceError, dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from odin.db.models import Repository
from odin.github.app_auth import GitHubAppAuth, GitHubAppAuthError
from odin.github.client import GitHubClient
from odin.github.errors import classify_response
from odin.services.github_access import client_for, installation_for

# --- helpers & fixtures -------------------------------------------------------------------------

T0 = float(int(datetime(2026, 12, 2, 19, 0, 0, tzinfo=UTC).timestamp()))
ISSUER = "Iv23liTestClientId"
API = "https://api.github.com"
SECONDARY = "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."

Handler = Callable[[httpx.Request], httpx.Response] | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]


class FakeClock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class RsaKey:
    def __init__(self, private_pem: str, public_pem: str) -> None:
        self.private_pem = private_pem
        self.public_pem = public_pem


@pytest.fixture(scope="module")
def rsa_key() -> RsaKey:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return RsaKey(private_pem, public_pem)


def pem_body_fragment(pem: str) -> str:
    return pem.splitlines()[5]


def decode(token: str, rsa_key: RsaKey) -> dict[str, Any]:
    claims: dict[str, Any] = jwt.decode(
        token,
        rsa_key.public_pem,
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False, "verify_nbf": False},
    )
    return claims


@pytest.fixture(autouse=True)
def _no_github_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ODIN_GITHUB_APP_ID",
        "ODIN_GITHUB_APP_CLIENT_ID",
        "ODIN_GITHUB_APP_PRIVATE_KEY_PATH",
        "ODIN_GITHUB_API_URL",
        "ODIN_GITHUB_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)


@dataclass(frozen=True)
class Resp:
    """A canned GitHub error response. ``text`` (raw, non-JSON) wins over ``message``."""

    status: int
    headers: dict[str, str] = field(default_factory=dict)
    message: str = "nope"
    text: str | None = None

    def build(self, request: httpx.Request | None = None) -> httpx.Response:
        request = request or httpx.Request("POST", f"{API}/app/installations/7/access_tokens")
        if self.text is not None:
            return httpx.Response(self.status, headers=self.headers, text=self.text, request=request)
        return httpx.Response(self.status, headers=self.headers, json={"message": self.message}, request=request)


Reply = int | Resp | Exception


class FakeGitHub:
    """One fake GitHub serving token exchange, repo installation lookup and the REST API.

    ``exchange[installation_id]`` is a list of replies consumed in order (the last one repeats);
    a missing entry means success (201 + token ``ghs_i<id>_n<k>``). ``lookup[full_name]`` is a
    list of replies the same way, where an ``int`` is an installation id (200); a repo missing
    from it gets a 404.
    """

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.exchange: dict[int, list[Reply]] = {}
        self.lookup: dict[str, list[Reply]] = {}
        self.requests: list[httpx.Request] = []
        self.issued: list[str] = []

    def exchanges(self, installation_id: int | None = None) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.method == "POST"
            and r.url.path.endswith("/access_tokens")
            and (installation_id is None or f"/app/installations/{installation_id}/" in r.url.path)
        ]

    def lookups(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "GET" and r.url.path.endswith("/installation")]

    def comments(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST" and r.url.path.endswith("/comments")]

    @staticmethod
    def _next(replies: list[Reply]) -> Reply:
        return replies.pop(0) if len(replies) > 1 else replies[0]

    @staticmethod
    def _error(reply: Reply, request: httpx.Request) -> httpx.Response:
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Resp):
            return reply.build(request)
        return httpx.Response(reply, json={"message": "nope"}, request=request)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        path = request.url.path
        if request.method == "POST" and path.endswith("/access_tokens"):
            inst = int(path.rstrip("/").split("/")[-2])
            replies = self.exchange.get(inst)
            if replies:
                reply = self._next(replies)
                if not (isinstance(reply, int) and reply < 300):
                    return self._error(reply, request)
            token = f"ghs_i{inst}_n{len(self.exchanges())}"
            self.issued.append(token)
            expires = datetime.fromtimestamp(T0 + 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return httpx.Response(201, json={"token": token, "expires_at": expires})
        if request.method == "GET" and path.endswith("/installation"):
            full_name = path.split("/repos/", 1)[1].removesuffix("/installation")
            if full_name not in self.lookup:
                return httpx.Response(404, json={"message": "Not Found"})
            reply = self._next(self.lookup[full_name])
            if isinstance(reply, int):
                return httpx.Response(200, json={"id": reply, "account": {"login": full_name.split("/")[0]}})
            return self._error(reply, request)
        if request.method == "POST" and path.endswith("/comments"):
            return httpx.Response(201, json={"id": 555})
        return httpx.Response(404, json={"message": "Not Found"})


def route_all_http(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[httpx.AsyncClient]:
    """Route every ``httpx.AsyncClient`` created from now on through ``handler`` so a client the
    code under test builds for itself can never reach the network. Returns those clients."""
    created: list[httpx.AsyncClient] = []
    real_init = httpx.AsyncClient.__init__

    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    return created


def make_auth(
    rsa_key: RsaKey, handler: Handler, api_url: str = API, clock: Callable[[], float] | None = None
) -> GitHubAppAuth:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GitHubAppAuth(
        issuer=ISSUER, private_key_pem=rsa_key.private_pem, api_url=api_url, http=http, clock=clock or FakeClock()
    )


# --- 1. error classification (one table for the exchange and the public classifier) -------------

RESET_IN_30 = str(int(T0) + 30)
RESET_IN_PAST = str(int(T0) - 100)
PLENTY = {"x-ratelimit-remaining": "4990", "x-ratelimit-reset": RESET_IN_30}
QUOTA_LEFT_NO_RESET = {"x-ratelimit-remaining": "4990"}

# (id, reply, expected status_code, transient, retry_after)
CLASSIFICATION_CASES: list[tuple[str, Reply, int | None, bool, float | None]] = [
    ("network-error", httpx.ConnectError("connection refused"), None, True, None),
    ("read-timeout", httpx.ReadTimeout("timed out"), None, True, None),
    ("500", Resp(500), 500, True, None),
    ("502", Resp(502), 502, True, None),
    ("503", Resp(503), 503, True, None),
    ("503-retry-after", Resp(503, {"Retry-After": "10"}), 503, True, 10.0),
    ("429-bare-defaults-to-60", Resp(429), 429, True, 60.0),
    ("429-retry-after", Resp(429, {"Retry-After": "7"}), 429, True, 7.0),
    ("429-reset", Resp(429, {"x-ratelimit-reset": RESET_IN_30}), 429, True, 30.0),
    (
        "429-retry-after-wins-over-reset",
        Resp(429, {"Retry-After": "5", "x-ratelimit-reset": RESET_IN_30}),
        429,
        True,
        5.0,
    ),
    (
        "403-ratelimit-exhausted",
        Resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": RESET_IN_30}),
        403,
        True,
        30.0,
    ),
    (
        "403-ratelimit-reset-in-past-floors-at-0",
        Resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": RESET_IN_PAST}),
        403,
        True,
        0.0,
    ),
    ("403-ratelimit-exhausted-no-reset-defaults-to-60", Resp(403, {"x-ratelimit-remaining": "0"}), 403, True, 60.0),
    ("403-secondary-retry-after", Resp(403, {"Retry-After": "60"}), 403, True, 60.0),
    ("403-plain", Resp(403), 403, False, None),
    ("403-remaining-nonzero", Resp(403, PLENTY), 403, False, None),
    ("401", Resp(401), 401, False, None),
    ("404", Resp(404), 404, False, None),
    ("422", Resp(422), 422, False, None),
    # F1: secondary rate limits are recognised by the body message, whatever the quota headers say.
    ("F1-403-secondary-message", Resp(403, QUOTA_LEFT_NO_RESET, message=SECONDARY), 403, True, 60.0),
    ("F1-429-secondary-message", Resp(429, QUOTA_LEFT_NO_RESET, message=SECONDARY), 429, True, 60.0),
    # Lead decision (c): the reset header applies to any 403/429 rate limit, quota left or not.
    ("F1-403-secondary-message-with-reset", Resp(403, PLENTY, message=SECONDARY), 403, True, 30.0),
    ("F1-429-secondary-message-with-reset", Resp(429, PLENTY, message=SECONDARY), 429, True, 30.0),
    ("F1-403-secondary-message-no-headers", Resp(403, message=SECONDARY), 403, True, 60.0),
    (
        "F1-403-primary-message-no-headers",
        Resp(403, message="API rate limit exceeded for installation ID 7."),
        403,
        True,
        60.0,
    ),
    (
        "F1-403-secondary-message-retry-after-wins",
        Resp(403, {**PLENTY, "Retry-After": "30"}, message=SECONDARY),
        403,
        True,
        30.0,
    ),
    (
        "F1-403-other-message-is-permanent",
        Resp(403, PLENTY, message="Resource not accessible by integration"),
        403,
        False,
        None,
    ),
    ("F1-403-non-json-body-is-permanent", Resp(403, PLENTY, text="<html>Forbidden</html>"), 403, False, None),
    ("F1-403-empty-body-is-permanent", Resp(403, text=""), 403, False, None),
    (
        "F1-403-rate-limit-outside-message-is-permanent",
        Resp(
            403,
            text='{"message": "Resource not accessible by integration", '
            '"documentation_url": "https://docs.github.com/rest/overview/rate limit"}',
        ),
        403,
        False,
        None,
    ),
    ("F1-404-rate-limit-message-still-permanent", Resp(404, message="rate limit"), 404, False, None),
    # Lead decision (b): only 403/429 are rate limits; a 5xx never gets the reset or the 60 s default.
    ("5xx-ratelimit-exhausted", Resp(503, {"x-ratelimit-remaining": "0"}), 503, True, None),
    (
        "5xx-ratelimit-exhausted-with-reset",
        Resp(502, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": RESET_IN_30}),
        502,
        True,
        None,
    ),
    (
        "5xx-ratelimit-exhausted-retry-after",
        Resp(503, {"x-ratelimit-remaining": "0", "Retry-After": "12"}),
        503,
        True,
        12.0,
    ),
    # F8: permanent errors never carry a retry_after, whatever headers came with them.
    ("F8-404-retry-after", Resp(404, {"retry-after": "1e9"}), 404, False, None),
    ("F8-401-retry-after", Resp(401, {"Retry-After": "5"}), 401, False, None),
    (
        "F8-422-reset",
        Resp(422, {"x-ratelimit-reset": RESET_IN_30}),
        422,
        False,
        None,
    ),
    ("F8-403-plain-with-reset", Resp(403, {"x-ratelimit-reset": RESET_IN_30}), 403, False, None),
]

HTTP_CASES = [c for c in CLASSIFICATION_CASES if isinstance(c[1], Resp)]


def assert_retry_after(actual: float | None, expected: float | None) -> None:
    if expected is None:
        assert actual is None
    else:
        assert actual == pytest.approx(expected)


@pytest.mark.parametrize(
    ("reply", "status_code", "transient", "retry_after"),
    [pytest.param(*case[1:], id=case[0]) for case in CLASSIFICATION_CASES],
)
async def test_exchange_error_is_classified(
    rsa_key: RsaKey, reply: Reply, status_code: int | None, transient: bool, retry_after: float | None
) -> None:
    gh = FakeGitHub()
    gh.exchange[7] = [reply]
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.installation_token(7)
    assert exc.value.status_code == status_code
    assert exc.value.transient is transient
    assert_retry_after(exc.value.retry_after, retry_after)


@pytest.mark.parametrize(
    ("reply", "status_code", "transient", "retry_after"),
    [pytest.param(*case[1:], id=case[0]) for case in HTTP_CASES],
)
def test_classify_response_public_classifier(
    reply: Resp, status_code: int, transient: bool, retry_after: float | None
) -> None:
    result = classify_response(reply.build(), now=T0)
    assert result.status_code == status_code
    assert result.transient is transient
    assert_retry_after(result.retry_after, retry_after)


def test_classify_response_result_is_frozen() -> None:
    result = classify_response(Resp(502).build(), now=T0)
    with pytest.raises((FrozenInstanceError, AttributeError, TypeError, ValueError)):
        result.transient = False  # type: ignore[misc]


def test_classify_response_reset_is_relative_to_now() -> None:
    response = Resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": RESET_IN_30}).build()
    assert classify_response(response, now=T0 + 20).retry_after == pytest.approx(10.0)


@pytest.mark.parametrize("reply", [pytest.param(case[1], id=case[0]) for case in HTTP_CASES])
async def test_classify_response_agrees_with_auth_error(rsa_key: RsaKey, reply: Resp) -> None:
    gh = FakeGitHub()
    gh.exchange[7] = [reply]
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.installation_token(7)
    result = classify_response(reply.build(), now=T0)
    assert (result.status_code, result.transient, result.retry_after) == (
        exc.value.status_code,
        exc.value.transient,
        exc.value.retry_after,
    )


async def test_retry_after_from_ratelimit_reset_uses_the_injected_clock(rsa_key: RsaKey) -> None:
    gh = FakeGitHub()
    gh.exchange[7] = [Resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": RESET_IN_30})]
    auth = make_auth(rsa_key, gh, clock=FakeClock(T0 + 20))
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.installation_token(7)
    assert exc.value.retry_after == pytest.approx(10.0)


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(Resp(401), id="401"),
        pytest.param(Resp(403), id="403"),
        pytest.param(Resp(403, message=SECONDARY), id="403-secondary"),
        pytest.param(Resp(404), id="404"),
        pytest.param(Resp(422), id="422"),
        pytest.param(Resp(500), id="500"),
        pytest.param(Resp(502), id="502"),
        pytest.param(Resp(429), id="429"),
        pytest.param(Resp(403, {"x-ratelimit-remaining": "0"}), id="403-ratelimit"),
        pytest.param(httpx.ConnectError("boom"), id="network"),
    ],
)
async def test_exchange_error_message_has_no_secret_material(rsa_key: RsaKey, reply: Reply) -> None:
    gh = FakeGitHub()
    gh.exchange[7] = [reply]
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.installation_token(7)
    message = str(exc.value) + repr(exc.value)
    (req,) = gh.exchanges(7)
    sent_jwt = req.headers["Authorization"].removeprefix("Bearer ")
    assert sent_jwt and sent_jwt not in message
    assert "eyJ" not in message  # no JWT of any vintage
    assert pem_body_fragment(rsa_key.private_pem) not in message
    assert "PRIVATE KEY" not in message


# --- 2. single-flight on failure, and cancellation -----------------------------------------------


async def test_concurrent_failures_share_one_exchange(rsa_key: RsaKey) -> None:
    gh = FakeGitHub(delay=0.05)
    gh.exchange[1] = [502]
    auth = make_auth(rsa_key, gh)
    results = await asyncio.gather(*(auth.installation_token(1) for _ in range(5)), return_exceptions=True)
    assert len(gh.exchanges(1)) == 1
    errors = [r for r in results if isinstance(r, GitHubAppAuthError)]
    assert len(errors) == 5, results
    assert {e.status_code for e in errors} == {502}
    assert {e.transient for e in errors} == {True}


async def test_concurrent_non_transient_failure_also_single_flight(rsa_key: RsaKey) -> None:
    gh = FakeGitHub(delay=0.05)
    gh.exchange[1] = [404]
    auth = make_auth(rsa_key, gh)
    results = await asyncio.gather(*(auth.installation_token(1) for _ in range(5)), return_exceptions=True)
    assert len(gh.exchanges(1)) == 1
    errors = [r for r in results if isinstance(r, GitHubAppAuthError)]
    assert len(errors) == 5, results
    assert {(e.status_code, e.transient) for e in errors} == {(404, False)}


async def test_failure_is_not_cached_later_call_exchanges_afresh(rsa_key: RsaKey) -> None:
    gh = FakeGitHub(delay=0.05)
    gh.exchange[1] = [502]
    auth = make_auth(rsa_key, gh)
    await asyncio.gather(*(auth.installation_token(1) for _ in range(5)), return_exceptions=True)
    gh.exchange[1] = [201]
    gh.delay = 0
    token = await asyncio.wait_for(auth.installation_token(1), timeout=2)
    assert token.startswith("ghs_i1_")
    assert len(gh.exchanges(1)) == 2
    assert await auth.installation_token(1) == token  # and the success is cached


async def test_failure_of_one_installation_does_not_affect_another(rsa_key: RsaKey) -> None:
    gh = FakeGitHub(delay=0.05)
    gh.exchange[1] = [502]
    auth = make_auth(rsa_key, gh)
    results = await asyncio.gather(
        *(auth.installation_token(1) for _ in range(5)),
        auth.installation_token(2),
        return_exceptions=True,
    )
    assert all(isinstance(r, GitHubAppAuthError) for r in results[:5])
    other = results[5]
    assert isinstance(other, str) and other.startswith("ghs_i2_")
    assert len(gh.exchanges(1)) == 1
    assert len(gh.exchanges(2)) == 1


async def test_cancelled_exchange_lets_waiters_do_one_fresh_exchange(rsa_key: RsaKey) -> None:
    gh = FakeGitHub()
    started = asyncio.Event()
    never = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if not started.is_set():  # the first exchange hangs until its task is cancelled
            started.set()
            gh.requests.append(request)
            await never.wait()
        return await gh(request)

    auth = make_auth(rsa_key, handler)
    first = asyncio.create_task(auth.installation_token(1))
    await asyncio.wait_for(started.wait(), timeout=2)
    waiters = [asyncio.create_task(auth.installation_token(1)) for _ in range(2)]
    await asyncio.sleep(0.02)  # let both waiters block behind the in-flight exchange
    assert not any(w.done() for w in waiters)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    tokens = await asyncio.wait_for(asyncio.gather(*waiters), timeout=2)
    assert len(gh.exchanges(1)) == 2  # the cancelled one plus exactly one fresh exchange
    assert tokens[0] == tokens[1] and tokens[0].startswith("ghs_i1_")
    # No stale failure (or cancellation) is left behind: the token is cached and later calls work.
    assert await asyncio.wait_for(auth.installation_token(1), timeout=2) == tokens[0]
    assert len(gh.exchanges(1)) == 2
    auth.invalidate(1)
    assert (await asyncio.wait_for(auth.installation_token(1), timeout=2)).startswith("ghs_i1_")
    assert len(gh.exchanges(1)) == 3


# --- 3. find_repo_installation -------------------------------------------------------------------


async def test_find_repo_installation_uses_app_jwt_and_returns_id(rsa_key: RsaKey) -> None:
    gh = FakeGitHub()
    gh.lookup["o/r"] = [4242]
    auth = make_auth(rsa_key, gh)
    assert await auth.find_repo_installation("o/r") == 4242
    (req,) = gh.requests
    assert req.method == "GET"
    assert str(req.url) == f"{API}/repos/o/r/installation"
    scheme, _, token = req.headers["Authorization"].partition(" ")
    assert scheme == "Bearer"
    assert not token.startswith("ghs_")
    assert decode(token, rsa_key)["iss"] == ISSUER


async def test_find_repo_installation_404_is_not_transient(rsa_key: RsaKey) -> None:
    gh = FakeGitHub()
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.find_repo_installation("o/missing")
    assert exc.value.status_code == 404
    assert exc.value.transient is False
    assert exc.value.retry_after is None


@pytest.mark.parametrize(
    ("reply", "status_code", "transient"),
    [
        pytest.param(httpx.ConnectError("down"), None, True, id="network"),
        pytest.param(Resp(502), 502, True, id="502"),
        pytest.param(Resp(429), 429, True, id="429"),
        pytest.param(Resp(403, PLENTY, message=SECONDARY), 403, True, id="403-secondary"),
        pytest.param(Resp(401), 401, False, id="401"),
        pytest.param(Resp(403), 403, False, id="403-plain"),
    ],
)
async def test_find_repo_installation_errors_are_classified_like_the_exchange(
    rsa_key: RsaKey, reply: Reply, status_code: int | None, transient: bool
) -> None:
    gh = FakeGitHub()
    gh.lookup["o/r"] = [reply]
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.find_repo_installation("o/r")
    assert (exc.value.status_code, exc.value.transient) == (status_code, transient)


@pytest.mark.parametrize(
    ("reply", "retry_after"),
    [
        pytest.param(Resp(429, {"Retry-After": "7"}), 7.0, id="429-retry-after"),
        pytest.param(Resp(503, {"Retry-After": "10"}), 10.0, id="503-retry-after"),
        pytest.param(Resp(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": RESET_IN_30}), 30.0, id="403-reset"),
        pytest.param(Resp(429, {"x-ratelimit-reset": RESET_IN_30}), 30.0, id="429-reset"),
        pytest.param(Resp(403, QUOTA_LEFT_NO_RESET, message=SECONDARY), 60.0, id="403-secondary-default"),
        pytest.param(Resp(429), 60.0, id="429-bare-default"),
        pytest.param(Resp(403, PLENTY, message=SECONDARY), 30.0, id="403-secondary-reset"),
        pytest.param(Resp(404, {"Retry-After": "5"}), None, id="404-permanent"),
    ],
)
async def test_find_repo_installation_sets_retry_after_like_the_exchange(
    rsa_key: RsaKey, reply: Resp, retry_after: float | None
) -> None:
    gh = FakeGitHub()
    gh.lookup["o/r"] = [reply]
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await auth.find_repo_installation("o/r")
    assert_retry_after(exc.value.retry_after, retry_after)


@pytest.mark.parametrize("full_name", ["a", "a/b/c", "../x", "a/..", "", "./x", "a/", "/b"])
async def test_find_repo_installation_rejects_invalid_names_without_a_request(rsa_key: RsaKey, full_name: str) -> None:
    gh = FakeGitHub()
    auth = make_auth(rsa_key, gh)
    with pytest.raises(ValueError):
        await auth.find_repo_installation(full_name)
    assert gh.requests == []


@pytest.mark.parametrize("api_url", ["https://ghe.example.com/api/v3", "https://ghe.example.com/api/v3/"])
async def test_find_repo_installation_respects_ghe_api_url_path(rsa_key: RsaKey, api_url: str) -> None:
    gh = FakeGitHub()
    gh.lookup["o/r"] = [9001]
    auth = make_auth(rsa_key, gh, api_url=api_url)
    assert await auth.find_repo_installation("o/r") == 9001
    (req,) = gh.requests
    assert str(req.url) == "https://ghe.example.com/api/v3/repos/o/r/installation"


# --- 4. services.github_access -------------------------------------------------------------------


async def stored_installation_id(sessionmaker: async_sessionmaker[AsyncSession], repo_id: int) -> int | None:
    async with sessionmaker() as fresh:
        stmt = select(Repository.installation_id).where(Repository.id == repo_id)
        value: int | None = (await fresh.execute(stmt)).scalar_one()
        return value


async def test_installation_for_returns_stored_id_without_http(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository
) -> None:
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    auth = make_auth(rsa_key, gh)
    assert await installation_for(session, repo, auth) == 111
    assert gh.requests == []


async def test_installation_for_looks_up_and_flushes_without_committing(
    rsa_key: RsaKey,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
) -> None:
    assert repo.installation_id is None
    gh = FakeGitHub()
    gh.lookup["acme/shop"] = [222]
    auth = make_auth(rsa_key, gh)
    assert await installation_for(session, repo, auth) == 222
    assert repo.installation_id == 222
    assert len(gh.lookups()) == 1
    assert gh.lookups()[0].url.path == "/repos/acme/shop/installation"
    assert repo not in session.dirty  # flushed
    await session.commit()  # the caller owns the transaction
    assert await stored_installation_id(sessionmaker, repo.id) == 222


async def test_installation_for_does_not_commit_by_itself(
    rsa_key: RsaKey,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
) -> None:
    gh = FakeGitHub()
    gh.lookup["acme/shop"] = [222]
    auth = make_auth(rsa_key, gh)
    repo_id = repo.id
    await installation_for(session, repo, auth)
    await session.rollback()  # had the function committed, 222 would survive this
    assert await stored_installation_id(sessionmaker, repo_id) is None


async def test_installation_for_lookup_404_raises_and_leaves_id_unset(
    rsa_key: RsaKey,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
) -> None:
    gh = FakeGitHub()  # no lookup entry: 404
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await installation_for(session, repo, auth)
    assert exc.value.status_code == 404
    assert repo.installation_id is None
    await session.commit()
    assert await stored_installation_id(sessionmaker, repo.id) is None


async def test_client_for_returns_client_that_sends_the_installation_token(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    client = await client_for(session, repo, auth)
    assert isinstance(client, GitHubClient)
    assert await client.create_issue_comment("acme/shop", 7, "hello") == 555
    (call,) = gh.comments()
    assert call.url.host == "api.github.com"
    assert call.headers["Authorization"] == f"Bearer {gh.issued[-1]}"
    assert gh.issued[-1].startswith("ghs_i111_")
    assert gh.lookups() == []
    await client.aclose()


async def test_client_for_injected_http_is_used_and_left_open(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: a shared pool passed in is used for API calls and is not the client's to close."""
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    auth = make_auth(rsa_key, gh)
    shared_requests: list[httpx.Request] = []

    async def shared_handler(request: httpx.Request) -> httpx.Response:
        shared_requests.append(request)
        return await gh(request)

    shared = httpx.AsyncClient(transport=httpx.MockTransport(shared_handler))
    stray: list[httpx.Request] = []

    def stray_handler(request: httpx.Request) -> httpx.Response:
        stray.append(request)
        return httpx.Response(599)

    route_all_http(monkeypatch, stray_handler)  # any pool the code makes for itself is a bug here
    async with await client_for(session, repo, auth, http=shared) as client:
        assert await client.create_issue_comment("acme/shop", 7, "hello") == 555
    assert [r.url.path for r in shared_requests] == ["/repos/acme/shop/issues/7/comments"]
    assert shared_requests[0].headers["Authorization"].startswith("Bearer ghs_i111_")
    assert stray == []
    assert not shared.is_closed
    await shared.aclose()


async def test_client_for_without_http_owns_and_closes_its_pool(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: with no pool injected, the client makes one and ``async with`` closes it."""
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    auth = make_auth(rsa_key, gh)  # created before patching: not one of ``created``
    created = route_all_http(monkeypatch, gh)
    async with await client_for(session, repo, auth) as client:
        assert await client.create_issue_comment("acme/shop", 7, "hello") == 555
        assert created, "the client should create its own pool"
        assert not any(c.is_closed for c in created)
    assert all(c.is_closed for c in created)
    assert len(gh.comments()) == 1


async def test_client_for_resolves_missing_installation_first(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGitHub()
    gh.lookup["acme/shop"] = [333]
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    client = await client_for(session, repo, auth)
    assert repo.installation_id == 333
    assert await client.create_issue_comment("acme/shop", 7, "hi") == 555
    assert gh.issued[-1].startswith("ghs_i333_")
    await client.aclose()


async def test_client_for_recovers_from_stale_installation_id(
    rsa_key: RsaKey,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    gh.exchange[111] = [404]
    gh.lookup["acme/shop"] = [222]
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    client = await client_for(session, repo, auth)
    assert repo.installation_id == 222
    assert len(gh.lookups()) == 1
    assert len(gh.exchanges(222)) == 1
    assert await client.create_issue_comment("acme/shop", 7, "hello") == 555
    assert gh.comments()[-1].headers["Authorization"].startswith("Bearer ghs_i222_")
    await session.commit()
    assert await stored_installation_id(sessionmaker, repo.id) == 222
    await client.aclose()


async def test_client_for_stale_recovery_happens_only_once(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    gh.exchange[111] = [404]
    gh.exchange[222] = [404]
    gh.lookup["acme/shop"] = [222]
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await client_for(session, repo, auth)
    assert exc.value.status_code == 404
    assert len(gh.lookups()) == 1
    assert len(gh.exchanges(111)) == 1
    assert len(gh.exchanges(222)) == 1


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(Resp(502), id="502"),
        pytest.param(httpx.ConnectError("down"), id="network"),
        pytest.param(Resp(403, PLENTY, message=SECONDARY), id="403-secondary"),
    ],
)
async def test_client_for_failed_relookup_keeps_the_stored_id(
    rsa_key: RsaKey,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    reply: Reply,
) -> None:
    """F6: a stale-looking id is only replaced once a new one is known; a failed re-lookup must
    not leave the repo with no installation at all."""
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    gh.exchange[111] = [404]
    gh.lookup["acme/shop"] = [reply]
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await client_for(session, repo, auth)
    assert exc.value.transient is True
    assert len(gh.lookups()) == 1
    await session.commit()
    assert repo.installation_id == 111
    assert await stored_installation_id(sessionmaker, repo.id) == 111


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(Resp(502), id="502"),
        pytest.param(Resp(503), id="503"),
        pytest.param(Resp(429), id="429"),
        pytest.param(Resp(403, PLENTY, message=SECONDARY), id="403-secondary"),
        pytest.param(httpx.ConnectError("down"), id="network"),
    ],
)
async def test_client_for_transient_exchange_failure_propagates_without_relookup(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> None:
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    gh.exchange[111] = [reply]
    gh.lookup["acme/shop"] = [222]
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    with pytest.raises(GitHubAppAuthError) as exc:
        await client_for(session, repo, auth)
    assert exc.value.transient is True
    assert gh.lookups() == []
    assert repo.installation_id == 111


async def test_client_for_logs_stale_installation_without_tokens(
    rsa_key: RsaKey, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.installation_id = 111
    await session.commit()
    gh = FakeGitHub()
    gh.exchange[111] = [404]
    gh.lookup["acme/shop"] = [222]
    route_all_http(monkeypatch, gh)
    auth = make_auth(rsa_key, gh)
    with capture_logs() as logs:
        async with await client_for(session, repo, auth) as client:
            await client.create_issue_comment("acme/shop", 7, "hello")
    assert [e for e in logs if e.get("event") == "github.installation_stale"], logs
    sent_jwts = [
        r.headers["Authorization"].removeprefix("Bearer ")
        for r in gh.requests
        if "/access_tokens" in r.url.path or r.url.path.endswith("/installation")
    ]
    secrets = [*gh.issued, *sent_jwts, pem_body_fragment(rsa_key.private_pem)]
    assert gh.issued and sent_jwts
    for event in logs:
        rendered = repr(event)
        for secret in secrets:
            assert secret not in rendered
        assert "ghs_" not in rendered
        assert "eyJ" not in rendered
