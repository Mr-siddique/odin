# ruff: noqa: S603, S607, ASYNC109, ASYNC240
"""Chunk 6b infrastructure (ADR-0017): publishing the branch from a bundle (real local git), the
Claude Code installer (``httpx.MockTransport``, no network) and reading the gateway's log events
(scripted ``docker logs``)."""

import hashlib
import io
import json
import os
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from odin.config import Settings
from odin.sandbox.claude_code import (
    INSTALL_PATH,
    ClaudeCodeConfig,
    ClaudeCodeInstaller,
    platform_for,
    tar_member_sha256,
)
from odin.sandbox.clone import CloneSource, HostGit
from odin.sandbox.docker import _EXPORT_SCRIPT
from odin.sandbox.errors import SandboxInfraError, SandboxSecurityError
from odin.sandbox.gateway import GatewayConfig, LlmGateways
from odin.sandbox.process import ProcResult, SubprocessRunner
from odin.sandbox.protocols import ExecResult
from odin.sandbox.push import HostBranchPublisher, PushError, PushRejected, rejection_detail

TOKEN = "ghs_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
BRANCH = "odin/issue-7"


# --- publishing --------------------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
    }  # fmt: skip
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A bare repository standing in for GitHub, with ``main``."""
    work = tmp_path / "seed"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "app.py").write_text("print('hi')\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return bare


def _work(tmp_path: Path, origin: Path, name: str, *, from_ref: str = "main") -> Path:
    """What the sandbox holds: a clone on ``odin/issue-7`` with one more commit."""
    work = tmp_path / name
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-B", BRANCH, f"origin/{from_ref}")
    (work / f"{name}.txt").write_text(name)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"add {name}")
    return work


def _bundle(work: Path, tmp_path: Path, base: str) -> Path:
    dest = tmp_path / f"{work.name}.bundle"
    _git(work, "bundle", "create", "-q", str(dest), f"{base}..{BRANCH}")
    return dest


def _publisher(tmp_path: Path) -> HostBranchPublisher:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return HostBranchPublisher(HostGit(SubprocessRunner()), tmp_dir=staging)


def _source(origin: Path) -> CloneSource:
    return CloneSource(url=origin.as_uri(), token=SecretStr(TOKEN))


def _remote_branch(origin: Path) -> str | None:
    res = subprocess.run(["git", "-C", str(origin), "rev-parse", "--verify", "--quiet", f"refs/heads/{BRANCH}"],
                         capture_output=True, text=True)  # fmt: skip
    return res.stdout.strip() or None


async def test_publish_pushes_a_new_branch_and_is_idempotent(origin: Path, tmp_path: Path) -> None:
    base = _git(origin, "rev-parse", "main")
    work = _work(tmp_path, origin, "one")
    bundle = _bundle(work, tmp_path, base)
    pub = _publisher(tmp_path)

    first = await pub.publish(_source(origin), bundle, issue_number=7, base_sha=base, start_sha=base, resumed=False)
    tip = _git(work, "rev-parse", "HEAD")
    assert (first.branch, first.tip, first.pushed, first.commits) == (BRANCH, tip, True, 1)
    assert _remote_branch(origin) == tip
    # A retried step publishes the same bundle again: nothing to send.
    again = await pub.publish(_source(origin), bundle, issue_number=7, base_sha=base, start_sha=base, resumed=False)
    assert again.pushed is False and again.tip == tip
    assert list((tmp_path / "staging").iterdir()) == []  # the publish clone is removed


def _resume(tmp_path: Path, origin: Path, name: str) -> tuple[Path, str]:
    """A resumed run's clone (as ``clone_repository`` makes it): ``odin/issue-7`` from the remote
    branch, plus one new commit. Returns the clone and the start head."""
    work = tmp_path / name
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-B", BRANCH, "--track", f"origin/{BRANCH}")
    start = _git(work, "rev-parse", "HEAD")
    (work / f"{name}.txt").write_text(name)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", f"add {name}")
    return work, start


def _advance_main(tmp_path: Path, origin: Path) -> str:
    """Someone merges to the default branch meanwhile; returns the new head."""
    other = tmp_path / f"main-{len(list(tmp_path.iterdir()))}"
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "later.txt").write_text("later")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "main moves on")
    _git(other, "push", "-q", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


async def test_publish_resumes_a_branch_after_the_default_branch_moved(origin: Path, tmp_path: Path) -> None:
    """Review 6b H1 (the reviewer's probe): a resumed branch built on an older default-branch
    commit is published; ``commits`` counts the branch's work, ``new_commits`` this run's."""
    old_base = _git(origin, "rev-parse", "main")
    pub = _publisher(tmp_path)
    first = _work(tmp_path, origin, "one")
    await pub.publish(_source(origin), _bundle(first, tmp_path, old_base), issue_number=7, base_sha=old_base,
                      start_sha=old_base, resumed=False)  # fmt: skip
    base = _advance_main(tmp_path, origin)

    work, start = _resume(tmp_path, origin, "two")
    # The agent may amend (or squash) the commits it made in this run: still built on the start head.
    _git(work, "commit", "-q", "--amend", "-m", "add two (amended)")
    res = await pub.publish(
        _source(origin), _bundle(work, tmp_path, base), issue_number=7, base_sha=base, start_sha=start, resumed=True
    )
    tip = _git(work, "rev-parse", "HEAD")
    assert (res.tip, res.pushed, res.commits, res.new_commits) == (tip, True, 2, 1)
    assert _remote_branch(origin) == tip


async def test_publish_refuses_a_resumed_branch_that_rewrote_earlier_work(origin: Path, tmp_path: Path) -> None:
    """Rebasing the earlier runs' commits onto the new default head rewrites published history:
    refused (permanent), the remote branch keeps the earlier work."""
    old_base = _git(origin, "rev-parse", "main")
    pub = _publisher(tmp_path)
    await pub.publish(_source(origin), _bundle(_work(tmp_path, origin, "one"), tmp_path, old_base), issue_number=7,
                      base_sha=old_base, start_sha=old_base, resumed=False)  # fmt: skip
    earlier = _remote_branch(origin)
    base = _advance_main(tmp_path, origin)
    work, start = _resume(tmp_path, origin, "two")
    _git(work, "rebase", "-q", "origin/main")
    with pytest.raises(PushError, match="does not build on") as err:
        await pub.publish(_source(origin), _bundle(work, tmp_path, base), issue_number=7, base_sha=base,
                          start_sha=start, resumed=True)  # fmt: skip
    assert err.value.transient is False and _remote_branch(origin) == earlier


async def test_publish_never_overwrites_a_branch_someone_else_moved(origin: Path, tmp_path: Path) -> None:
    base = _git(origin, "rev-parse", "main")
    pub = _publisher(tmp_path)
    await pub.publish(_source(origin), _bundle(_work(tmp_path, origin, "one"), tmp_path, base), issue_number=7,
                      base_sha=base, start_sha=base, resumed=False)  # fmt: skip
    work, start = _resume(tmp_path, origin, "two")

    # Meanwhile a human pushes to odin/issue-7: the lease on the start head refuses, never overwrites.
    human, _ = _resume(tmp_path, origin, "human")
    _git(human, "push", "-q", "origin", BRANCH)
    moved = _remote_branch(origin)
    with pytest.raises(PushError, match="changed by someone else") as err:
        await pub.publish(_source(origin), _bundle(work, tmp_path, base), issue_number=7, base_sha=base,
                          start_sha=start, resumed=True)  # fmt: skip
    assert err.value.transient is False and _remote_branch(origin) == moved

    # A new run that expects no branch at all does not replace an existing one either.
    fresh = _work(tmp_path, origin, "three")
    with pytest.raises(PushError, match="changed by someone else"):
        await pub.publish(_source(origin), _bundle(fresh, tmp_path, base), issue_number=7, base_sha=base,
                          start_sha=base, resumed=False)  # fmt: skip


async def test_publish_refuses_a_branch_not_built_on_the_runs_base(origin: Path, tmp_path: Path) -> None:
    base = _git(origin, "rev-parse", "main")
    work = _work(tmp_path, origin, "one")
    _git(work, "checkout", "-q", "--orphan", "other")
    _git(work, "commit", "-q", "-m", "unrelated")
    _git(work, "branch", "-f", BRANCH, "other")
    bundle = tmp_path / "orphan.bundle"
    _git(work, "bundle", "create", "-q", str(bundle), BRANCH)
    with pytest.raises(PushError, match="does not build on") as err:
        await _publisher(tmp_path).publish(
            _source(origin), bundle, issue_number=7, base_sha=base, start_sha=base, resumed=False
        )
    assert err.value.transient is False and _remote_branch(origin) is None


async def test_publish_refuses_a_bundle_without_odins_branch(origin: Path, tmp_path: Path) -> None:
    base = _git(origin, "rev-parse", "main")
    work = _work(tmp_path, origin, "one")
    _git(work, "branch", "-m", BRANCH, "elsewhere")
    bundle = tmp_path / "wrong.bundle"
    _git(work, "bundle", "create", "-q", str(bundle), f"{base}..elsewhere")
    with pytest.raises(PushError) as err:
        await _publisher(tmp_path).publish(
            _source(origin), bundle, issue_number=7, base_sha=base, start_sha=base, resumed=False
        )
    assert err.value.transient is False and _remote_branch(origin) is None


# GitHub's answers, replayed (local remotes run no server hooks). ``git push --porcelain`` prints
# the ref status on stdout and the remote's sideband (``remote: ...``) on stderr.
_REF = "!\t{tip}:refs/heads/odin/issue-7\t[remote rejected] ({why})\nDone\n"
REJECTIONS = {
    "workflows": (
        "refusing to allow a GitHub App to create or update workflow `.github/workflows/ci.yml` without "
        "`workflows` permission",
        "",
    ),
    "secret": (
        "push declined due to repository rule violations",
        "remote: error: GH013: Repository rule violations found for refs/heads/odin/issue-7.\n"
        "remote: \n"
        "remote: - GITHUB PUSH PROTECTION\n"
        "remote:   \u2014\u2014\u2014\u2014\u2014\u2014\u2014\u2014\n"
        "remote:     Resolve the following violations before pushing again\n"
        "remote:     - Push cannot contain secrets\n"
        "remote:       \u2014\u2014 GitHub Personal Access Token \u2014\u2014\n"
        "remote:        locations:\n"
        "remote:          - commit: 8728dbe67a0c1a4b7b5e0c3e8d1b2a3c4d5e6f70\n"
        "remote:            path: config.py:4\n"
        f"remote:        leaked value {TOKEN} and ghp_{'A1b2C3d4E5f6G7h8I9j0'}\n",
    ),
    "large_file": (
        "pre-receive hook declined",
        "remote: error: Trace: 1f0e4c2b\n"
        "remote: error: See https://gh.io/lfs for more information.\n"
        "remote: error: File data.bin is 120.00 MB; this exceeds GitHub's file size limit of 100.00 MB\n"
        "remote: error: GH001: Large files detected. You may want to try Git Large File Storage.\n",
    ),
    "ruleset": (
        "push declined due to repository rule violations",
        "remote: error: GH013: Repository rule violations found for refs/heads/odin/issue-7.\n"
        "remote: - Cannot update this protected ref.\n",
    ),
    "hook": ("pre-receive hook declined", "remote: Commit message must reference a ticket\n"),
    "other": ("shallow update not allowed", ""),
}


class Replaying(SubprocessRunner):
    """The real git, except ``push``, which fails with a recorded answer."""

    def __init__(self, stdout: bytes, stderr: bytes, *, code: int = 1, timed_out: bool = False) -> None:
        self.answer = ProcResult(None if timed_out else code, stdout, stderr, 0, 0, 0.1, timed_out)
        self.pushes = 0

    async def run(self, argv: Sequence[str], **kw: Any) -> ProcResult:
        if "push" in argv:
            self.pushes += 1
            return self.answer
        return await super().run(argv, **kw)


def _replaying(tmp_path: Path, runner: Replaying) -> HostBranchPublisher:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return HostBranchPublisher(HostGit(runner), tmp_dir=staging)


@pytest.mark.parametrize("kind", list(REJECTIONS))
async def test_publish_reports_githubs_policy_rejections_as_permanent(kind: str, origin: Path, tmp_path: Path) -> None:
    """Review 6b M2: a push GitHub rejects by policy is permanent (``PushRejected``), never a
    transient retry (which re-runs the agent). The detail is scrubbed: no token, no secret."""
    base = _git(origin, "rev-parse", "main")
    work = _work(tmp_path, origin, "one")
    tip = _git(work, "rev-parse", "HEAD")
    why, sideband = REJECTIONS[kind]
    runner = Replaying(
        _REF.format(tip=tip, why=why).encode(),
        (sideband + "error: failed to push some refs to 'https://github.com/acme/shop.git'\n").encode(),
    )
    with pytest.raises(PushRejected) as err:
        await _replaying(tmp_path, runner).publish(_source(origin), _bundle(work, tmp_path, base), issue_number=7,
                                                   base_sha=base, start_sha=base, resumed=False)  # fmt: skip
    assert err.value.kind == kind and err.value.transient is False and isinstance(err.value, PushError)
    assert runner.pushes == 1 and _remote_branch(origin) is None
    detail = err.value.detail
    assert TOKEN not in detail and "ghp_A1b2" not in detail and detail.isprintable() and len(detail) <= 1000
    assert why in detail


@pytest.mark.parametrize(
    ("stdout", "stderr", "timed_out"),
    [
        (
            b"",
            b"fatal: unable to access 'https://github.com/acme/shop.git/': Could not resolve host: github.com\n",
            False,
        ),
        (b"", b"error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\n", False),
        (b"", b"", True),
        (_REF.format(tip="0" * 40, why="Internal Server Error").encode(), b"", False),
        (_REF.format(tip="0" * 40, why="failed to update ref").encode(), b"", False),
    ],
)
async def test_publish_keeps_network_and_server_failures_transient(
    stdout: bytes, stderr: bytes, timed_out: bool, origin: Path, tmp_path: Path
) -> None:
    base = _git(origin, "rev-parse", "main")
    work = _work(tmp_path, origin, "one")
    runner = Replaying(stdout, stderr, timed_out=timed_out)
    with pytest.raises(PushError) as err:
        await _replaying(tmp_path, runner).publish(_source(origin), _bundle(work, tmp_path, base), issue_number=7,
                                                   base_sha=base, start_sha=base, resumed=False)  # fmt: skip
    assert not isinstance(err.value, PushRejected) and err.value.transient is True


def test_rejection_detail_is_one_scrubbed_line() -> None:
    out = (
        b"!\tx:refs/heads/odin/issue-7\t[remote rejected] (pre-receive hook declined)\n"
        b"remote: \x1b[31mtoken " + TOKEN.encode() + b"\x1b[0m\nTo https://github.com/acme/shop.git\n"
    )
    detail = rejection_detail(out, SecretStr(TOKEN))
    assert TOKEN not in detail and "\x1b" not in detail and "\n" not in detail
    assert detail.startswith("! x:refs/heads/odin/issue-7 [remote rejected] (pre-receive hook declined)")
    assert "github.com" not in detail  # only the ref status and the remote's own lines


# --- the export script (real git on the host: it is plain POSIX sh) ----------------------------------


def _export(work: Path, base: str, start: str, out: Path) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(work), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(["sh", "-c", _EXPORT_SCRIPT, "odin-sh", BRANCH, base, str(work), str(out), start],
                          env=env, capture_output=True, text=True)  # fmt: skip


async def test_export_counts_only_this_runs_commits_on_a_resumed_branch(origin: Path, tmp_path: Path) -> None:
    """Review 6b H1: on a resumed branch the earlier runs' commits are not "changes": a run that
    adds nothing exports nothing (no-changes path), one that adds a commit exports the branch."""
    old_base = _git(origin, "rev-parse", "main")
    first = _work(tmp_path, origin, "one")
    _git(first, "push", "-q", "origin", BRANCH)
    base = _advance_main(tmp_path, origin)
    work, start = _resume(tmp_path, origin, "two")
    _git(work, "reset", "-q", "--hard", start)  # this run committed nothing

    out = tmp_path / "x.bundle"
    res = _export(work, base, start, out)
    assert res.returncode == 3 and not out.exists(), res.stderr

    (work / "new.txt").write_text("new")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "new")
    res = _export(work, base, start, out)
    assert res.returncode == 0 and int(res.stdout.strip()) == out.stat().st_size, res.stderr
    pub = await _publisher(tmp_path).publish(_source(origin), out, issue_number=7, base_sha=base, start_sha=start,
                                             resumed=True)  # fmt: skip
    assert (pub.commits, pub.new_commits) == (2, 1) and old_base != base

    # A new branch with no commit beyond the default branch: nothing to export either.
    fresh = tmp_path / "fresh"
    _git(tmp_path, "clone", "-q", str(origin), str(fresh))
    _git(fresh, "checkout", "-q", "-b", "odin/issue-7-x", "origin/main")
    _git(fresh, "branch", "-q", "-f", BRANCH, "origin/main")
    assert _export(fresh, base, base, tmp_path / "y.bundle").returncode == 3


async def test_publish_validates_commit_ids(origin: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        await _publisher(tmp_path).publish(_source(origin), tmp_path / "x", issue_number=7, base_sha="main",
                                           start_sha="main", resumed=False)  # fmt: skip


# --- installer ---------------------------------------------------------------------------------------

VERSION = "2.1.332"
DIST = "https://downloads.example.test/claude-code-releases"
BINARY = b"\x7fELF fake claude binary " * 1000
SHA = hashlib.sha256(BINARY).hexdigest()


def _manifest(**entry: Any) -> bytes:
    return json.dumps(
        {"version": VERSION, "platforms": {"linux-arm64": {"checksum": SHA, "size": len(BINARY)} | entry}}
    ).encode()


class Dist:
    """A scripted release bucket."""

    def __init__(self, manifest: bytes | None = None, binary: bytes = BINARY) -> None:
        self.manifest = _manifest() if manifest is None else manifest
        self.binary = binary
        self.requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        if request.url.path.endswith(f"/{VERSION}/manifest.json"):
            return httpx.Response(200, content=self.manifest)
        if request.url.path.endswith(f"/{VERSION}/linux-arm64/claude"):
            return httpx.Response(200, content=self.binary)
        return httpx.Response(404)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def _installer(tmp_path: Path, dist: Dist) -> ClaudeCodeInstaller:
    cfg = ClaudeCodeConfig(version=VERSION, dist_url=DIST, cache_dir=tmp_path / "cache", download_timeout_seconds=5)
    return ClaudeCodeInstaller(cfg, http=dist.client())


class InstallWorkspace:
    def __init__(self, detect: str = "aarch64\nglibc\n", version_output: str = f"{VERSION} (Claude Code)\n") -> None:
        self.detect = detect
        self.version_output = version_output
        self.archives: list[bytes] = []

    async def exec(self, command: str, *, timeout: float | None = None) -> ExecResult:
        out = self.detect if command.startswith("uname") else self.version_output
        return ExecResult(command, 0, out, "", False, False, 0.1, False)

    async def add_archive(self, tar_path: Path) -> None:
        self.archives.append(tar_path.read_bytes())


async def test_installer_downloads_verifies_caches_and_copies_a_root_owned_binary(tmp_path: Path) -> None:
    dist = Dist()
    installer = _installer(tmp_path, dist)
    ws = InstallWorkspace()
    assert await installer.install(ws) == INSTALL_PATH  # type: ignore[arg-type]
    (archive,) = ws.archives
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert set(members) == {"opt/odin", "opt/odin/bin", "opt/odin/bin/claude"}  # no "opt" (QA-6b F2)
        assert all(m.uid == 0 and m.gid == 0 and m.mode == 0o755 for m in members.values())
        fh = tar.extractfile(members["opt/odin/bin/claude"])
        assert fh is not None and fh.read() == BINARY
    cached = tmp_path / "cache" / VERSION / "linux-arm64"
    assert tar_member_sha256(cached / "claude.tar") == SHA and (cached / "claude.sha256").read_text().strip() == SHA
    assert sorted(p.name for p in cached.iterdir()) == ["claude.sha256", "claude.tar"]  # no temp files left

    # A second run, and a new process, use the cache: no download.
    await installer.install(InstallWorkspace())  # type: ignore[arg-type]
    fresh = _installer(tmp_path, Dist())
    await fresh.install(InstallWorkspace())  # type: ignore[arg-type]
    assert len(dist.requests) == 2


async def test_installer_refuses_a_download_that_does_not_match_its_manifest(tmp_path: Path) -> None:
    for dist in (Dist(binary=BINARY[:-1] + b"X"), Dist(binary=BINARY + b"extra")):
        with pytest.raises(SandboxSecurityError):
            await _installer(tmp_path, dist).archive("linux-arm64")
    assert not (tmp_path / "cache" / VERSION / "linux-arm64" / "claude.tar").exists()


async def test_installer_replaces_a_tampered_cache(tmp_path: Path) -> None:
    await _installer(tmp_path, Dist()).archive("linux-arm64")
    cached = tmp_path / "cache" / VERSION / "linux-arm64"
    (cached / "claude.sha256").write_text("0" * 64 + "\n")
    dist = Dist()
    tar = await _installer(tmp_path, dist).archive("linux-arm64")
    assert len(dist.requests) == 2 and tar_member_sha256(tar) == SHA


@pytest.mark.parametrize(
    "manifest",
    [
        b"not json",
        json.dumps({"version": VERSION, "platforms": {}}).encode(),
        json.dumps({"version": "9.9.9", "platforms": {"linux-arm64": {"checksum": SHA, "size": 1}}}).encode(),
        _manifest(checksum="abc"),
        _manifest(size=0),
    ],
)
async def test_installer_rejects_unusable_manifests(tmp_path: Path, manifest: bytes) -> None:
    with pytest.raises(SandboxInfraError) as err:
        await _installer(tmp_path, Dist(manifest=manifest)).archive("linux-arm64")
    assert err.value.transient is False


async def test_installer_checks_that_the_binary_runs(tmp_path: Path) -> None:
    with pytest.raises(SandboxInfraError, match="does not run") as err:
        await _installer(tmp_path, Dist()).install(InstallWorkspace(version_output="9.9.9"))  # type: ignore[arg-type]
    assert err.value.transient is False


def test_platform_detection() -> None:
    assert platform_for("x86_64\nglibc\n") == "linux-x64"
    assert platform_for("aarch64\nmusl\n") == "linux-arm64-musl"
    for bad in ("", "riscv64\nglibc", "x86_64", "x86_64\n$(rm -rf /)"):
        with pytest.raises(SandboxInfraError) as err:
            platform_for(bad)
        assert err.value.transient is False


# --- gateway log events ------------------------------------------------------------------------------


class LogsCli:
    def __init__(self, stdout: bytes, code: int = 0) -> None:
        self.stdout = stdout
        self.code = code
        self.calls: list[list[str]] = []

    async def run(self, args: list[str], **kw: Any) -> ProcResult:
        self.calls.append(args)
        return ProcResult(self.code, self.stdout, b"boom", 0, 0, 0.1, False)


def _gateways(cli: LogsCli) -> LlmGateways:
    cfg = GatewayConfig.from_settings(Settings(_env_file=None))  # type: ignore[call-arg]
    return LlmGateways(cli, cfg, label_prefix="odintest", create_timeout=5)  # type: ignore[arg-type]


async def test_gateway_log_events_keep_only_typed_non_accounting_events() -> None:
    lines = [
        "gateway listening on :8080",
        json.dumps({"odin_gateway": "usage", "seq": 1}),
        json.dumps({"odin_gateway": "refused", "status": 402, "reason": "budget_insufficient", "ok": True}),
        json.dumps({"odin_gateway": "betas_stripped", "betas": ["x-beta", 3, "y" * 500], "nested": {"a": 1}}),
        json.dumps(["odin_gateway"]),
        "{broken",
        json.dumps({"odin_gateway": "max_tokens_lowered", "from": 128000, "to": 32000, "note": "n" * 500}),
    ]
    cli = LogsCli("\n".join(lines).encode())
    events = await _gateways(cli).log_events("odintest-gateway-1-v1")
    assert events == [
        {"event": "refused", "status": 402, "reason": "budget_insufficient"},
        {"event": "betas_stripped", "betas": ["x-beta", "y" * 100]},
        {"event": "max_tokens_lowered", "from": 128000, "to": 32000, "note": "n" * 200},
    ]
    assert cli.calls[0][:3] == ["logs", "--tail", "2000"]


async def test_gateway_log_events_raise_when_docker_logs_fails() -> None:
    with pytest.raises(SandboxInfraError):
        await _gateways(LogsCli(b"", code=1)).log_events("odintest-gateway-1-v1")


async def test_gateway_ledger_reads_usage_and_budget_stop_in_one_copy() -> None:
    """Review 6b L5: one ``docker cp`` of the usage file yields the records and the budget stop."""
    ledger_lines = "\n".join(
        json.dumps(r)
        for r in (
            {"odin_gateway": "started", "seq": 1, "model": "claude-sonnet-5-5", "reserve_usd": 0.5},
            {"odin_gateway": "usage", "seq": 1, "model": "claude-sonnet-5-5", "cost_usd": 0.4, "total_usd": 0.4},
            {"odin_gateway": "budget_stop", "run_id": "x", "status": 402, "reason": "budget_insufficient"},
        )
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo("usage.jsonl")
        ti.size = len(ledger_lines)
        tar.addfile(ti, io.BytesIO(ledger_lines))
    cli = LogsCli(buf.getvalue())
    ledger = await _gateways(cli).read_ledger("odintest-gateway-1-v1", "d1-x")
    assert [(u.seq, u.cost_usd, u.run_id) for u in ledger.usage] == [(1, 0.4, "d1-x")]
    assert ledger.budget_stop == {"event": "budget_stop", "status": 402, "reason": "budget_insufficient"}
    assert [c[0] for c in cli.calls] == ["cp"]
