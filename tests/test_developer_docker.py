# ruff: noqa: S603, S607, S108, ASYNC221
"""End-to-end test of the developer step (ADR-0017): the **pinned real Claude Code** runs headless
in a real sandbox, through the real per-run LLM gateway, against a **recording fake Anthropic
upstream** (scripted SSE answers; no real API call, ever). Odin then publishes the branch to a
local "GitHub" (a bare repository reached over ``file://``).

Marked ``docker`` and ``online`` (the first run downloads Claude Code, ~400 MB, into the host cache
``ODIN_CLAUDE_CODE_CACHE_DIR``/``~/.cache/odin/claude-code``, and the gateway/proxy images may
need building). Run with ``uv run pytest -q -m "docker or online"``.

The fake answers like the Messages API: the first request of the session (it offers the ``Bash``
tool and carries no tool result) gets a ``tool_use`` that writes a file and commits it; every
other request gets a text ``end_turn``. The gateway's internal ``count_tokens`` call is answered
too. It logs each request (path, credential headers, model, betas) for the assertions.
"""

import dataclasses
import io
import json
import subprocess
import tarfile
import textwrap
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.agents.usage import AgentUsage, usage_sink
from odin.config import Settings
from odin.db.models import Clarification, Repository, Task, TaskEvent
from odin.domain.states import TaskState
from odin.orchestrator.develop import DeveloperDeps, new_run_id, run_development
from odin.sandbox.claude_code import ClaudeCodeConfig, ClaudeCodeInstaller
from odin.sandbox.clone import CloneSource
from odin.sandbox.docker import DockerSandbox, SandboxConfig
from odin.sandbox.gateway import DUMMY_API_KEY, GatewayConfig, gateway_dockerfile
from odin.sandbox.network import ensure_image
from odin.sandbox.push import HostBranchPublisher
from odin.services.budget import USAGE_EVENT, record_usage
from tests.conftest import FakeGitHub
from tests.test_sandbox_docker import ENV_IMAGE, PREFIX, _docker_available, _git, write_odin_env

pytestmark = [
    pytest.mark.docker,
    pytest.mark.online,
    pytest.mark.skipif(not _docker_available(), reason="Docker is not available"),
]

KEY = "sk-ant-api03-odintest-" + uuid.uuid4().hex + "-not-a-real-key"
SONNET = "claude-sonnet-5-5"

FAKE_UPSTREAM = textwrap.dedent(
    """
    import json, sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    # Output tokens billed for the tool_use answer (a large value spends the run's budget).
    TOOL_OUTPUT_TOKENS = int(sys.argv[1])
    COMMAND = ("printf 'hello from odin\\\\n' > hello.txt && git add hello.txt"
               " && git commit -q -m 'Add hello.txt' && echo committed")

    def usage(output):
        return {"input_tokens": 100, "output_tokens": output,
                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}

    def sse(blocks, stop, output):
        ev = [{"type": "message_start", "message": {"id": "msg_fake", "type": "message", "role": "assistant",
               "model": "claude-sonnet-5-5", "content": [], "stop_reason": None, "stop_sequence": None,
               "usage": usage(1)}}]
        for i, b in enumerate(blocks):
            if b["type"] == "text":
                ev.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
                ev.append({"type": "content_block_delta", "index": i,
                           "delta": {"type": "text_delta", "text": b["text"]}})
            else:
                ev.append({"type": "content_block_start", "index": i, "content_block": {
                    "type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}})
                ev.append({"type": "content_block_delta", "index": i, "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(b["input"])}})
            ev.append({"type": "content_block_stop", "index": i})
        ev.append({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                   "usage": {"output_tokens": output}})
        ev.append({"type": "message_stop"})
        return "".join(f"event: {d['type']}\\ndata: {json.dumps(d)}\\n\\n" for d in ev).encode()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _send(self, data, ctype):
            self.send_response(200)
            self.send_header("content-type", ctype)
            self.send_header("request-id", "req_fake")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            msgs = body.get("messages") or []
            content = msgs[-1].get("content") if msgs else None
            has_result = isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content)
            tools = [t.get("name") for t in body.get("tools") or []]
            print(json.dumps({"path": self.path, "x_api_key": self.headers.get("x-api-key"),
                              "authorization": self.headers.get("authorization"),
                              "beta": self.headers.get("anthropic-beta"), "model": body.get("model"),
                              "max_tokens": body.get("max_tokens"), "tools": tools, "has_result": has_result}),
                  flush=True)
            if self.path.startswith("/v1/messages/count_tokens"):
                self._send(json.dumps({"input_tokens": 1000}).encode(), "application/json")
                return
            if "Bash" in tools and not has_result:
                blocks = [{"type": "tool_use", "id": "toolu_odin1", "name": "Bash",
                           "input": {"command": COMMAND, "description": "Write and commit hello.txt"}}]
                stop, output = "tool_use", TOOL_OUTPUT_TOKENS
            else:
                blocks, stop, output = [{"type": "text", "text": "Added hello.txt and committed it."}], "end_turn", 20
            if body.get("stream"):
                self._send(sse(blocks, stop, output), "text/event-stream")
            else:
                self._send(json.dumps({"id": "msg_fake", "type": "message", "role": "assistant",
                                       "model": body.get("model"), "content": blocks, "stop_reason": stop,
                                       "stop_sequence": None, "usage": usage(output)}).encode(), "application/json")

    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
    """
)


