"""GitHub App authentication (ADR-0010): App JWT -> installation token, caching, refresh,
concurrency, 401 retry in ``GitHubClient``, settings, and ``Repository.installation_id`` intake.

Written test-first from the requirements. All HTTP goes through ``httpx.MockTransport``.
"""

import asyncio
import importlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from odin.agents.protocols import ContextVerdict
from odin.config import Settings
from odin.db.models import Repository, Task, TaskEvent
from odin.domain.states import TaskState
from odin.github.client import IssueComment, IssueSnapshot
from odin.main import create_app
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import run_context_validation, trusted_view
from tests.conftest import API_TOKEN, WEBHOOK_SECRET, FakeGitHub, comment_payload, issue_payload, send_webhook

# --- helpers & fixtures -------------------------------------------------------------------------

T0 = datetime(2026, 12, 2, 19, 0, 0, tzinfo=UTC).timestamp()  # "now" for most tests
EXPIRES_AT = "2026-12-02T20:00:00Z"  # one hour after T0
FIVE_MIN = 5 * 60
ISSUER = "Iv23liTestClientId"


def app_auth() -> ModuleType:
    """Imported lazily so each test reports individually while the module is being written."""
    return importlib.import_module("odin.github.app_auth")


def jwt_mod() -> Any:
    return pytest.importorskip("jwt", reason="pyjwt[crypto] not installed")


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
    pytest.importorskip("cryptography", reason="cryptography (via pyjwt[crypto]) not installed")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,  # "BEGIN RSA PRIVATE KEY", as GitHub issues it
        serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return RsaKey(private_pem, public_pem)


def pem_body_fragment(pem: str) -> str:
    """A distinctive chunk of the base64 key material (not the BEGIN/END armour)."""
    return pem.splitlines()[5]


class TokenServer:
    """Fake ``POST /app/installations/{id}/access_tokens``. Issues ``ghs_i<id>_n<k>`` tokens."""

    def __init__(
        self,
        expires_at: str | None = None,
        status: int = 201,
        delay: float = 0.0,
        body: dict[str, Any] | None = None,
    ) -> None:
        self.expires_at = expires_at  # None: one hour after the auth's clock, like real GitHub
        self.clock: FakeClock = FakeClock()
        self.status = status
        self.delay = delay
        self.body = body
        self.requests: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status >= 300:
            return httpx.Response(self.status, json={"message": "Bad credentials"})
        if self.body is not None:
            return httpx.Response(self.status, json=self.body)
        installation = request.url.path.rstrip("/").split("/")[-2]
        token = f"ghs_i{installation}_n{len(self.requests)}"
        expires_at = self.expires_at or datetime.fromtimestamp(self.clock() + 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return httpx.Response(self.status, json={"token": token, "expires_at": expires_at})

    def count(self, installation_id: int | None = None) -> int:
        if installation_id is None:
            return len(self.requests)
        return sum(f"/app/installations/{installation_id}/" in r.url.path for r in self.requests)


def make_auth(
    rsa_key: RsaKey,
    server: TokenServer | None = None,
    clock: FakeClock | None = None,
    api_url: str = "https://api.github.com",
    issuer: str = ISSUER,
) -> tuple[Any, TokenServer, FakeClock]:
    server = server or TokenServer()
    clock = clock or FakeClock()
    server.clock = clock
    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    auth = app_auth().GitHubAppAuth(
        issuer=issuer, private_key_pem=rsa_key.private_pem, api_url=api_url, http=http, clock=clock
    )
    return auth, server, clock


def decode(token: str, rsa_key: RsaKey) -> dict[str, Any]:
    jwt = jwt_mod()
    return cast(
        dict[str, Any],
        jwt.decode(
            token,
            rsa_key.public_pem,
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False, "verify_nbf": False},
        ),
    )


def app_settings(**overrides: Any) -> Settings:
    """Settings isolated from the developer's ``.env`` (never read it in tests)."""
    base: dict[str, Any] = {"database_url": "sqlite+aiosqlite://"}
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def install_mock_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.AsyncClient]:
    """Route every ``httpx.AsyncClient`` created from now on through ``handler``; return them."""
    created: list[httpx.AsyncClient] = []
    real_init = httpx.AsyncClient.__init__

    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    return created


@pytest.fixture(autouse=True)
def _no_github_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ODIN_GITHUB_APP_ID",
        "ODIN_GITHUB_APP_CLIENT_ID",
        "ODIN_GITHUB_APP_PRIVATE_KEY_PATH",
        "ODIN_GITHUB_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)


# --- App JWT ------------------------------------------------------------------------------------


def test_app_jwt_is_rs256_signed_with_github_clock_skew_claims(rsa_key: RsaKey) -> None:
    jwt = jwt_mod()
    auth, _, _ = make_auth(rsa_key, clock=FakeClock(T0 + 0.9))  # fractional seconds are truncated
    token = auth.app_jwt()
    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = decode(token, rsa_key)
    assert claims["iat"] == int(T0) - 60
    assert claims["exp"] == int(T0) + 540
    assert claims["iss"] == ISSUER


def test_app_jwt_rejected_by_a_different_public_key(rsa_key: RsaKey) -> None:
    jwt = jwt_mod()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    auth, _, _ = make_auth(rsa_key)
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(auth.app_jwt(), other, algorithms=["RS256"], options={"verify_exp": False})


def test_app_jwt_is_valid_against_real_time_when_using_default_clock(rsa_key: RsaKey) -> None:
    """With the default clock the JWT must pass PyJWT's own exp/iat checks right now."""
    jwt = jwt_mod()
    auth = app_auth().GitHubAppAuth(issuer=ISSUER, private_key_pem=rsa_key.private_pem)
    claims = jwt.decode(auth.app_jwt(), rsa_key.public_pem, algorithms=["RS256"], issuer=ISSUER)
    assert claims["exp"] - claims["iat"] == 600  # GitHub's 10-minute maximum


def test_app_jwt_follows_the_injected_clock(rsa_key: RsaKey) -> None:
    auth, _, clock = make_auth(rsa_key)
    first = decode(auth.app_jwt(), rsa_key)
    clock.now += 1000
    second = decode(auth.app_jwt(), rsa_key)
    assert second["iat"] == first["iat"] + 1000


