# ruff: noqa: S603, S607, S108, ASYNC221
"""End-to-end test of the developer -> QA -> reviewer loop (chunks 7/8, ADR-0018, ADR-0019) with the
**pinned real Claude Code** in real sandboxes, through the real per-run LLM gateway, against a
**recording fake Anthropic upstream** (scripted answers; no real API call, ever), publishing to a
local bare "GitHub".

developer run -> QA requests changes -> developer fix (answers QA's finding) -> QA approves ->
the reviewer requests changes -> developer fix (answers the reviewer's finding) -> QA approves ->
the reviewer approves -> APPROVED -> Odin's final checks -> PR_CREATED, the branch pushed after
each developer round, both final approvals on the same commit.

Marked ``docker`` and ``online`` like ``tests/test_developer_docker.py`` (whose fixtures and helpers
this file reuses). Run with ``uv run pytest -q -m "docker or online"``.

The fake picks its scripted ``tool_use`` from what it sees in the first request of a Claude Code
session: Odin's QA rules ("Odin QA run"), the reviewer's ("Odin senior review") or the fix-round
rules ("## Fix round"), told apart by the earlier findings in the task; else the first developer
run. Every request carrying a tool result gets a text ``end_turn``. The QA and review "agents" write
their reports with the commit they find at HEAD.
"""

import dataclasses
import io
import json
import subprocess
import tarfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.db.models import Approval, Finding
from odin.domain.gates import ApprovalKind
from odin.domain.states import TaskState
from odin.orchestrator.develop import DeveloperDeps, new_run_id, run_development
from odin.orchestrator.pr import run_pr
from odin.orchestrator.qa import run_qa
from odin.orchestrator.review import run_review
from odin.sandbox.claude_code import ClaudeCodeConfig, ClaudeCodeInstaller
from odin.sandbox.clone import CloneSource
from odin.sandbox.docker import DockerSandbox, SandboxConfig
from odin.sandbox.gateway import DUMMY_API_KEY, GatewayConfig, gateway_dockerfile
from odin.sandbox.network import ensure_image
from odin.sandbox.push import HostBranchPublisher
from odin.services.budget import USAGE_EVENT
from odin.services.findings import load_loop_context, pr_gate
from tests.conftest import FakeGitHub
from tests.test_developer_docker import (
    KEY,
    Fake,
    _docker,
    _events,
    _origin_branch,
    _settings,
    _sink,
    _stop_fake,
    _task,
)
from tests.test_sandbox_docker import PREFIX, _docker_available, _git, write_odin_env

pytestmark = [
    pytest.mark.docker,
    pytest.mark.online,
    pytest.mark.skipif(not _docker_available(), reason="Docker is not available"),
]

FAKE_LOOP_UPSTREAM = r"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FINDING = {"id": "f1", "severity": "blocking", "category": "requirement",
           "summary": "hello.txt does not greet the world", "file": "hello.txt", "line": 1,
           "evidence": "hello.txt:1 reads hello from odin", "requirement_ref": "Say hello world",
           "reasoning": "The issue asks for hello world.", "suggestion": "Write hello world."}
REVIEW_FINDING = {"id": "review-r1", "severity": "blocking", "category": "maintainability",
                  "summary": "README does not mention hello.txt", "file": "README.md", "line": 1,
                  "evidence": "README.md:1 only says hello", "requirement_ref": "Add hello.txt",
                  "reasoning": "New files should be documented.", "suggestion": "Mention hello.txt in README.md."}
REQUEST_CHANGES = {"checks": [], "decision": "changes_requested", "findings": [FINDING]}
REVIEW_CHANGES = {"checks": [], "decision": "changes_requested", "findings": [REVIEW_FINDING]}
APPROVE = {"checks": [], "decision": "approve", "findings": []}
RESPONSES = {"responses": [{"finding_id": "f1", "status": "fixed", "explanation": "hello.txt says hello world."}]}
REVIEW_RESPONSES = {"responses": [{"finding_id": "review-r1", "status": "fixed",
                                   "explanation": "README.md mentions hello.txt."}]}


def report_command(report, name="qa-report.json"):
    # The agent reports on the commit it finds at HEAD (Odin gives it in the prompt too).
    body = json.dumps(report)[1:]  # without the opening brace: the sha goes first
    return ("mkdir -p .git/odin && sha=$(git rev-parse HEAD) && printf '{\"commit_sha\": \"%s\", %s' "
            "\"$sha\" '" + body + "' > .git/odin/" + name + " && echo reported")


