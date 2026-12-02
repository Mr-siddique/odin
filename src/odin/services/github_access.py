"""GitHub access for the worker: resolve a repo's App installation and build its client.

``Repository.installation_id`` is a cache. It is learned from webhooks (``intake``) and, when it
is missing or stale (the App was reinstalled, so the old ID 404s), looked up here with the App JWT
via ``GET /repos/{owner}/{repo}/installation``.

Errors propagate as ``GitHubAppAuthError`` with ``status_code`` / ``transient`` / ``retry_after``;
the worker maps non-transient ones to BLOCKED and transient ones to backoff. Like every service,
these functions take the caller's session, may flush, and never commit.
"""

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from odin.db.models import Repository
from odin.github.app_auth import GitHubAppAuth, GitHubAppAuthError
from odin.github.client import GitHubClient

log = structlog.get_logger()


async def _lookup(repo: Repository, auth: GitHubAppAuth) -> int:
    installation_id = await auth.find_repo_installation(repo.full_name)
    log.info("github.installation_resolved", repo=repo.full_name, installation_id=installation_id)
    return installation_id


async def installation_for(session: AsyncSession, repo: Repository, auth: GitHubAppAuth) -> int:
    """The installation covering ``repo``: the stored ID, else looked up and stored."""
    if repo.installation_id is not None:
        return repo.installation_id
    installation_id = await _lookup(repo, auth)
    repo.installation_id = installation_id
    await session.flush()
    return installation_id


async def client_for(
    session: AsyncSession, repo: Repository, auth: GitHubAppAuth, *, http: httpx.AsyncClient | None = None
) -> GitHubClient:
    """A client acting as the installation covering ``repo``, with a token known to work.

    Fetching the token here proves the installation ID and warms the cache the client then uses.
    If the exchange 404s, the stored ID is stale: it is looked up again, stored (only once the
    lookup succeeded, so a failed re-lookup leaves the stored ID untouched), and the exchange is
    retried once. Any other error propagates unchanged.

    The client uses ``auth.api_url``. The caller owns it: use ``async with`` so its connection
    pool is closed, or pass one shared ``http`` client (which the GitHubClient never closes).
    """
    installation_id = await installation_for(session, repo, auth)
    try:
        await auth.installation_token(installation_id)
    except GitHubAppAuthError as exc:
        if exc.status_code != 404:
            raise
        stale_id = installation_id
        installation_id = await _lookup(repo, auth)
        repo.installation_id = installation_id
        await session.flush()
        log.info(
            "github.installation_stale",
            repo=repo.full_name,
            stale_installation_id=stale_id,
            installation_id=installation_id,
        )
        await auth.installation_token(installation_id)
    return GitHubClient(auth, installation_id, api_url=auth.api_url, http=http)