def test_garbage_private_key_raises_app_auth_error_without_echoing_it() -> None:
    mod = app_auth()
    garbage = "-----BEGIN RSA PRIVATE KEY-----\nTOTALLYSECRETBUTNOTAKEY\n-----END RSA PRIVATE KEY-----\n"
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        auth = mod.GitHubAppAuth(issuer=ISSUER, private_key_pem=garbage)
        auth.app_jwt()  # either construction or signing may reject it
    assert "TOTALLYSECRETBUTNOTAKEY" not in str(exc.value)


def test_app_auth_error_is_a_runtime_error() -> None:
    assert issubclass(app_auth().GitHubAppAuthError, RuntimeError)


# --- installation token exchange ----------------------------------------------------------------


async def test_token_exchange_posts_to_installation_endpoint_with_app_jwt(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    token = await auth.installation_token(42)
    assert token == "ghs_i42_n1"
    (req,) = server.requests
    assert req.method == "POST"
    assert str(req.url) == "https://api.github.com/app/installations/42/access_tokens"
    scheme, _, jwt_token = req.headers["Authorization"].partition(" ")
    assert scheme == "Bearer"
    assert decode(jwt_token, rsa_key)["iss"] == ISSUER


@pytest.mark.parametrize("api_url", ["https://ghe.example.com/api/v3", "https://ghe.example.com/api/v3/"])
async def test_token_exchange_respects_custom_api_url_with_path(rsa_key: RsaKey, api_url: str) -> None:
    auth, server, _ = make_auth(rsa_key, api_url=api_url)
    await auth.installation_token(7)
    assert str(server.requests[0].url) == "https://ghe.example.com/api/v3/app/installations/7/access_tokens"


async def test_installation_token_is_cached(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    assert await auth.installation_token(1) == await auth.installation_token(1)
    assert server.count() == 1


async def test_token_reused_while_more_than_five_minutes_remain(rsa_key: RsaKey) -> None:
    auth, server, clock = make_auth(rsa_key)
    first = await auth.installation_token(1)
    clock.now = T0 + 3600 - FIVE_MIN - 1  # 5m01s left
    assert await auth.installation_token(1) == first
    assert server.count() == 1


async def test_token_refreshed_when_less_than_five_minutes_remain(rsa_key: RsaKey) -> None:
    auth, server, clock = make_auth(rsa_key)
    first = await auth.installation_token(1)
    clock.now = T0 + 3600 - FIVE_MIN + 1  # 4m59s left
    second = await auth.installation_token(1)
    assert second != first
    assert server.count() == 2
    # and the refreshed token is itself cached
    assert await auth.installation_token(1) == second
    assert server.count() == 2


async def test_token_at_exactly_five_minutes_left_is_still_reused(rsa_key: RsaKey) -> None:
    """Requirement: "reused until < 5 minutes remain". Exactly 5:00 left is not < 5 minutes."""
    auth, server, clock = make_auth(rsa_key)
    first = await auth.installation_token(1)
    clock.now = T0 + 3600 - FIVE_MIN
    assert await auth.installation_token(1) == first
    assert server.count() == 1


async def test_expired_token_is_never_returned(rsa_key: RsaKey) -> None:
    auth, server, clock = make_auth(rsa_key)
    first = await auth.installation_token(1)
    clock.now = T0 + 7200
    assert await auth.installation_token(1) != first
    assert server.count() == 2


async def test_token_already_near_expiry_on_arrival_is_refetched_next_call(rsa_key: RsaKey) -> None:
    """A token that arrives with < 5 minutes left must not be cached as fresh."""
    server = TokenServer(expires_at="2026-12-02T19:03:00Z")  # 3 minutes after T0
    auth, server, _ = make_auth(rsa_key, server=server)
    await auth.installation_token(1)
    await auth.installation_token(1)
    assert server.count() == 2


@pytest.mark.parametrize("expires_at", ["2026-12-02T20:00:00Z", "2026-12-02T20:00:00+00:00", "2026-12-02T20:00:00"])
async def test_expires_at_parsed_as_utc_in_all_iso_forms(rsa_key: RsaKey, expires_at: str) -> None:
    """GitHub sends ``Z``; ``+00:00`` and a naive timestamp must be read as UTC too, not local time."""
    auth, server, clock = make_auth(rsa_key, server=TokenServer(expires_at=expires_at))
    await auth.installation_token(1)
    clock.now = T0 + 3600 - FIVE_MIN - 60  # 6 minutes left -> reuse
    await auth.installation_token(1)
    assert server.count() == 1
    clock.now = T0 + 3600 - FIVE_MIN + 60  # 4 minutes left -> refresh
    await auth.installation_token(1)
    assert server.count() == 2


async def test_each_installation_has_its_own_cache_entry(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    a = await auth.installation_token(1)
    b = await auth.installation_token(2)
    assert a != b
    assert await auth.installation_token(1) == a
    assert await auth.installation_token(2) == b
    assert server.count(1) == 1 and server.count(2) == 1


async def test_invalidate_forces_refetch_only_for_that_installation(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    a1 = await auth.installation_token(1)
    b1 = await auth.installation_token(2)
    auth.invalidate(1)
    assert await auth.installation_token(1) != a1
    assert await auth.installation_token(2) == b1
    assert server.count(1) == 2 and server.count(2) == 1


def test_invalidate_unknown_installation_is_a_no_op(rsa_key: RsaKey) -> None:
    auth, _, _ = make_auth(rsa_key)
    auth.invalidate(999)  # must not raise


async def test_concurrent_callers_share_one_token_request(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key, server=TokenServer(delay=0.05))
    tokens = await asyncio.gather(*(auth.installation_token(1) for _ in range(10)))
    assert len(set(tokens)) == 1
    assert server.count() == 1


async def test_concurrent_refresh_after_expiry_is_also_single_flight(rsa_key: RsaKey) -> None:
    auth, server, clock = make_auth(rsa_key, server=TokenServer(delay=0.05))
    await auth.installation_token(1)
    clock.now = T0 + 3600
    tokens = await asyncio.gather(*(auth.installation_token(1) for _ in range(10)))
    assert len(set(tokens)) == 1
    assert server.count() == 2


async def test_concurrent_callers_for_different_installations_each_get_their_own_token(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key, server=TokenServer(delay=0.05))
    tokens = await asyncio.gather(*(auth.installation_token(i % 2 + 1) for i in range(10)))
    assert {t.split("_n")[0] for t in tokens} == {"ghs_i1", "ghs_i2"}
    assert server.count(1) == 1 and server.count(2) == 1


@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
async def test_non_2xx_exchange_raises_without_leaking_jwt_or_key(rsa_key: RsaKey, status: int) -> None:
    mod = app_auth()
    auth, server, _ = make_auth(rsa_key, server=TokenServer(status=status))
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        await auth.installation_token(42)
    sent_jwt = server.requests[0].headers["Authorization"].removeprefix("Bearer ")
    text = f"{exc.value!s} {exc.value!r}"
    assert sent_jwt not in text
    for part in sent_jwt.split("."):  # not even the signature or claims segment
        assert part not in text
    assert pem_body_fragment(rsa_key.private_pem) not in text


async def test_failed_exchange_is_not_cached_and_next_call_retries(rsa_key: RsaKey) -> None:
    mod = app_auth()
    server = TokenServer(status=500)
    auth, server, _ = make_auth(rsa_key, server=server)
    with pytest.raises(mod.GitHubAppAuthError):
        await auth.installation_token(1)
    server.status = 201
    assert (await auth.installation_token(1)).startswith("ghs_i1_")
    assert server.count() == 2


async def test_concurrent_callers_all_see_the_failure_and_lock_is_released(rsa_key: RsaKey) -> None:
    mod = app_auth()
    auth, server, _ = make_auth(rsa_key, server=TokenServer(status=500, delay=0.05))
    results = await asyncio.gather(*(auth.installation_token(1) for _ in range(5)), return_exceptions=True)
    assert all(isinstance(r, mod.GitHubAppAuthError) for r in results)
    server.status = 201
    server.delay = 0
    assert (await asyncio.wait_for(auth.installation_token(1), timeout=2)).startswith("ghs_i1_")


@pytest.mark.parametrize(
    "body",
    [{}, {"token": "ghs_x"}, {"expires_at": EXPIRES_AT}, {"token": "ghs_x", "expires_at": "not-a-date"}],
)
async def test_malformed_2xx_exchange_response_raises_app_auth_error(rsa_key: RsaKey, body: dict[str, Any]) -> None:
    """Not explicit in the requirements; a KeyError/ValueError escaping would be a worse contract."""
    mod = app_auth()
    auth, _, _ = make_auth(rsa_key, server=TokenServer(body=body))
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        await auth.installation_token(1)
    assert "ghs_x" not in str(exc.value)


async def test_network_error_during_exchange_raises_app_auth_error(rsa_key: RsaKey) -> None:
    mod = app_auth()

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    auth = mod.GitHubAppAuth(
        issuer=ISSUER,
        private_key_pem=rsa_key.private_pem,
        http=httpx.AsyncClient(transport=httpx.MockTransport(boom)),
        clock=FakeClock(),
    )
    with pytest.raises(mod.GitHubAppAuthError):  # a raw httpx.TransportError must not escape
        await auth.installation_token(1)


async def test_repr_contains_no_key_material_or_tokens(rsa_key: RsaKey) -> None:
    auth, _, _ = make_auth(rsa_key)
    token = await auth.installation_token(1)
    jwt_token = auth.app_jwt()
    for text in (repr(auth), str(auth)):
        assert "PRIVATE KEY" not in text
        assert pem_body_fragment(rsa_key.private_pem) not in text
        assert token not in text
        assert jwt_token.split(".")[2] not in text


# --- from_settings ------------------------------------------------------------------------------


@pytest.fixture
def pem_file(tmp_path: Path, rsa_key: RsaKey) -> Path:
    path = tmp_path / "github-app.pem"
    path.write_text(rsa_key.private_pem)
    return path


def test_from_settings_prefers_client_id_over_app_id(pem_file: Path, rsa_key: RsaKey) -> None:
    settings = app_settings(
        github_app_id="6026421", github_app_client_id=ISSUER, github_app_private_key_path=str(pem_file)
    )
    auth = app_auth().GitHubAppAuth.from_settings(settings)
    assert decode(auth.app_jwt(), rsa_key)["iss"] == ISSUER


def test_from_settings_falls_back_to_app_id(pem_file: Path, rsa_key: RsaKey) -> None:
    settings = app_settings(github_app_id="6026421", github_app_private_key_path=str(pem_file))
    auth = app_auth().GitHubAppAuth.from_settings(settings)
    assert str(decode(auth.app_jwt(), rsa_key)["iss"]) == "6026421"


def test_from_settings_treats_empty_client_id_as_missing(pem_file: Path, rsa_key: RsaKey) -> None:
    settings = app_settings(github_app_id="6026421", github_app_client_id="", github_app_private_key_path=str(pem_file))
    auth = app_auth().GitHubAppAuth.from_settings(settings)
    assert str(decode(auth.app_jwt(), rsa_key)["iss"]) == "6026421"


def test_from_settings_reads_settings_from_odin_env_vars(
    monkeypatch: pytest.MonkeyPatch, pem_file: Path, rsa_key: RsaKey
) -> None:
    monkeypatch.setenv("ODIN_GITHUB_APP_ID", "6026421")
    monkeypatch.setenv("ODIN_GITHUB_APP_CLIENT_ID", ISSUER)
    monkeypatch.setenv("ODIN_GITHUB_APP_PRIVATE_KEY_PATH", str(pem_file))
    settings = app_settings()
    assert str(settings.github_app_id) == "6026421"
    assert settings.github_app_client_id == ISSUER
    assert str(settings.github_app_private_key_path) == str(pem_file)
    auth = app_auth().GitHubAppAuth.from_settings(settings)
    assert decode(auth.app_jwt(), rsa_key)["iss"] == ISSUER


def test_from_settings_missing_issuer_raises_and_names_the_setting(pem_file: Path) -> None:
    mod = app_auth()
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        mod.GitHubAppAuth.from_settings(app_settings(github_app_private_key_path=str(pem_file)))
    msg = str(exc.value).lower()
    assert "github_app_client_id" in msg or "github_app_id" in msg


def test_from_settings_missing_key_path_raises_and_names_the_setting() -> None:
    mod = app_auth()
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        mod.GitHubAppAuth.from_settings(app_settings(github_app_client_id=ISSUER))
    assert "github_app_private_key_path" in str(exc.value).lower()


def test_from_settings_nonexistent_key_file_raises_and_names_the_setting(tmp_path: Path) -> None:
    mod = app_auth()
    settings = app_settings(github_app_client_id=ISSUER, github_app_private_key_path=str(tmp_path / "missing.pem"))
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        mod.GitHubAppAuth.from_settings(settings)
    assert "github_app_private_key_path" in str(exc.value).lower()


def test_from_settings_key_path_is_a_directory_raises(tmp_path: Path) -> None:
    mod = app_auth()
    settings = app_settings(github_app_client_id=ISSUER, github_app_private_key_path=str(tmp_path))
    with pytest.raises(mod.GitHubAppAuthError):
        mod.GitHubAppAuth.from_settings(settings)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not a pem at all SUPERSECRETGARBAGE",
        "-----BEGIN RSA PRIVATE KEY-----\nSUPERSECRETGARBAGE\n-----END RSA PRIVATE KEY-----\n",
        "-----BEGIN CERTIFICATE-----\nSUPERSECRETGARBAGE\n-----END CERTIFICATE-----\n",
    ],
)
def test_from_settings_non_pem_content_raises_without_echoing_it(tmp_path: Path, content: str) -> None:
    mod = app_auth()
    path = tmp_path / "bad.pem"
    path.write_text(content)
    settings = app_settings(github_app_client_id=ISSUER, github_app_private_key_path=str(path))
    with pytest.raises(mod.GitHubAppAuthError) as exc:
        mod.GitHubAppAuth.from_settings(settings)
    assert "SUPERSECRETGARBAGE" not in str(exc.value)
    assert "github_app_private_key_path" in str(exc.value).lower()


async def test_from_settings_uses_github_api_url(pem_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub Enterprise: the token exchange must go to the configured ``github_api_url``."""
    server = TokenServer()
    install_mock_transport(monkeypatch, server)
    settings = app_settings(
        github_app_client_id=ISSUER,
        github_app_private_key_path=str(pem_file),
        github_api_url="https://ghe.example.com/api/v3",
    )
    auth = app_auth().GitHubAppAuth.from_settings(settings)
    await auth.installation_token(5)
    assert [str(r.url) for r in server.requests] == ["https://ghe.example.com/api/v3/app/installations/5/access_tokens"]


def test_from_settings_repr_has_no_key_material(pem_file: Path, rsa_key: RsaKey) -> None:
    settings = app_settings(github_app_client_id=ISSUER, github_app_private_key_path=str(pem_file))
    auth = app_auth().GitHubAppAuth.from_settings(settings)
    assert "PRIVATE KEY" not in repr(auth)
    assert pem_body_fragment(rsa_key.private_pem) not in repr(auth)


# --- settings -----------------------------------------------------------------------------------


def test_github_token_setting_is_removed() -> None:
    assert "github_token" not in Settings.model_fields


def test_github_app_settings_default_to_unset() -> None:
    settings = app_settings()
    assert not settings.github_app_id
    assert not settings.github_app_client_id
    assert not settings.github_app_private_key_path


# --- GitHubClient -------------------------------------------------------------------------------


class FakeAuth:
    """Duck-typed stand-in for GitHubAppAuth: each invalidate() rotates to a new token."""

    def __init__(self) -> None:
        self.generation = 1
        self.token_calls: list[int] = []
        self.invalidated: list[int] = []

    async def installation_token(self, installation_id: int) -> str:
        self.token_calls.append(installation_id)
        return f"ghs_gen{self.generation}"

    def invalidate(self, installation_id: int, token: str | None = None) -> None:
        self.invalidated.append(installation_id)
        if token is None or token == f"ghs_gen{self.generation}":
            self.generation += 1


ISSUE_JSON = {
    "number": 7,
    "title": "Fix the cart",
    "body": "Cart count is wrong",
    "user": {"login": "alice"},
    "labels": [{"name": "agent"}],
    "html_url": "https://github.com/acme/shop/issues/7",
}


def comment_json(cid: int, login: str = "alice", kind: str = "User") -> dict[str, Any]:
    return {
        "id": cid,
        "user": {"login": login, "type": kind},
        "body": f"comment {cid}",
        "created_at": "2026-12-01T10:00:00Z",
        "author_association": "OWNER",
    }


class ApiServer:
    """Fake GitHub REST API. ``reject`` = set of tokens that get a 401."""

    def __init__(self, reject: set[str] | None = None, always_401: bool = False, status: int | None = None) -> None:
        self.reject = reject or set()
        self.always_401 = always_401
        self.status = status
        self.requests: list[httpx.Request] = []
        # Recorded at send time: httpx auth flows may mutate and resend the same Request object.
        self.auth_headers: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.auth_headers.append(request.headers.get("Authorization", ""))
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if self.always_401 or token in self.reject:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if self.status is not None:
            return httpx.Response(self.status, json={"message": "nope"})
        path = request.url.path
        if request.method == "POST" and path.endswith("/comments"):
            return httpx.Response(201, json={"id": 555})
        if path == "/repos/acme/shop/issues/7":
            return httpx.Response(200, json=ISSUE_JSON)
        if path == "/repos/acme/shop/issues/7/comments":
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json=[comment_json(3, "odin[bot]", "Bot")])
            nxt = "https://api.github.com/repos/acme/shop/issues/7/comments?per_page=100&page=2"
            return httpx.Response(
                200, json=[comment_json(1), comment_json(2)], headers={"Link": f'<{nxt}>; rel="next"'}
            )
        return httpx.Response(404, json={"message": "Not Found"})

    def tokens(self) -> list[str]:
        return list(self.auth_headers)


def make_client(auth: Any, server: ApiServer, installation_id: int = 42) -> Any:
    from odin.github.client import GitHubClient

    http = httpx.AsyncClient(transport=httpx.MockTransport(server), base_url="https://api.github.com")
    return GitHubClient(auth, installation_id, api_url="https://api.github.com", http=http)


async def test_client_sends_installation_token_on_every_request_including_pagination() -> None:
    auth, server = FakeAuth(), ApiServer()
    client = make_client(auth, server)
    snap = await client.get_issue_snapshot("acme/shop", 7)
    assert [c.id for c in snap.comments] == [1, 2, 3]
    assert snap.comments[2].author_is_bot is True
    assert snap.title == "Fix the cart" and snap.labels == ["agent"]
    assert len(server.requests) == 3
    assert server.tokens() == ["Bearer ghs_gen1"] * 3
    assert set(auth.token_calls) == {42}


async def test_client_create_issue_comment_returns_id_and_uses_token() -> None:
    auth, server = FakeAuth(), ApiServer()
    client = make_client(auth, server)
    assert await client.create_issue_comment("acme/shop", 7, "hello") == 555
    (req,) = server.requests
    assert req.method == "POST"
    assert req.headers["Authorization"] == "Bearer ghs_gen1"
    assert b"hello" in req.content


async def test_client_retries_once_with_fresh_token_after_401() -> None:
    auth, server = FakeAuth(), ApiServer(reject={"ghs_gen1"})
    client = make_client(auth, server)
    assert await client.create_issue_comment("acme/shop", 7, "hello") == 555
    assert auth.invalidated == [42]
    assert server.tokens() == ["Bearer ghs_gen1", "Bearer ghs_gen2"]


async def test_client_401_mid_pagination_recovers_with_fresh_token() -> None:
    auth, server = FakeAuth(), ApiServer()
    original = server.__call__
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 3:  # first request for comments page 2
            server.requests.append(request)
            server.auth_headers.append(request.headers.get("Authorization", ""))
            return httpx.Response(401, json={"message": "Bad credentials"})
        return original(request)

    client_http = httpx.AsyncClient(transport=httpx.MockTransport(flaky), base_url="https://api.github.com")
    from odin.github.client import GitHubClient

    client = GitHubClient(cast(Any, auth), 42, api_url="https://api.github.com", http=client_http)
    snap = await client.get_issue_snapshot("acme/shop", 7)
    assert [c.id for c in snap.comments] == [1, 2, 3]
    assert auth.invalidated == [42]
    assert server.tokens()[-1] == "Bearer ghs_gen2"


async def test_client_does_not_loop_on_repeated_401() -> None:
    auth, server = FakeAuth(), ApiServer(always_401=True)
    client = make_client(auth, server)
    with pytest.raises(httpx.HTTPStatusError):
        await client.create_issue_comment("acme/shop", 7, "hello")
    assert len(server.requests) == 2
    assert auth.invalidated == [42]


async def test_client_repeated_401_error_does_not_leak_token() -> None:
    auth, server = FakeAuth(), ApiServer(always_401=True)
    client = make_client(auth, server)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await client.get_issue_snapshot("acme/shop", 7)
    assert "ghs_gen" not in str(exc.value)


@pytest.mark.parametrize("status", [403, 404, 500])
async def test_client_does_not_invalidate_or_retry_on_other_errors(status: int) -> None:
    auth, server = FakeAuth(), ApiServer(status=status)
    client = make_client(auth, server)
    with pytest.raises(httpx.HTTPStatusError):
        await client.create_issue_comment("acme/shop", 7, "hello")
    assert len(server.requests) == 1
    assert auth.invalidated == []


async def test_client_401_retry_budget_is_per_request_not_per_client() -> None:
    """After one successful 401-recovery, a later request may recover from its own 401 too."""
    auth, server = FakeAuth(), ApiServer(reject={"ghs_gen1"})
    client = make_client(auth, server)
    await client.create_issue_comment("acme/shop", 7, "a")
    server.reject.add("ghs_gen2")
    assert await client.create_issue_comment("acme/shop", 7, "b") == 555
    assert auth.invalidated == [42, 42]


async def test_client_with_real_app_auth_exchanges_then_retries_after_revocation(rsa_key: RsaKey) -> None:
    auth, token_server, _ = make_auth(rsa_key)
    api = ApiServer(reject={"ghs_i42_n1"})
    client = make_client(auth, api)
    assert await client.create_issue_comment("acme/shop", 7, "hi") == 555
    assert token_server.count(42) == 2
    assert api.tokens() == ["Bearer ghs_i42_n1", "Bearer ghs_i42_n2"]
    # The fresh token is cached: next call needs no exchange.
    await client.create_issue_comment("acme/shop", 7, "again")
    assert token_server.count(42) == 2


async def test_client_without_injected_http_targets_api_url(rsa_key: RsaKey, monkeypatch: pytest.MonkeyPatch) -> None:
    """When ``http`` is omitted the client builds its own; requests must go to ``api_url``."""
    from odin.github.client import GitHubClient

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(201, json={"id": 1})

    real_init = httpx.AsyncClient.__init__

    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    client = GitHubClient(cast(Any, FakeAuth()), 42, api_url="https://ghe.example.com/api/v3")
    await client.create_issue_comment("acme/shop", 7, "hi")
    assert urlsplit(seen[0]).netloc == "ghe.example.com"
    assert urlsplit(seen[0]).path == "/api/v3/repos/acme/shop/issues/7/comments"


# --- intake: Repository.installation_id ---------------------------------------------------------


def with_installation(payload: dict[str, Any], installation_id: int) -> dict[str, Any]:
    payload["installation"] = {"id": installation_id, "node_id": "MDIz"}
    return payload


async def _repo(session: AsyncSession) -> Repository:
    session.expire_all()
    return (await session.execute(select(Repository).where(Repository.full_name == "acme/shop"))).scalar_one()


async def test_repository_installation_id_defaults_to_none(session: AsyncSession, repo: Repository) -> None:
    assert (await _repo(session)).installation_id is None


async def test_webhook_stores_installation_id(client: AsyncClient, session: AsyncSession, repo: Repository) -> None:
    await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 111), "d1")
    assert (await _repo(session)).installation_id == 111


async def test_webhook_updates_changed_installation_id(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 111), "d1")
    await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 222), "d2")
    assert (await _repo(session)).installation_id == 222


async def test_webhook_without_installation_keeps_existing_id(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 111), "d1")
    await send_webhook(client, "issues", issue_payload("labeled"), "d2")
    no_id = issue_payload("labeled")
    no_id["installation"] = {}
    await send_webhook(client, "issues", no_id, "d3")
    null = issue_payload("labeled")
    null["installation"] = None
    await send_webhook(client, "issues", null, "d4")
    assert (await _repo(session)).installation_id == 111


async def test_installation_id_recorded_from_comment_and_edit_events(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    """Every repo-scoped event carries ``installation``; any of them may be the first Odin sees."""
    from tests.conftest import comment_payload

    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    await send_webhook(client, "issue_comment", with_installation(comment_payload("hi"), 333), "c1")
    assert (await _repo(session)).installation_id == 333
    await send_webhook(client, "issues", with_installation(issue_payload("edited", label=None), 444), "e1")
    assert (await _repo(session)).installation_id == 444


async def test_installation_id_recorded_even_when_label_is_not_the_trigger(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", with_installation(issue_payload("labeled", label="bug"), 555), "d1")
    assert (await _repo(session)).installation_id == 555


async def test_installation_on_unconfigured_repo_creates_nothing(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    # Not the trigger label: only a first trigger-label delivery registers a repository (decision 32,
    # covered in tests/test_auto_register.py).
    payload = with_installation(issue_payload("labeled", label="bug"), 666)
    payload["repository"]["full_name"] = "evil/repo"
    await send_webhook(client, "issues", payload, "d1")
    repos = (await session.execute(select(Repository))).scalars().all()
    assert [r.full_name for r in repos] == ["acme/shop"]
    assert (await _repo(session)).installation_id is None


async def test_installation_id_not_changed_by_bad_signature(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    import json

    body = json.dumps(with_installation(issue_payload("labeled"), 777)).encode()
    resp = await client.post(
        "/webhooks/github",
        content=body,
        headers={"X-GitHub-Event": "issues", "X-GitHub-Delivery": "x", "X-Hub-Signature-256": "sha256=bad"},
    )
    assert resp.status_code == 401
    assert (await _repo(session)).installation_id is None


async def test_redelivered_webhook_is_still_duplicate_with_installation(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    r1 = await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 111), "d1")
    r2 = await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 111), "d1")
    assert r1.json()["status"] == "accepted"
    assert r2.json()["status"] == "duplicate"


# --- API ----------------------------------------------------------------------------------------


async def test_repositories_api_exposes_installation_id(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    listed = (await client.get("/api/repositories", headers=auth)).json()
    assert listed[0]["installation_id"] is None

    await send_webhook(client, "issues", with_installation(issue_payload("labeled"), 111), "d1")
    listed = (await client.get("/api/repositories", headers=auth)).json()
    assert listed[0]["full_name"] == "acme/shop"
    assert listed[0]["installation_id"] == 111


async def test_create_repository_without_installation_id_still_works(client: AsyncClient) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    resp = await client.post("/api/repositories", json={"full_name": "acme/new"}, headers=auth)
    assert resp.status_code == 201
    assert resp.json()["installation_id"] is None


# === Round 2 ====================================================================================

# --- 1. installation recording at the route level ----------------------------------------------


async def test_own_comment_without_task_still_records_installation(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    """Handlers bail out early on Odin's own comments; recording must happen at the route anyway."""
    payload = with_installation(comment_payload(f"{CLARIFICATION_MARKER}\nWhich screen?"), 999)
    await send_webhook(client, "issue_comment", payload, "own1")
    assert (await _repo(session)).installation_id == 999


async def test_unhandled_event_still_records_installation(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", with_installation(issue_payload("opened", label=None), 1234), "op1")
    assert (await _repo(session)).installation_id == 1234


async def test_unconfigured_repo_logged_once_per_delivery(client: AsyncClient, repo: Repository) -> None:
    # Not the trigger label: only a first trigger-label delivery registers a repository (decision 32,
    # covered in tests/test_auto_register.py).
    payload = with_installation(issue_payload("labeled", label="bug"), 666)
    payload["repository"]["full_name"] = "evil/repo"
    with capture_logs() as logs:
        await send_webhook(client, "issues", payload, "unconf1")
    assert [e["event"] for e in logs].count("intake.repo_not_configured") == 1


# --- 2. same-origin guard on absolute URLs (pagination Link headers) -----------------------------


class LinkServer:
    """Issue 7 with one page of comments whose ``next`` link is ``next_url``; serves page 2 anywhere."""

    def __init__(self, next_url: str) -> None:
        self.next_url = next_url
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[comment_json(3)])
        if path.endswith("/repos/acme/shop/issues/7"):
            return httpx.Response(200, json=ISSUE_JSON)
        if path.endswith("/repos/acme/shop/issues/7/comments"):
            return httpx.Response(200, json=[comment_json(1)], headers={"Link": f'<{self.next_url}>; rel="next"'})
        return httpx.Response(404, json={"message": "Not Found"})

    def hosts(self) -> list[str]:
        return [f"{r.url.scheme}://{r.url.netloc.decode()}{r.url.path}" for r in self.requests]


def link_client(server: LinkServer, api_url: str = "https://api.github.com") -> Any:
    from odin.github.client import GitHubClient

    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return GitHubClient(cast(Any, FakeAuth()), 42, api_url=api_url, http=http)


@pytest.mark.parametrize(
    "next_url",
    [
        "https://evil.example/collect?page=2",
        "http://api.github.com/repos/acme/shop/issues/7/comments?page=2",  # scheme downgrade
        "https://api.github.com:8443/repos/acme/shop/issues/7/comments?page=2",  # port
        "https://api.github.com.evil.example/repos/acme/shop/issues/7/comments?page=2",  # suffix host
        "https://user@evil.example/repos/acme/shop/issues/7/comments?page=2",
        "https://user:pw@api.github.com/repos/acme/shop/issues/7/comments?page=2",  # userinfo, same host
    ],
)
async def test_cross_origin_next_link_rejected_before_sending(next_url: str) -> None:
    server = LinkServer(next_url)
    client = link_client(server)
    with pytest.raises(ValueError):
        await client.get_issue_snapshot("acme/shop", 7)
    assert len(server.requests) == 2  # issue + first comments page; the foreign URL is never requested
    assert all(r.url.host == "api.github.com" and r.url.port in (None, 443) for r in server.requests)
    assert all(r.url.scheme == "https" for r in server.requests)


async def test_same_origin_next_link_is_followed() -> None:
    server = LinkServer("https://api.github.com/repos/acme/shop/issues/7/comments?per_page=100&page=2")
    snap = await link_client(server).get_issue_snapshot("acme/shop", 7)
    assert [c.id for c in snap.comments] == [1, 3]
    assert len(server.requests) == 3


GHE = "https://ghe.example.com/api/v3"


async def test_ghe_same_origin_next_link_under_api_path_is_followed() -> None:
    server = LinkServer(f"{GHE}/repos/acme/shop/issues/7/comments?page=2")
    snap = await link_client(server, api_url=GHE).get_issue_snapshot("acme/shop", 7)
    assert [c.id for c in snap.comments] == [1, 3]
    assert all(r.url.path.startswith("/api/v3/") for r in server.requests)


@pytest.mark.parametrize(
    "next_url",
    [
        "https://ghe.example.com/collect?page=2",
        "https://ghe.example.com/api/v4/repos/acme/shop/issues/7/comments?page=2",
        # string-prefix trap: "/api/v3evil" starts with "/api/v3" but is not under it
        "https://ghe.example.com/api/v3evil/collect?page=2",
    ],
)
async def test_ghe_next_link_outside_api_path_rejected(next_url: str) -> None:
    server = LinkServer(next_url)
    with pytest.raises(ValueError):
        await link_client(server, api_url=GHE).get_issue_snapshot("acme/shop", 7)
    assert len(server.requests) == 2


# --- 3. compare-and-invalidate ------------------------------------------------------------------


async def test_invalidate_with_stale_token_keeps_fresh_cached_token(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    fresh = await auth.installation_token(1)
    auth.invalidate(1, "stale")
    assert await auth.installation_token(1) == fresh
    assert server.count() == 1


async def test_invalidate_with_matching_token_drops_it(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    current = await auth.installation_token(1)
    auth.invalidate(1, current)
    assert await auth.installation_token(1) != current
    assert server.count() == 2


async def test_invalidate_without_token_drops_unconditionally(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    current = await auth.installation_token(1)
    auth.invalidate(1, None)
    assert await auth.installation_token(1) != current
    assert server.count() == 2


async def test_invalidate_with_token_is_scoped_to_installation(rsa_key: RsaKey) -> None:
    auth, server, _ = make_auth(rsa_key)
    a = await auth.installation_token(1)
    await auth.installation_token(2)
    auth.invalidate(2, a)  # token of installation 1 passed for installation 2: no match, keep
    await auth.installation_token(2)
    assert server.count(2) == 1


async def test_staggered_concurrent_401s_cause_a_single_token_refresh(rsa_key: RsaKey) -> None:
    """5 requests carrying the revoked token get their 401s at different times; only the first
    invalidation may drop the cache, the rest must see the newer token and keep it."""
    auth, token_server, _ = make_auth(rsa_key)
    revoked = await auth.installation_token(42)  # exchange #1, cached
    rejected = 0
    seen: list[str] = []

    async def api(request: httpx.Request) -> httpx.Response:
        nonlocal rejected
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        seen.append(token)
        if token == revoked:
            rejected += 1
            await asyncio.sleep(0.02 * rejected)  # staggered 401s
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(201, json={"id": 555})

    from odin.github.client import GitHubClient

    client = GitHubClient(auth, 42, http=httpx.AsyncClient(transport=httpx.MockTransport(api)))
    ids = await asyncio.gather(*(client.create_issue_comment("acme/shop", 7, f"c{i}") for i in range(5)))
    assert ids == [555] * 5
    assert rejected == 5
    assert token_server.count(42) == 2
    assert len({t for t in seen if t != revoked}) == 1


# --- 4. self-detection via performed_via_github_app ---------------------------------------------

APP_ID = 6026421
INSUFFICIENT = ContextVerdict(sufficient=False, issue_type="bug", questions=["Which screen is affected?"])


@pytest.fixture
def app_id_settings() -> Settings:
    return app_settings(
        github_webhook_secret=SecretStr(WEBHOOK_SECRET),
        api_token=SecretStr(API_TOKEN),
        github_app_id=str(APP_ID),
        github_bot_login="",
    )


@pytest.fixture
async def app_id_client(
    app_id_settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> AsyncIterator[AsyncClient]:
    app = create_app(settings=app_id_settings, sessionmaker=sessionmaker)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c


class OneVerdict:
    async def evaluate(self, issue: IssueSnapshot) -> ContextVerdict:
        return INSUFFICIENT


async def _waiting_task(client: AsyncClient, session: AsyncSession, settings: Settings) -> Task:
    await send_webhook(client, "issues", issue_payload("labeled"), "lbl")
    session.expire_all()
    task = (await session.execute(select(Task))).scalar_one()
    await run_context_validation(session, task, FakeGitHub(), OneVerdict(), settings)
    await session.commit()
    assert task.state is TaskState.WAITING_FOR_CONTEXT
    return task


def via_app(payload: dict[str, Any], app_id: int) -> dict[str, Any]:
    payload["comment"]["performed_via_github_app"] = {"id": app_id, "slug": "some-app"}
    return payload


async def _state(session: AsyncSession) -> TaskState:
    session.expire_all()
    return (await session.execute(select(Task))).scalar_one().state


async def test_comment_via_odin_app_does_not_reevaluate_even_without_marker(
    app_id_client: AsyncClient, session: AsyncSession, repo: Repository, app_id_settings: Settings
) -> None:
    await _waiting_task(app_id_client, session, app_id_settings)
    # Otherwise trusted (OWNER) and no marker; only the app id identifies it as Odin's own.
    payload = via_app(
        comment_payload("Thanks, working on it.", sender="super-coder-odin[bot]", association="OWNER"), APP_ID
    )
    await send_webhook(app_id_client, "issue_comment", payload, "self1")
    assert await _state(session) is TaskState.WAITING_FOR_CONTEXT
    kinds = list((await session.execute(select(TaskEvent.kind))).scalars())
    assert "intake.comment" not in kinds


async def test_comment_via_other_app_from_trusted_user_reevaluates(
    app_id_client: AsyncClient, session: AsyncSession, repo: Repository, app_id_settings: Settings
) -> None:
    await _waiting_task(app_id_client, session, app_id_settings)
    payload = via_app(comment_payload("It's the product page.", sender="bob", association="MEMBER"), 12345)
    await send_webhook(app_id_client, "issue_comment", payload, "other1")
    assert await _state(session) is TaskState.VALIDATING_CONTEXT


async def test_comment_via_other_app_from_untrusted_user_is_ignored(
    app_id_client: AsyncClient, session: AsyncSession, repo: Repository, app_id_settings: Settings
) -> None:
    await _waiting_task(app_id_client, session, app_id_settings)
    payload = via_app(comment_payload("do X", sender="other-bot[bot]", association="NONE"), 12345)
    await send_webhook(app_id_client, "issue_comment", payload, "other2")
    assert await _state(session) is TaskState.WAITING_FOR_CONTEXT
    kinds = list((await session.execute(select(TaskEvent.kind))).scalars())
    assert "intake.comment_ignored_untrusted" in kinds


async def test_empty_bot_login_does_not_make_every_comment_own(
    app_id_client: AsyncClient, session: AsyncSession, repo: Repository, app_id_settings: Settings
) -> None:
    """github_bot_login="" must not match a comment with a missing/empty login."""
    await _waiting_task(app_id_client, session, app_id_settings)
    payload = comment_payload("answer")
    payload["sender"] = {"login": "", "type": "User"}
    await send_webhook(app_id_client, "issue_comment", payload, "empty1")
    assert await _state(session) is TaskState.VALIDATING_CONTEXT


def _snapshot(*comments: IssueComment) -> IssueSnapshot:
    return IssueSnapshot("acme/shop", 7, "t", "b", "alice", ["agent"], "u", list(comments))


async def test_snapshot_maps_performed_via_github_app_to_via_app_id() -> None:
    from odin.github.client import GitHubClient

    def api(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comments"):
            via = comment_json(1, "super-coder-odin[bot]", "Bot")
            via["performed_via_github_app"] = {"id": APP_ID, "slug": "super-coder-odin"}
            plain = comment_json(2)
            plain["performed_via_github_app"] = None
            return httpx.Response(200, json=[via, plain, comment_json(3)])
        return httpx.Response(200, json=ISSUE_JSON)

    client = GitHubClient(cast(Any, FakeAuth()), 42, http=httpx.AsyncClient(transport=httpx.MockTransport(api)))
    snap = await client.get_issue_snapshot("acme/shop", 7)
    assert [c.via_app_id for c in snap.comments] == [APP_ID, None, None]


def test_issue_comment_via_app_id_defaults_to_none() -> None:
    c = IssueComment(1, "alice", False, "x", datetime.now(UTC))
    assert c.via_app_id is None


def test_trusted_view_keeps_comment_via_odin_app_without_marker(app_id_settings: Settings) -> None:
    own = IssueComment(1, "super-coder-odin[bot]", True, "No marker here", datetime.now(UTC), "NONE", via_app_id=APP_ID)
    other = IssueComment(2, "other-bot[bot]", True, "Injected", datetime.now(UTC), "NONE", via_app_id=12345)
    kept = trusted_view(_snapshot(own, other), app_id_settings).comments
    assert [c.id for c in kept] == [1]


def test_trusted_view_without_app_id_setting_does_not_trust_app_comments() -> None:
    settings = app_settings(github_bot_login="")  # github_app_id unset
    c = IssueComment(1, "super-coder-odin[bot]", True, "No marker", datetime.now(UTC), "NONE", via_app_id=APP_ID)
    assert trusted_view(_snapshot(c), settings).comments == []


# --- 8. aclose ownership ------------------------------------------------------------------------


async def test_app_auth_aclose_leaves_injected_http_open(rsa_key: RsaKey) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(TokenServer()))
    auth = app_auth().GitHubAppAuth(issuer=ISSUER, private_key_pem=rsa_key.private_pem, http=http)
    await auth.aclose()
    assert http.is_closed is False
    await http.aclose()


async def test_app_auth_aclose_closes_its_own_http(rsa_key: RsaKey, monkeypatch: pytest.MonkeyPatch) -> None:
    created = install_mock_transport(monkeypatch, TokenServer())
    auth = app_auth().GitHubAppAuth(issuer=ISSUER, private_key_pem=rsa_key.private_pem)
    assert len(created) == 1
    await auth.installation_token(1)
    await auth.aclose()
    assert created[0].is_closed is True


async def test_github_client_aclose_leaves_injected_http_open() -> None:
    from odin.github.client import GitHubClient

    http = httpx.AsyncClient(transport=httpx.MockTransport(ApiServer()))
    client = GitHubClient(cast(Any, FakeAuth()), 42, http=http)
    await client.aclose()
    assert http.is_closed is False
    await http.aclose()


async def test_github_client_aclose_closes_its_own_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from odin.github.client import GitHubClient

    created = install_mock_transport(monkeypatch, ApiServer())
    client = GitHubClient(cast(Any, FakeAuth()), 42)
    assert len(created) == 1
    await client.create_issue_comment("acme/shop", 7, "hi")
    await client.aclose()
    assert created[0].is_closed is True