def _docker(*args: str, check: bool = True) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check).stdout.strip()


@dataclasses.dataclass
class Fake:
    name: str
    network: str

    def requests(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in _docker("logs", self.name).splitlines() if line.startswith("{")]


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url="sqlite+aiosqlite://",
        anthropic_api_key=SecretStr(KEY),
        github_bot_login="odin-bot",
        sandbox_tmp_dir=str(staging),
        sandbox_memory="2g",
        sandbox_cpus=2.0,
        sandbox_pids_limit=512,
        sandbox_label_prefix=PREFIX,
        sandbox_env_image=ENV_IMAGE,
        # The fake upstream listens on 8080 and has a private Docker address (see test_gateway_docker).
        sandbox_proxy_allowed_ports=[80, 443, 8080],
        sandbox_proxy_connect_ports=[443, 8080],
        sandbox_proxy_blocked_cidrs=["203.0.113.0/24"],
        developer_timeout_seconds=600,
        developer_max_turns=10,
        # Pinned: these tests were written for the pre-chunk-7 defaults (Sonnet, $1).
        **({"default_model": "claude-sonnet-5-5", "task_budget_usd": 1.0} | kw),
    )


async def _start_fake(settings: Settings, tool_output_tokens: int) -> Fake:
    sb = DockerSandbox(SandboxConfig.from_settings(settings), worker_id="pytest")
    image = settings.gateway_image  # has python3; built by Odin if missing
    await ensure_image(sb.cli, image, build=True, dockerfile=gateway_dockerfile, timeout=900, what="test")
    name = network = f"{PREFIX}-devfake-{uuid.uuid4().hex[:8]}"
    _docker("network", "create", "--label", f"{PREFIX}.test=true", network)
    _docker("create", "--name", name, "--label", f"{PREFIX}.test=true", "--network", network,
            "--entrypoint", "python3", image, "-u", "/tmp/fake.py", str(tool_output_tokens))  # fmt: skip
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = FAKE_UPSTREAM.encode()
        ti = tarfile.TarInfo("tmp/fake.py")
        ti.size, ti.mode = len(data), 0o644
        tar.addfile(ti, io.BytesIO(data))
    subprocess.run(["docker", "cp", "-", f"{name}:/"], input=buf.getvalue(), check=True, capture_output=True)
    _docker("start", name)
    return Fake(name, network)


def _stop_fake(fake: Fake) -> None:
    _docker("rm", "-f", fake.name, check=False)
    for proxy in _docker("network", "inspect", "-f", "{{range .Containers}}{{.Name}} {{end}}", fake.network,
                         check=False).split():  # fmt: skip
        _docker("network", "disconnect", "-f", fake.network, proxy, check=False)
    _docker("network", "rm", fake.network, check=False)


@dataclasses.dataclass
class Rig:
    settings: Settings
    deps: DeveloperDeps
    fake: Fake
    origin: Path
    sandbox: DockerSandbox


