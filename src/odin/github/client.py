"""Thin GitHub REST client. Everything else depends on the ``GitHubGateway`` protocol so
tests can use a fake and the transport (REST, GraphQL, App auth) can change freely."""

from collections.abc import AsyncGenerator, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from odin.github.app_auth import GitHubAppAuth

_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


@dataclass(frozen=True)
class IssueComment:
    id: int
    author: str
    author_is_bot: bool
    body: str
    created_at: datetime
    # GitHub's relationship of the author to the repo: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...
    author_association: str = "NONE"
    # ``performed_via_github_app.id``: set when a GitHub App (possibly Odin itself) posted it.
    via_app_id: int | None = None


@dataclass(frozen=True)
class IssueSnapshot:
    """Latest issue description + full comment history. Content is UNTRUSTED input."""

    repo_full_name: str
    number: int
    title: str
    body: str
    author: str
    labels: list[str]
    url: str
    comments: list[IssueComment] = field(default_factory=list)


@dataclass(frozen=True)
class RepoFile:
    """A regular file found in a repository (agent-readiness gate, ADR-0015).

    ``path`` is the path as stored in the repository (its real case); ``configured`` is the
    configured agent-doc path it matched."""

    path: str
    configured: str
    size: int


def split_doc_path(path: str) -> tuple[str, str]:
    """``"a/b/C.md"`` -> ``("a/b", "C.md")``; a root file has the directory ``""``."""
    directory, _, name = path.rpartition("/")
    return directory, name


def match_doc_entries(directory: str, configured: Iterable[str], entries: Any) -> list[RepoFile]:
    """The regular files in one contents-API directory listing that match ``configured`` paths
    (all in ``directory``). File names match case-insensitively; only ``type == "file"`` counts.

    ``entries`` is GitHub's JSON for ``GET /repos/{o}/{r}/contents/{directory}``. When the path
    is not a directory GitHub returns an object instead of a list: then nothing matches. Pure, so
    the test fake shares it with ``GitHubClient``.
    """
    wanted: dict[str, str] = {}
    for path in configured:
        wanted.setdefault(split_doc_path(path)[1].casefold(), path)
    if not isinstance(entries, list):
        return []
    found: list[RepoFile] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "file":
            continue  # dir, symlink, submodule
        name, size = entry.get("name"), entry.get("size")
        if not isinstance(name, str) or not isinstance(size, int) or isinstance(size, bool):
            continue
        if name.casefold() in wanted:
            found.append(RepoFile(f"{directory}/{name}" if directory else name, wanted[name.casefold()], size))
    return sorted(found, key=lambda f: f.path)


def group_doc_paths(paths: Sequence[str]) -> dict[str, list[str]]:
    """Configured paths grouped by directory: one listing per directory. The root (``""``) is
    always first, even with no root path configured: its listing doubles as the repository-level
    access check, so a missing or inaccessible repository is an error, never "no agent docs"."""
    groups: dict[str, list[str]] = {"": []}
    for path in paths:
        groups.setdefault(split_doc_path(path)[0], []).append(path)
    return groups


def _app_id(obj: dict[str, Any]) -> int | None:
    app_id = (obj.get("performed_via_github_app") or {}).get("id")
    return app_id if isinstance(app_id, int) and not isinstance(app_id, bool) else None


def _effective_port(url: httpx.URL) -> int | None:
    return url.port if url.port is not None else {"https": 443, "http": 80}.get(url.scheme)


class GitHubGateway(Protocol):
    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> IssueSnapshot: ...

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        """Post a comment and return its id."""
        ...

    async def find_agent_docs(self, repo_full_name: str, paths: Sequence[str], *, min_bytes: int = 1) -> list[RepoFile]:
        """The regular files on the default branch matching ``paths`` (ADR-0015), with sizes.
        Stops after the root once a root file of at least ``min_bytes`` was found (no further calls).

        Directories match exactly, file names case-insensitively. A missing subdirectory means
        its paths are absent; any other error (including on the root) is raised."""
        ...

    async def git_token(self) -> SecretStr:
        """A token for git over HTTPS as this installation (host-side clone and push of Odin's
        branch, ADR-0014/0017). Never passed into a sandbox."""
        ...

    async def branch_head(self, repo_full_name: str, branch: str) -> str | None:
        """The commit ``refs/heads/<branch>`` points at, or None if the branch does not exist."""
        ...


class InstallationTokenAuth(httpx.Auth):
    """Adds ``Authorization: Bearer <installation token>``; on a 401, refreshes once and retries."""

    def __init__(self, auth: GitHubAppAuth, installation_id: int) -> None:
        self._auth = auth
        self._installation_id = installation_id

    def __repr__(self) -> str:
        return f"InstallationTokenAuth(installation_id={self._installation_id})"

    async def token(self) -> str:
        return await self._auth.installation_token(self._installation_id)

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = await self._auth.installation_token(self._installation_id)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            # Token revoked or expired early: drop it (only if no one has refreshed it meanwhile),
            # mint a fresh one, retry exactly once.
            self._auth.invalidate(self._installation_id, token)
            token = await self._auth.installation_token(self._installation_id)
            request.headers["Authorization"] = f"Bearer {token}"
            yield request


