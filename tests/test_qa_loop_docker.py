# ruff: noqa: S603, S607, S108, ASYNC221
"""End-to-end test of the developer <-> QA loop (chunk 7, ADR-0018) with the **pinned real Claude
Code** in real sandboxes, through the real per-run LLM gateway, against a **recording fake Anthropic
upstream** (scripted answers; no real API call, ever), publishing to a local bare "GitHub".

developer run -> QA requests changes -> developer fix (answers the finding) -> QA approves ->
REVIEW_IN_PROGRESS, the branch pushed after each developer round.

Marked ``docker`` and ``online`` like ``tests/test_developer_docker.py`` (whose fixtures and helpers
this file reuses). Run with ``uv run pytest -q -m "docker or online"``.

The fake picks its scripted ``tool_use`` from what it sees in the first request of a Claude Code
session: Odin's QA rules ("Odin QA run") with or without earlier findings in the task, the fix-round
rules ("## Fix round"), or else the first developer run. Every request carrying a tool result gets a
text ``end_turn``. The QA "agent" writes its report with the commit it finds at HEAD.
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
from odin.domain.states import TaskState
from odin.orchestrator.develop import DeveloperDeps, new_run_id, run_development
from odin.orchestrator.qa import run_qa
from odin.sandbox.claude_code import ClaudeCodeConfig, ClaudeCodeInstaller
from odin.sandbox.clone import CloneSource
from odin.sandbox.docker import DockerSandbox, SandboxConfig
from odin.sandbox.gateway import DUMMY_API_KEY, GatewayConfig, gateway_dockerfile
from odin.sandbox.network import ensure_image
from odin.sandbox.push import HostBranchPublisher
from odin.services.budget import USAGE_EVENT
from odin.services.findings import load_loop_context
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
from tests.test_sandbox_docker import PREFIX, _docker_available, _git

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
REQUEST_CHANGES = {"checks": [], "decision": "changes_requested", "findings": [FINDING]}
APPROVE = {"checks": [], "decision": "approve", "findings": []}
RESPONSES = {"responses": [{"finding_id": "f1", "status": "fixed", "explanation": "hello.txt says hello world."}]}


def report_command(report):
    # The QA agent reports on the commit it finds at HEAD (Odin gives it in the prompt too).
    body = json.dumps(report)[1:]  # without the opening brace: the sha goes first
    return ("mkdir -p .git/odin && sha=$(git rev-parse HEAD) && printf '{\"commit_sha\": \"%s\", %s' "
            "\"$sha\" '" + body + "' > .git/odin/qa-report.json && echo reported")


COMMANDS = {
    "develop": ("printf 'hello from odin\\n' > hello.txt && git add hello.txt"
                " && git commit -q -m 'Add hello.txt' && echo committed"),
    "qa1": report_command(REQUEST_CHANGES),
    "fix": ("printf 'hello world\\n' > hello.txt && git commit -q -am 'Greet the world'"
            " && printf '%s' '" + json.dumps(RESPONSES) + "' > .git/odin/responses.json && echo fixed"),
    "qa2": report_command(APPROVE),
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
        if "Odin QA run" in system:
            role = "qa2" if "Earlier QA findings" in task else "qa1"
        elif "## Fix round" in system:
            role = "fix"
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
        qa_checks={"hello": "test -s hello.txt"},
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


async def test_developer_qa_fix_qa_loop_end_to_end(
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

    await develop()
    assert task.state is TaskState.QA_IN_PROGRESS, await _events(session, task, "developer.completed")
    await qa()
    assert task.state is TaskState.FIXING, (
        await _events(session, task, "qa.failed"),
        await _events(session, task, "qa.changes_requested"),
        github.posted,
    )
    await develop()
    assert task.state is TaskState.QA_IN_PROGRESS, await _events(session, task, "developer.completed")
    await qa()

    assert states == [TaskState.QA_IN_PROGRESS, TaskState.FIXING, TaskState.QA_IN_PROGRESS,
                      TaskState.REVIEW_IN_PROGRESS], (states, github.posted)  # fmt: skip
    assert github.posted == []
    # Decision 26: the branch was pushed after each developer round; the fix is on top of the first.
    first, second = tips
    assert first is not None and second is not None and first != second
    assert _show(rig.origin, first, "hello.txt") == "hello from odin\n"
    assert _show(rig.origin, second, "hello.txt") == "hello world\n"
    assert task.head_sha == second and task.fix_iterations == 1 and task.branch_name == "odin/issue-5"

    # G2: the QA verdicts are bound to the commits QA tested and the requirements version.
    approvals = list((await session.execute(select(Approval).where(Approval.task_id == task.id)
                                            .order_by(Approval.id))).scalars())  # fmt: skip
    assert [(a.commit_sha, a.approved) for a in approvals] == [(first, False), (second, True)]
    assert all(a.requirements_version == task.requirements_version for a in approvals)
    assert [c["name"] for c in approvals[1].report["odin_checks"]] == ["hello"]
    assert approvals[1].report["odin_checks"][0]["passed"] is True
    # The finding went to the developer, was answered and resolved on the fix commit.
    (f1,) = (await session.execute(select(Finding).where(Finding.task_id == task.id))).scalars()
    assert (f1.key, f1.status, f1.resolved_in_sha, f1.response_status) == ("f1", "resolved", second, "fixed")

    # Every agent request reached the fake through the gateway with the real key only.
    requests = rig.fake.requests()
    roles = [r["role"] for r in requests if r["path"].split("?")[0] == "/v1/messages" and not r["has_result"]
             and "Bash" in r["tools"]]  # fmt: skip
    assert roles == ["develop", "qa1", "fix", "qa2"]
    assert all(r["x_api_key"] == KEY and r["authorization"] is None for r in requests)
    assert DUMMY_API_KEY not in json.dumps(requests)
    usage = await _events(session, task, USAGE_EVENT)
    assert {u["role"] for u in usage} == {"developer", "qa"}
    # QA changed nothing in the repository (its report lives under .git/odin).
    assert await _events(session, task, "qa.repository_changed") == []
    # Cleanup: no container of this task is left.
    assert _docker("ps", "-a", "--filter", f"label={PREFIX}.task={task.id}", "--format", "{{.Names}}") == ""
