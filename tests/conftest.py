import hashlib
import hmac
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from odin.config import Settings
from odin.db.models import Base, Repository
from odin.github.client import IssueComment, IssueSnapshot, RepoFile, group_doc_paths, match_doc_entries
from odin.main import create_app

# Hermetic: odin-worker's startup sandbox sweep would call the real docker CLI (ADR-0014).
# Tests that exercise the sweep pass sandbox_sweep_on_start=True and a fake runner explicitly.
os.environ["ODIN_SANDBOX_SWEEP_ON_START"] = "false"

# Docker integration tests (test_sandbox_docker.py, test_qa_4.py, test_gateway_docker.py; marker
# ``docker``) use this label prefix, so they never touch the installation's real proxies, egress
# network, gateways or sandboxes ("odin"). The session removes the test proxies, gateways, networks
# and helper containers at the end (the test sandboxes remove themselves). The proxy and gateway
# images (odin-sandbox-proxy:trixie, odin-llm-gateway:py3.12-trixie) are kept.
DOCKER_TEST_PREFIX = "odintest"


@pytest.fixture(scope="session", autouse=True)
def _remove_docker_test_objects() -> Iterator[None]:
    yield
    if shutil.which("docker") is None:
        return

    def docker(*args: str) -> str:
        try:
            res = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)  # noqa: S603, S607
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return res.stdout

    p = DOCKER_TEST_PREFIX
    if f"{p}-" not in docker("ps", "-a", "--format", "{{.Names}}") + docker("network", "ls", "--format", "{{.Name}}"):
        return
    for label in (f"{p}.proxy=true", f"{p}.gateway=true", f"{p}.test=true"):
        ids = docker("ps", "-aq", "--filter", f"label={label}").split()
        if ids:
            docker("rm", "--force", "--volumes", *ids)
    for label in (f"{p}.managed=true", f"{p}.test=true"):
        for net in docker("network", "ls", "--filter", f"label={label}", "--format", "{{.Name}}").split():
            docker("network", "rm", net)
    docker("network", "rm", f"{p}-sandbox-egress")


WEBHOOK_SECRET = "test-secret"
API_TOKEN = "test-token"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr(WEBHOOK_SECRET),
        api_token=SecretStr(API_TOKEN),
        github_bot_login="odin-bot",
        # Hermetic: never pick up a real key from a developer's .env.
        anthropic_api_key=SecretStr(""),
        # Pinned so the tests don't depend on the defaults (decision 27 changed them; tests of the
        # defaults build ``Settings`` themselves).
        task_budget_usd=1.0,
        context_model="claude-opus-5-5",
        developer_model="claude-sonnet-5-5",
        qa_model="claude-sonnet-5-5",
        reviewer_model="claude-sonnet-5-5",
    )


@pytest.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def session(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with sessionmaker() as s:
        yield s


@pytest.fixture
async def repo(session: AsyncSession) -> Repository:
    r = Repository(full_name="acme/shop", trigger_label="agent")
    session.add(r)
    await session.commit()
    return r


@pytest.fixture
async def client(settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncClient]:
    app = create_app(settings=settings, sessionmaker=sessionmaker)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c


def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


async def send_webhook(client: AsyncClient, event: str, payload: dict[str, Any], delivery: str) -> Any:
    body = json.dumps(payload).encode()
    return await client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": sign(body),
            "Content-Type": "application/json",
        },
    )


ISSUE_AUTHOR = "alice"


def issue_payload(
    action: str, number: int = 7, label: str | None = "agent", sender: str = ISSUE_AUTHOR
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "repository": {"full_name": "acme/shop"},
        "sender": {"login": sender, "type": "User"},
        "issue": {
            "number": number,
            "title": "Fix the cart",
            "state": "open",
            "html_url": "https://gh/acme/shop/issues/7",
            "user": {"login": ISSUE_AUTHOR},
            # Realistic: GitHub always sends this. The author labelling their own issue is an
            # insider here; an outsider author labelling looks like a template (ADR-0010).
            "author_association": "OWNER",
        },
    }
    if label is not None:
        payload["label"] = {"name": label}
    if action == "edited":
        payload["changes"] = {"body": {"from": "old"}}
    return payload


def comment_payload(
    body: str, sender: str = ISSUE_AUTHOR, association: str = "NONE", number: int = 7, comment_id: int = 99
) -> dict[str, Any]:
    return {
        "action": "created",
        "repository": {"full_name": "acme/shop"},
        "sender": {"login": sender, "type": "User"},
        "issue": {"number": number, "title": "Fix the cart", "state": "open", "user": {"login": ISSUE_AUTHOR}},
        "comment": {"id": comment_id, "body": body, "user": {"login": sender}, "author_association": association},
    }


# A ready repository by default: a root CLAUDE.md comfortably above the minimum size (ADR-0015).
DEFAULT_REPO_TREE: dict[str, list[dict[str, Any]]] = {"": [{"name": "CLAUDE.md", "type": "file", "size": 4096}]}


class FakeGitHub:
    def __init__(self, body: str = "Fix the cart issue.", tree: dict[str, Any] | None = None) -> None:
        self.body = body
        self.comments: list[IssueComment] = []
        self.posted: list[str] = []
        # Contents-API listings by directory ("" = root). A missing directory 404s; a root that
        # is missing raises the same HTTPStatusError the real client would.
        self.tree: dict[str, Any] = dict(DEFAULT_REPO_TREE if tree is None else tree)
        self.contents_calls: list[str] = []
        # Branches on "GitHub" (name -> head); the developer tests' fake publisher pushes here.
        self.branches: dict[str, str] = {}

    async def find_agent_docs(self, repo_full_name: str, paths: Sequence[str], *, min_bytes: int = 1) -> list[RepoFile]:
        found: list[RepoFile] = []
        for directory, configured in group_doc_paths(paths).items():
            if directory and any(f.size >= min_bytes for f in found):
                break  # same early stop as the real client (QA-R2)
            self.contents_calls.append(directory)
            if directory not in self.tree:
                if directory:
                    continue
                req = httpx.Request("GET", f"https://api.github.com/repos/{repo_full_name}/contents")
                raise httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))
            found.extend(match_doc_entries(directory, configured, self.tree[directory]))
        return found

    async def git_token(self) -> SecretStr:
        return SecretStr("ghs_fake-installation-token")

    async def branch_head(self, repo_full_name: str, branch: str) -> str | None:
        return self.branches.get(branch)

    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> IssueSnapshot:
        return IssueSnapshot(
            repo_full_name=repo_full_name,
            number=number,
            title="Fix the cart",
            body=self.body,
            author=ISSUE_AUTHOR,
            labels=["agent"],
            url="https://gh/x",
            comments=list(self.comments),
        )

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        self.posted.append(body)
        self.comments.append(IssueComment(1000 + len(self.posted), "odin-bot", True, body, datetime.now(UTC), "NONE"))
        return 1000 + len(self.posted)

    def add_comment(self, author: str, body: str, association: str = "NONE") -> None:
        self.comments.append(IssueComment(len(self.comments) + 1, author, False, body, datetime.now(UTC), association))
