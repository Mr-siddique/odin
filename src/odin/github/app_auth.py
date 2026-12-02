"""GitHub App authentication (ADR-0010).

Odin signs a short-lived RS256 JWT with the App's private key and exchanges it for a one-hour
installation access token per installation. Tokens are cached and refreshed shortly before they
expire. Neither the private key, the JWT nor any token ever appears in a repr, log line or
exception message (guardrail G6).

Decided behaviour (verified by tests/test_github_app_auth.py):

- A cached token is reused while 5 minutes or more remain (exactly 5:00 is reused). A token that
  arrives with under 5 minutes left is fetched again on the next call.
- ``expires_at`` without a timezone is read as UTC. A missing or unparseable ``expires_at``, any
  other malformed 2xx response, a non-2xx status or a network error raises GitHubAppAuthError.
- Concurrent callers for one installation are serialised by a per-installation lock. On success
  they share the single exchange; after a failed exchange each waiter makes its own exchange in
  turn (single-flight on failure + backoff: deferred to the worker chunk). The lock map is never
  pruned; one small entry per installation is fine at our scale.
- ``invalidate(installation_id, token)`` drops the cached token only if it still equals ``token``,
  so staggered 401s on a revoked token cause exactly one extra exchange. Without ``token`` it
  drops unconditionally.
- ``from_settings`` uses ``settings.github_api_url``; a relative key path resolves against the
  current working directory.
- ``GitHubClient`` (client.py) builds absolute URLs from its ``api_url``, so any ``base_url`` on an
  injected http client is ignored. It retries a request once, only on 401 (not 403), after
  invalidating the token that got the 401. Absolute URLs (e.g. pagination ``Link``) outside
  ``api_url``'s scheme, host, port and path raise ``ValueError`` before anything is sent. A
  second 401 surfaces as ``httpx.HTTPStatusError`` (its message never contains the token); the
  worker will classify errors.
- The installation ID is recorded on ``Repository.installation_id`` from every signed,
  non-duplicate webhook for a configured repo (only by ``intake.record_installation``, called
  once per delivery by the webhook route), and is never cleared when a payload lacks it.
"""

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import jwt
from cryptography import exceptions as cryptography_exceptions
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from odin.config import Settings

# GitHub rejects JWTs whose lifetime exceeds 10 minutes; backdate iat to tolerate clock drift.
_JWT_BACKDATE_SECONDS = 60
_JWT_LIFETIME_SECONDS = 540
# Refresh an installation token once less than this much of its lifetime remains.
_TOKEN_REFRESH_MARGIN_SECONDS = 300

_GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


class GitHubAppAuthError(RuntimeError):
    """Configuration, key or token-exchange failure. Messages never contain secrets."""


def _load_rsa_key(private_key_pem: str, *, source: str) -> RSAPrivateKey:
    try:
        key = load_pem_private_key(private_key_pem.encode(), password=None)
    except (ValueError, TypeError, cryptography_exceptions.UnsupportedAlgorithm):
        # Do not chain: the underlying error could describe key material.
        raise GitHubAppAuthError(f"{source} is not a valid unencrypted PEM private key") from None
    if not isinstance(key, RSAPrivateKey):
        raise GitHubAppAuthError(f"{source} must be an RSA private key (GitHub Apps sign with RS256)")
    return key