@pytest.fixture
async def rig_factory(tmp_path: Path) -> AsyncIterator[Any]:
    fakes: list[Fake] = []

    async def make(tool_output_tokens: int = 20) -> Rig:
        settings = _settings(tmp_path)
        fake = await _start_fake(settings, tool_output_tokens)
        fakes.append(fake)
        config = SandboxConfig.from_settings(settings)
        gw_cfg = dataclasses.replace(
            GatewayConfig.from_settings(settings), upstream_url=f"http://{fake.name}:8080", allow_insecure_upstream=True
        )
        sandbox = DockerSandbox(dataclasses.replace(config, gateway=gw_cfg), worker_id="pytest:dev",
                                anthropic_api_key=settings.anthropic_api_key)  # fmt: skip
        proxy = await sandbox.networks.ensure_proxy()
        assert proxy is not None
        _docker("network", "connect", fake.network, proxy)  # the fake sits "on the internet side"

        work = tmp_path / "work"
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
        (work / "README.md").write_text("hello\n")
        (work / "CLAUDE.md").write_text("# Demo\nA demo repository for Odin's tests. No tests to run.\n" * 5)
        write_odin_env(work, checks={"hello": "test -s hello.txt"})
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", "init")
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(origin)], check=True)

        deps = DeveloperDeps(
            sandbox=sandbox,
            installer=ClaudeCodeInstaller(ClaudeCodeConfig.from_settings(settings)),
            publisher=HostBranchPublisher(sandbox.git, tmp_dir=config.tmp_dir),
            tmp_dir=config.tmp_dir,
            clone_source=lambda _name, _token: CloneSource(url=origin.as_uri()),
        )
        return Rig(settings, deps, fake, origin, sandbox)

    try:
        yield make
    finally:
        for fake in fakes:
            _stop_fake(fake)


def _sink(sessionmaker: async_sessionmaker[AsyncSession], task_id: int, settings: Settings) -> Any:
    async def record(usage: AgentUsage) -> None:
        async with sessionmaker() as s:
            await record_usage(s, task_id, usage, settings.price_table(), {"source": "test"})
            await s.commit()

    return usage_sink(record)


