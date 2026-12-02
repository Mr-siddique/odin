"""Thin GitHub REST client. Everything else depends on the ``GitHubGateway`` protocol so
tests can use a fake and the transport (REST, GraphQL, App auth) can change freely."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx


@dataclass(frozen=True)
class IssueComment:
    id: int
    author: str
    author_is_bot: bool
    body: str
    created_at: datetime
    # GitHub's relationship of the author to the repo: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...
    author_association: str = "NONE"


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


class GitHubGateway(Protocol):
    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> IssueSnapshot: ...

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        """Post a comment and return its id."""
        ...


class GitHubClient:
    def __init__(self, token: str, api_url: str = "https://api.github.com") -> None:
        self._http = httpx.AsyncClient(
            base_url=api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _paginate(self, url: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = url
        params: dict[str, Any] | None = {"per_page": 100}
        while next_url:
            resp = await self._http.get(next_url, params=params)
            resp.raise_for_status()
            items.extend(resp.json())
            next_url = resp.links.get("next", {}).get("url")
            params = None  # the "next" link already carries query params
        return items

    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> IssueSnapshot:
        resp = await self._http.get(f"/repos/{repo_full_name}/issues/{number}")
        resp.raise_for_status()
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
                )
                for c in raw_comments
            ],
        )

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        resp = await self._http.post(f"/repos/{repo_full_name}/issues/{number}/comments", json={"body": body})
        resp.raise_for_status()
        return int(resp.json()["id"])