class GitHubAppAuth:
    """Mints App JWTs and caches installation access tokens."""

    def __init__(
        self,
        *,
        issuer: str,
        private_key_pem: str,
        api_url: str = "https://api.github.com",
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        issuer = issuer.strip()
        if not issuer:
            raise GitHubAppAuthError("GitHub App issuer (client ID or app ID) is empty")
        self._issuer = issuer
        self._key = _load_rsa_key(private_key_pem, source="GitHub App private key")
        self._api_url = api_url.rstrip("/")
        self._owns_http = http is None
        self._http = http if http is not None else httpx.AsyncClient(timeout=30.0)
        self._clock = clock
        # installation_id -> (token, expires_at as epoch seconds)
        self._tokens: dict[int, tuple[str, float]] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> "GitHubAppAuth":
        issuer = (settings.github_app_client_id or settings.github_app_id).strip()
        if not issuer:
            raise GitHubAppAuthError("Set ODIN_GITHUB_APP_CLIENT_ID (preferred) or ODIN_GITHUB_APP_ID")
        raw_path = settings.github_app_private_key_path.strip()
        if not raw_path:
            raise GitHubAppAuthError("Set ODIN_GITHUB_APP_PRIVATE_KEY_PATH to the App's private key (.pem) file")
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        try:
            pem = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise GitHubAppAuthError(
                f"ODIN_GITHUB_APP_PRIVATE_KEY_PATH: cannot read {path} ({type(exc).__name__})"
            ) from None
        _load_rsa_key(pem, source=f"ODIN_GITHUB_APP_PRIVATE_KEY_PATH ({path})")
        return cls(issuer=issuer, private_key_pem=pem, api_url=settings.github_api_url)

    def __repr__(self) -> str:
        cached = len(self._tokens)
        return f"GitHubAppAuth(issuer={self._issuer!r}, api_url={self._api_url!r}, cached_installations={cached})"

    async def aclose(self) -> None:
        """Close the HTTP client if this instance created it."""
        if self._owns_http:
            await self._http.aclose()

    def app_jwt(self) -> str:
        now = int(self._clock())
        claims = {"iat": now - _JWT_BACKDATE_SECONDS, "exp": now + _JWT_LIFETIME_SECONDS, "iss": self._issuer}
        return jwt.encode(claims, self._key, algorithm="RS256")

    def invalidate(self, installation_id: int, token: str | None = None) -> None:
        """Drop the cached token. With ``token``, drop it only if it is still the cached one, so a
        late 401 on a revoked token never evicts a fresher token another request already fetched."""
        if token is None:
            self._tokens.pop(installation_id, None)
            return
        cached = self._tokens.get(installation_id)
        if cached is not None and cached[0] == token:
            del self._tokens[installation_id]

    def _cached(self, installation_id: int) -> str | None:
        cached = self._tokens.get(installation_id)
        if cached is None:
            return None
        token, expires_at = cached
        if expires_at - self._clock() < _TOKEN_REFRESH_MARGIN_SECONDS:
            return None
        return token

    async def installation_token(self, installation_id: int) -> str:
        token = self._cached(installation_id)
        if token is not None:
            return token
        lock = self._locks.setdefault(installation_id, asyncio.Lock())
        async with lock:
            # Another caller may have refreshed while we waited for the lock.
            token = self._cached(installation_id)
            if token is not None:
                return token
            token, expires_at = await self._exchange(installation_id)
            self._tokens[installation_id] = (token, expires_at)
            return token

    async def _exchange(self, installation_id: int) -> tuple[str, float]:
        url = f"{self._api_url}/app/installations/{installation_id}/access_tokens"
        headers = {**_GITHUB_HEADERS, "Authorization": f"Bearer {self.app_jwt()}"}
        try:
            resp = await self._http.post(url, headers=headers)
        except httpx.HTTPError as exc:
            raise GitHubAppAuthError(
                f"installation token request for installation {installation_id} failed: {type(exc).__name__}"
            ) from None
        if not resp.is_success:
            raise GitHubAppAuthError(
                f"installation token request for installation {installation_id} failed with HTTP {resp.status_code}"
            )
        try:
            data = resp.json()
            token = data["token"]
            expires_at = datetime.fromisoformat(str(data["expires_at"]).replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError):
            raise GitHubAppAuthError(
                f"installation token response for installation {installation_id} is malformed"
            ) from None
        if not isinstance(token, str) or not token:
            raise GitHubAppAuthError(f"installation token response for installation {installation_id} has no token")
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)  # GitHub timestamps are always UTC
        return token, expires_at.timestamp()