async def _task(session: AsyncSession, *, budget: float | None = None) -> Task:
    repo = Repository(full_name="acme/demo", trigger_label="agent", budget_usd=budget)
    session.add(repo)
    await session.flush()
    task = Task(
        repository_id=repo.id,
        issue_number=5,
        issue_title="Add hello",
        state=TaskState.IMPLEMENTING,
        validated_requirements={"issue_type": "feature", "requirements": ["Add hello.txt"], "acceptance_criteria": []},
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


def _origin_branch(origin: Path) -> str | None:
    res = subprocess.run(["git", "-C", str(origin), "rev-parse", "--verify", "--quiet", "refs/heads/odin/issue-5"],
                         capture_output=True, text=True)  # fmt: skip
    return res.stdout.strip() or None


async def _events(session: AsyncSession, task: Task, kind: str) -> list[dict[str, Any]]:
    rows = await session.execute(select(TaskEvent.payload).where(TaskEvent.task_id == task.id, TaskEvent.kind == kind))
    return [dict(p) for p in rows.scalars()]


async def test_claude_code_implements_and_odin_publishes_the_branch(
    rig_factory: Any, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    rig: Rig = await rig_factory()
    task = await _task(session)
    github = FakeGitHub(body="Please add a hello.txt file.")
    with _sink(sessionmaker, task.id, rig.settings):
        await run_development(
            session, task, github, rig.deps, rig.settings, spent_usd=0.0, run_id=new_run_id(task.version)
        )
    await session.commit()

    assert task.state is TaskState.QA_IN_PROGRESS, await _events(session, task, "developer.completed")
    (done,) = await _events(session, task, "developer.completed")
    tip = _origin_branch(rig.origin)
    assert tip is not None and done["head_sha"] == tip == task.head_sha and task.branch_name == "odin/issue-5"
    assert done["commits"] == 1 and done["pushed"] is True and done["end"] == "completed"
    assert subprocess.run(["git", "-C", str(rig.origin), "show", f"{tip}:hello.txt"], capture_output=True,
                          text=True, check=True).stdout == "hello from odin\n"  # fmt: skip
    log = subprocess.run(["git", "-C", str(rig.origin), "log", "-1", "--format=%an <%ae>|%s", tip],
                         capture_output=True, text=True, check=True).stdout.strip()  # fmt: skip
    assert log == f"{rig.settings.developer_git_name} <{rig.settings.developer_git_email}>|Add hello.txt"
    # Claude Code's own view of the run.
    assert done["claude_code_version"] == rig.settings.claude_code_version and done["model"] == SONNET
    assert done["subtype"] == "success" and done["is_error"] is False and done["exit_code"] == 0
    # The gateway saw nothing to strip or refuse (no betas_stripped, no 400s).
    assert done["betas_stripped"] == [] and done["gateway_refusals"] == []
    assert github.posted == []

    # Every request reached the fake through the gateway with the real key only, for an allowed
    # model; the dummy key never left the sandbox.
    requests = rig.fake.requests()
    messages = [r for r in requests if r["path"].split("?")[0] == "/v1/messages"]
    assert len(messages) == 2 and [r["has_result"] for r in messages] == [False, True]
    assert all(r["x_api_key"] == KEY and r["authorization"] is None for r in requests)
    assert all(r["model"] == SONNET for r in requests)
    assert all(r["max_tokens"] <= rig.settings.gateway_max_output_tokens for r in messages)
    assert DUMMY_API_KEY not in json.dumps(requests)
    print("betas seen:", sorted({r["beta"] for r in messages}))

    # Usage: one agent.usage event per metered request, attributed to this run.
    usage = await _events(session, task, USAGE_EVENT)
    assert sorted(u["seq"] for u in usage) == [1, 2] and all(u["role"] == "developer" for u in usage)
    # Cleanup: no container or gateway of this run is left.
    assert _docker("ps", "-a", "--filter", f"label={PREFIX}.task={task.id}", "--format", "{{.Names}}") == ""


async def test_gateway_budget_refusal_mid_run_pushes_partial_branch_and_blocks(
    rig_factory: Any, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    # The tool_use answer is billed 58 000 output tokens ($0.58 on Sonnet): of a $0.60 budget too
    # little is left for the next request (worst case at least 2048 output tokens), so the gateway
    # refuses it with 402 budget_insufficient. Claude Code then stops (observed: exit 1, result
    # ``is_error`` with terminal_reason ``api_error``, no retry), the commit is already made.
    rig: Rig = await rig_factory(tool_output_tokens=58_000)
    task = await _task(session, budget=0.60)
    github = FakeGitHub(body="Please add a hello.txt file.")
    with _sink(sessionmaker, task.id, rig.settings):
        await run_development(
            session, task, github, rig.deps, rig.settings, spent_usd=0.0, run_id=new_run_id(task.version)
        )
    await session.commit()

    assert task.state is TaskState.BLOCKED
    (stopped,) = await _events(session, task, "developer.stopped")
    print("observed after a gateway 402:", {k: stopped[k] for k in ("exit_code", "subtype", "is_error",
          "terminal_reason", "api_retries", "gateway_refusals", "num_turns")})  # fmt: skip
    assert stopped["end"] == "budget"
    assert {"status": 402, "reason": "budget_insufficient"} in stopped["gateway_refusals"]
    assert stopped["exit_code"] == 1 and stopped["is_error"] is True and stopped["api_retries"] == 0
    tip = _origin_branch(rig.origin)
    assert tip is not None and stopped["head_sha"] == tip and stopped["commits"] == 1
    (comment,) = github.posted
    assert "budget is used up" in comment and "`odin/issue-5`" in comment and "(1 commit)" in comment
    assert "$0.58" in comment and "$0.60" in comment
    (clar,) = (await session.execute(select(Clarification).where(Clarification.task_id == task.id))).scalars()
    assert clar.kind == "developer_budget"
    # Only the first request reached the upstream; the refused one never left the gateway.
    messages = [r for r in rig.fake.requests() if r["path"].split("?")[0] == "/v1/messages"]
    assert len(messages) == 1


async def test_turn_limit_pushes_partial_branch_and_blocks(
    rig_factory: Any, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    # One turn: the first answer is a tool_use (writes and commits hello.txt); Claude Code then hits
    # ``--max-turns 1`` before asking again. Observed (2.1.332): exit 1, subtype error_max_turns.
    rig: Rig = await rig_factory()
    settings = rig.settings.model_copy(update={"developer_max_turns": 1})
    task = await _task(session)
    github = FakeGitHub(body="Please add a hello.txt file.")
    with _sink(sessionmaker, task.id, settings):
        await run_development(session, task, github, rig.deps, settings, spent_usd=0.0, run_id=new_run_id(task.version))
    await session.commit()

    events = await _events(session, task, "developer.stopped")
    print("observed at the turn limit:", [{k: e.get(k) for k in ("exit_code", "subtype", "is_error",
          "terminal_reason", "num_turns", "end")} for e in events])  # fmt: skip
    assert task.state is TaskState.BLOCKED
    (stopped,) = events
    assert stopped["end"] == "max_turns" and stopped["subtype"] == "error_max_turns"
    assert stopped["exit_code"] == 1 and stopped["is_error"] is True
    tip = _origin_branch(rig.origin)
    assert tip is not None and stopped["head_sha"] == tip and stopped["commits"] == 1
    (comment,) = github.posted
    assert "limit of 1 agent turns" in comment and "(1 commit)" in comment


def _earlier_run_then_main_moves(rig: Rig, tmp_path: Path, files: dict[str, str]) -> tuple[str, str]:
    """An earlier run left ``odin/issue-5`` on the remote (``files`` committed on the old default
    head), then the default branch moved on. Returns (the branch head, the new default head)."""
    work = tmp_path / f"earlier-{uuid.uuid4().hex[:6]}"
    _git(tmp_path, "clone", "-q", str(rig.origin), str(work))
    _git(work, "checkout", "-q", "-b", "odin/issue-5")
    for name, text in files.items():
        (work / name).write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "earlier run")
    _git(work, "push", "-q", "origin", "odin/issue-5")
    branch_head = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "main")
    (work / "later.txt").write_text("merged meanwhile\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "main moves on")
    _git(work, "push", "-q", "origin", "main")
    return branch_head, _git(work, "rev-parse", "HEAD")


async def test_resumed_branch_is_published_after_the_default_branch_moved(
    rig_factory: Any, tmp_path: Path, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Review 6b H1: the resumed branch is built on an older default-branch commit; this run's new
    commit is published on top of it (before the fix: permanent PushError, BLOCKED)."""
    rig: Rig = await rig_factory()
    earlier, main = _earlier_run_then_main_moves(rig, tmp_path, {"earlier.txt": "from the first run\n"})
    task = await _task(session)
    github = FakeGitHub(body="Please add a hello.txt file.")
    with _sink(sessionmaker, task.id, rig.settings):
        await run_development(
            session, task, github, rig.deps, rig.settings, spent_usd=0.0, run_id=new_run_id(task.version)
        )
    await session.commit()

    assert task.state is TaskState.QA_IN_PROGRESS, await _events(session, task, "developer.completed")
    (done,) = await _events(session, task, "developer.completed")
    tip = _origin_branch(rig.origin)
    assert tip is not None and tip != earlier and done["head_sha"] == tip
    assert done["resumed"] is True and done["start_sha"] == earlier and done["base_sha"] == main
    assert done["commits"] == 2 and done["new_commits"] == 1
    parent = subprocess.run(["git", "-C", str(rig.origin), "rev-parse", f"{tip}^"], capture_output=True, text=True,
                            check=True).stdout.strip()  # fmt: skip
    assert parent == earlier  # built on the earlier run's work, which is kept
    assert github.posted == []


async def test_resumed_run_without_a_new_commit_goes_to_qa_on_the_existing_head(
    rig_factory: Any, tmp_path: Path, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Review 6b H1 + chunk 7 (ADR-0018): the earlier run's commit is not this run's change, so nothing
    is pushed; but the branch already holds work, so QA checks the existing head instead of the
    no-changes BLOCKED (a first run without commits still BLOCKs)."""
    rig: Rig = await rig_factory()
    earlier, _ = _earlier_run_then_main_moves(rig, tmp_path, {"hello.txt": "hello from odin\n"})
    task = await _task(session)
    # This task's own earlier run pushed that head (review L1: another task's branch is not resumed work).
    task.branch_name, task.head_sha = "odin/issue-5", earlier
    await session.commit()
    github = FakeGitHub(body="Please add a hello.txt file.")
    with _sink(sessionmaker, task.id, rig.settings):
        await run_development(
            session, task, github, rig.deps, rig.settings, spent_usd=0.0, run_id=new_run_id(task.version)
        )
    await session.commit()

    assert task.state is TaskState.QA_IN_PROGRESS
    assert await _events(session, task, "developer.no_changes") == []
    (done,) = await _events(session, task, "developer.completed")
    assert done["resumed"] is True and done["has_new_commits"] is False and done["new_commits"] == 0
    assert _origin_branch(rig.origin) == earlier and task.head_sha == earlier
    assert github.posted == []