COMMANDS = {
    "develop": ("printf 'hello from odin\\n' > hello.txt && git add hello.txt"
                " && git commit -q -m 'Add hello.txt' && echo committed"),
    "qa1": report_command(REQUEST_CHANGES),
    "fix1": ("printf 'hello world\\n' > hello.txt && git commit -q -am 'Greet the world'"
             " && printf '%s' '" + json.dumps(RESPONSES) + "' > .git/odin/responses.json && echo fixed"),
    "qa2": report_command(APPROVE),
    "review1": report_command(REVIEW_CHANGES, "review-report.json"),
    "fix2": ("printf 'hello.txt greets the world\\n' >> README.md && git commit -q -am 'Document hello.txt'"
             " && printf '%s' '" + json.dumps(REVIEW_RESPONSES) + "' > .git/odin/responses.json && echo fixed"),
    "qa3": report_command(APPROVE),
    "review2": report_command(APPROVE, "review-report.json"),
}


def usage(output):
    return {"input_tokens": 100, "output_tokens": output, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0}


def sse(model, blocks, stop, output):
    ev = [{"type": "message_start", "message": {"id": "msg_fake", "type": "message", "role": "assistant",
           "model": model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage(1)}}]
    for i, b in enumerate(blocks):
        if b["type"] == "text":
            ev.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
            ev.append({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b["text"]}})
        else:
            ev.append({"type": "content_block_start", "index": i, "content_block": {
                "type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}})
            ev.append({"type": "content_block_delta", "index": i, "delta": {
                "type": "input_json_delta", "partial_json": json.dumps(b["input"])}})
        ev.append({"type": "content_block_stop", "index": i})
    ev.append({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
               "usage": {"output_tokens": output}})
    ev.append({"type": "message_stop"})
    return "".join("event: %s\ndata: %s\n\n" % (d["type"], json.dumps(d)) for d in ev).encode()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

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
        system, task = json.dumps(body.get("system")), json.dumps(msgs[:1])
        # Earlier findings in the task: none (first rounds), QA's f1, or the reviewer's review-r1.
        reviewed = "review-r1" in task
        if "Odin QA run" in system:
            role = "qa3" if reviewed else "qa2" if "open_findings" in task else "qa1"
        elif "Odin senior review" in system:
            role = "review2" if reviewed else "review1"
        elif "## Fix round" in system:
            role = "fix2" if reviewed else "fix1"
        else:
            role = "develop"
        print(json.dumps({"path": self.path, "x_api_key": self.headers.get("x-api-key"),
                          "authorization": self.headers.get("authorization"), "model": body.get("model"),
                          "tools": tools, "has_result": has_result, "role": role}), flush=True)
        if self.path.startswith("/v1/messages/count_tokens"):
            self._send(json.dumps({"input_tokens": 1000}).encode(), "application/json")
            return
        if "Bash" in tools and not has_result:
            blocks = [{"type": "tool_use", "id": "toolu_" + role, "name": "Bash",
                       "input": {"command": COMMANDS[role], "description": "Odin test step " + role}}]
            stop, output = "tool_use", 20
        else:
            blocks, stop, output = [{"type": "text", "text": "Done: " + role + "."}], "end_turn", 20
        model = body.get("model")
        if body.get("stream"):
            self._send(sse(model, blocks, stop, output), "text/event-stream")
        else:
            self._send(json.dumps({"id": "msg_fake", "type": "message", "role": "assistant", "model": model,
                                   "content": blocks, "stop_reason": stop, "stop_sequence": None,
                                   "usage": usage(output)}).encode(), "application/json")


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
"""


async def _start_loop_fake(settings: Any) -> Fake:
    sb = DockerSandbox(SandboxConfig.from_settings(settings), worker_id="pytest")
    image = settings.gateway_image
    await ensure_image(sb.cli, image, build=True, dockerfile=gateway_dockerfile, timeout=900, what="test")
    name = network = f"{PREFIX}-qafake-{uuid.uuid4().hex[:8]}"
    _docker("network", "create", "--label", f"{PREFIX}.test=true", network)
    _docker("create", "--name", name, "--label", f"{PREFIX}.test=true", "--network", network,
            "--entrypoint", "python3", image, "-u", "/tmp/fake.py")  # fmt: skip
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = FAKE_LOOP_UPSTREAM.encode()
        ti = tarfile.TarInfo("tmp/fake.py")
        ti.size, ti.mode = len(data), 0o644
        tar.addfile(ti, io.BytesIO(data))
    subprocess.run(["docker", "cp", "-", f"{name}:/"], input=buf.getvalue(), check=True, capture_output=True)
    _docker("start", name)
    return Fake(name, network)


@dataclasses.dataclass
class LoopRig:
    settings: Any
    deps: DeveloperDeps
    fake: Fake
    origin: Path


@pytest.fixture
async def loop_rig(tmp_path: Path) -> AsyncIterator[LoopRig]:
    settings = _settings(
        tmp_path, qa_timeout_seconds=600, qa_max_turns=10, qa_check_timeout_seconds=60,
        reviewer_timeout_seconds=600, reviewer_max_turns=10,
    )  # fmt: skip
    fake = await _start_loop_fake(settings)
    try:
        config = SandboxConfig.from_settings(settings)
        gw_cfg = dataclasses.replace(
            GatewayConfig.from_settings(settings), upstream_url=f"http://{fake.name}:8080", allow_insecure_upstream=True
        )
        sandbox = DockerSandbox(dataclasses.replace(config, gateway=gw_cfg), worker_id="pytest:qa",
                                anthropic_api_key=settings.anthropic_api_key)  # fmt: skip
        proxy = await sandbox.networks.ensure_proxy()
        assert proxy is not None
        _docker("network", "connect", fake.network, proxy)

        work = tmp_path / "work"
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
        (work / "README.md").write_text("hello\n")
        (work / "CLAUDE.md").write_text("# Demo\nA demo repository for Odin's tests. Check: test -s hello.txt\n" * 5)
        # Decision 31: the checks come from the default branch's .odin/checks.toml.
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
        yield LoopRig(settings, deps, fake, origin)
    finally:
        _stop_fake(fake)


def _show(origin: Path, rev: str, path: str) -> str:
    return subprocess.run(["git", "-C", str(origin), "show", f"{rev}:{path}"], capture_output=True, text=True,
                          check=True).stdout  # fmt: skip


async def test_developer_qa_reviewer_loop_end_to_end(
    loop_rig: LoopRig, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    rig = loop_rig
    task = await _task(session)
    github = FakeGitHub(body="Please add a hello.txt file that says hello world.")
    states: list[TaskState] = []
    tips: list[str | None] = []

    async def develop() -> None:
        loop = await load_loop_context(session, task.id)
        await session.commit()
        with _sink(sessionmaker, task.id, rig.settings):
            await run_development(session, task, github, rig.deps, rig.settings, spent_usd=0.0,
                                  run_id=new_run_id(task.version), loop=loop)  # fmt: skip
        await session.commit()
        states.append(task.state)
        tips.append(_origin_branch(rig.origin))

    async def qa() -> None:
        loop = await load_loop_context(session, task.id)
        await session.commit()
        with _sink(sessionmaker, task.id, rig.settings):
            await run_qa(session, task, github, rig.deps, rig.settings, spent_usd=0.0,
                         run_id=new_run_id(task.version, prefix="q"), loop=loop)  # fmt: skip
        await session.commit()
        states.append(task.state)

    async def review() -> None:
        loop = await load_loop_context(session, task.id)
        await session.commit()
        with _sink(sessionmaker, task.id, rig.settings):
            await run_review(session, task, github, rig.deps, rig.settings, spent_usd=0.0,
                             run_id=new_run_id(task.version, prefix="r"), loop=loop)  # fmt: skip
        await session.commit()
        states.append(task.state)

    async def events() -> list[Any]:
        return [await _events(session, task, k) for k in ("developer.completed", "qa.failed", "review.failed")]

    for step in (develop, qa, develop, qa, review, develop, qa, review):
        await step()
        assert task.state not in (TaskState.BLOCKED, TaskState.FAILED), (states, await events(), github.posted)

    assert states == [
        TaskState.QA_IN_PROGRESS, TaskState.FIXING, TaskState.QA_IN_PROGRESS, TaskState.REVIEW_IN_PROGRESS,
        TaskState.FIXING, TaskState.QA_IN_PROGRESS, TaskState.REVIEW_IN_PROGRESS, TaskState.APPROVED,
    ], (states, github.posted)  # fmt: skip
    assert github.posted == []
    # Decision 26: the branch was pushed after each developer round; each fix is on top of the last.
    first, second, third = tips
    assert first is not None and second is not None and third is not None and len({first, second, third}) == 3
    assert _show(rig.origin, first, "hello.txt") == "hello from odin\n"
    assert _show(rig.origin, second, "hello.txt") == "hello world\n"
    assert "hello.txt greets the world" in _show(rig.origin, third, "README.md")
    assert task.head_sha == third and task.fix_iterations == 2 and task.branch_name == "odin/issue-5"

    # G2: every verdict is bound to the commit checked and the requirements version; the final QA
    # and review approvals are on the same commit, and the gate allows it.
    approvals = list((await session.execute(select(Approval).where(Approval.task_id == task.id)
                                            .order_by(Approval.id))).scalars())  # fmt: skip
    assert [(a.kind, a.commit_sha, a.approved) for a in approvals] == [
        (ApprovalKind.QA, first, False), (ApprovalKind.QA, second, True), (ApprovalKind.REVIEW, second, False),
        (ApprovalKind.QA, third, True), (ApprovalKind.REVIEW, third, True),
    ]  # fmt: skip
    assert all(a.requirements_version == task.requirements_version for a in approvals)
    assert [c["name"] for c in approvals[3].report["odin_checks"]] == ["hello"]
    assert approvals[3].report["odin_checks"][0]["passed"] is True
    assert (await pr_gate(session, task, head_sha=task.head_sha)).allowed
    await session.commit()
    # Each finding went to the developer, was answered and resolved by its own source's next round.
    found = {f.key: f for f in (await session.execute(select(Finding).where(Finding.task_id == task.id))).scalars()}
    assert (found["f1"].status, found["f1"].resolved_in_sha, found["f1"].response_status) == (
        "resolved",
        second,
        "fixed",
    )
    r1 = found["review-r1"]
    assert (r1.status, r1.resolved_in_sha, r1.response_status) == ("resolved", third, "fixed")

    # Every agent request reached the fake through the gateway with the real key only.
    requests = rig.fake.requests()
    roles = [r["role"] for r in requests if r["path"].split("?")[0] == "/v1/messages" and not r["has_result"]
             and "Bash" in r["tools"]]  # fmt: skip
    assert roles == ["develop", "qa1", "fix1", "qa2", "review1", "fix2", "qa3", "review2"]
    assert all(r["x_api_key"] == KEY and r["authorization"] is None for r in requests)
    assert DUMMY_API_KEY not in json.dumps(requests)
    reviewer = [r for r in requests if r["role"].startswith("review")]
    assert reviewer and all(r["model"] == rig.settings.reviewer_model for r in reviewer)
    usage = await _events(session, task, USAGE_EVENT)
    assert {u["role"] for u in usage} == {"developer", "qa", "reviewer"}
    # QA and the reviewer changed nothing in the repository (their reports live under .git/odin).
    assert await _events(session, task, "qa.repository_changed") == []
    assert await _events(session, task, "review.repository_changed") == []

    # The PR step (ADR-0020): Odin's final checks in a fresh sandbox without the LLM gateway, the
    # gate on the live head, then one ready-for-review PR (FakeGitHub's PR API) and one comment.
    github.branches["odin/issue-5"] = third
    agent_requests = len(rig.fake.requests())
    await session.commit()
    await run_pr(session, task, github, rig.deps, rig.settings, spent_usd=0.0,
                 run_id=new_run_id(task.version, prefix="p"))  # fmt: skip
    await session.commit()
    assert task.state is TaskState.PR_CREATED, (github.posted, await _events(session, task, "pr.checks_failed"))
    (pull,) = github.pulls
    assert (pull["head"], pull["base"], pull["draft"]) == ("odin/issue-5", "main", False)
    for part in ("Closes #5", "`hello.txt`", "`hello` (`test -s hello.txt`): passed"):
        assert part in pull["body"], (part, pull["body"])
    assert task.pr_number == 100 and len(github.posted) == 1 and "#100" in github.posted[0]
    (opened,) = await _events(session, task, "pr.opened")
    assert opened["pr_head_sha"] == third and opened["gate"]["allowed"] is True
    assert [c["name"] for c in opened["checks"]] == ["hello"] and opened["checks"][0]["passed"] is True
    assert len(rig.fake.requests()) == agent_requests, "the PR step makes no LLM request"

    # Cleanup: no container of this task is left.
    assert _docker("ps", "-a", "--filter", f"label={PREFIX}.task={task.id}", "--format", "{{.Names}}") == ""