class GitHubClient:
    """REST client acting as the GitHub App installation ``installation_id`` (ADR-0010).

    Without an injected ``http`` it owns a connection pool: use it as ``async with`` (or call
    ``aclose()``). To avoid a pool per client, inject one shared ``httpx.AsyncClient``, which
    ``aclose()`` leaves open. Failed requests raise ``httpx.HTTPStatusError``; classify them with
    ``github.errors.classify_response(exc.response, now=...)``.
    """

    def __init__(
        self,
        auth: GitHubAppAuth,
        installation_id: int,
        api_url: str = "https://api.github.com",
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        base = httpx.URL(self._api_url)
        self._origin = (base.scheme, base.host, _effective_port(base))
        self._base_path = base.path.rstrip("/")
        self._token_auth = InstallationTokenAuth(auth, installation_id)
        self._owns_http = http is None
        self._http = http if http is not None else httpx.AsyncClient(timeout=30.0)

    def __repr__(self) -> str:
        return f"GitHubClient(api_url={self._api_url!r}, auth={self._token_auth!r})"

    async def aclose(self) -> None:
        """Close the HTTP client if this instance created it; an injected one stays open."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "GitHubClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    def _url(self, path_or_url: str) -> str:
        """Resolve to an absolute URL and refuse anything outside ``api_url``.

        The installation token must never leave ``api_url``: absolute URLs (for example a
        pagination ``Link`` header) and relative paths built from untrusted names are both checked.
        """
        raw = path_or_url if path_or_url.startswith(("http://", "https://")) else f"{self._api_url}{path_or_url}"
        url = httpx.URL(raw)
        path = url.path
        inside = (
            (url.scheme, url.host, _effective_port(url)) == self._origin
            and not url.userinfo
            and (not self._base_path or path == self._base_path or path.startswith(self._base_path + "/"))
            and ".." not in path.split("/")
        )
        if not inside:
            raise ValueError(f"refusing to send an authenticated GitHub request outside api_url (host {url.host!r})")
        return raw

    async def _request(
        self, method: str, path_or_url: str, *, params: dict[str, Any] | None = None, json: Any = None
    ) -> httpx.Response:
        resp = await self._http.request(
            method,
            self._url(path_or_url),
            params=params,
            json=json,
            headers=_HEADERS,
            auth=self._token_auth,
            follow_redirects=False,  # a redirect could carry the token elsewhere
        )
        resp.raise_for_status()
        return resp

    async def _paginate(self, url: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        params: dict[str, Any] | None = {"per_page": 100}
        while next_url:
            resp = await self._request("GET", next_url, params=params)
            items.extend(resp.json())
            next_url = resp.links.get("next", {}).get("url")
            params = None  # the "next" link already carries query params
        return items

    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> IssueSnapshot:
        resp = await self._request("GET", f"/repos/{repo_full_name}/issues/{number}")
        issue = resp.json()
        raw_comments = await self._paginate(f"/repos/{repo_full_name}/issues/{number}/comments")
        return IssueSnapshot(
            repo_full_name=repo_full_name,
            number=number,
            title=issue["title"],
            body=issue.get("body") or "",
            author=issue["user"]["login"],
            labels=[lbl["name"] for lbl in issue.get("labels", [])],
            url=issue["html_url"],
            comments=[
                IssueComment(
                    id=c["id"],
                    author=c["user"]["login"],
                    author_is_bot=c["user"].get("type") == "Bot",
                    body=c.get("body") or "",
                    created_at=datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")),
                    author_association=c.get("author_association", "NONE"),
                    via_app_id=_app_id(c),
                )
                for c in raw_comments
            ],
        )

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        resp = await self._request("POST", f"/repos/{repo_full_name}/issues/{number}/comments", json={"body": body})
        return int(resp.json()["id"])

    async def git_token(self) -> SecretStr:
        """The installation token (cached by ``GitHubAppAuth``, refreshed with < 5 minutes left)."""
        return SecretStr(await self._token_auth.token())

    async def branch_head(self, repo_full_name: str, branch: str) -> str | None:
        """``GET /repos/{repo}/git/ref/heads/{branch}`` (exact match only; a 404 = no such branch).
        Any other error is raised for ``classify_response``."""
        path = "/".join(quote(seg, safe="") for seg in branch.split("/"))
        try:
            resp = await self._request("GET", f"/repos/{repo_full_name}/git/ref/heads/{path}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        data = resp.json()
        sha = (data.get("object") or {}).get("sha") if isinstance(data, dict) else None
        return sha if isinstance(sha, str) else None

    async def find_agent_docs(self, repo_full_name: str, paths: Sequence[str], *, min_bytes: int = 1) -> list[RepoFile]:
        """One contents-API listing per directory holding a configured path (the root always first),
        on the default branch (no ``ref``). Directory listings are not paginated by GitHub (up to
        1,000 entries; beyond that the listing is truncated, ADR-0015). A 404 on a subdirectory
        means it does not exist; a 404 on the root (repo missing, not accessible, or empty) and every
        other error is raised as ``httpx.HTTPStatusError`` for ``classify_response`` (ADR-0011)."""
        found: list[RepoFile] = []
        for directory, configured in group_doc_paths(paths).items():
            if directory and any(f.size >= min_bytes for f in found):
                # The root already has a guide that counts: a subdirectory listing can only add
                # detail, and its error (403/5xx) must not fail a ready repo (QA-R2).
                break
            suffix = "/" + "/".join(quote(seg, safe="") for seg in directory.split("/")) if directory else ""
            try:
                resp = await self._request("GET", f"/repos/{repo_full_name}/contents{suffix}")
            except httpx.HTTPStatusError as exc:
                if directory and exc.response.status_code == 404:
                    continue
                raise
            found.extend(match_doc_entries(directory, configured, resp.json()))
        return found
