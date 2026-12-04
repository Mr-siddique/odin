"""Publishing Odin's branch from a sandbox's bundle (chunk 6b, ADR-0017).

The sandbox never holds a GitHub token, and the host never runs git on a tree a container touched
(ADR-0014). So the branch leaves the container only as a git bundle (``Workspace.export_bundle``,
untrusted data), and the host publishes it from a **fresh** bare clone:

1. ``git clone --bare`` of the repository (token only in git's env, as for the sandbox's clone);
2. ``git fetch`` of the bundle's ``refs/heads/odin/issue-<n>`` into a private ref, with
   ``transfer.fsckObjects`` (malformed objects are refused) and hooks disabled;
3. checks: the tip descends from the commit the run **started** from (``start_sha``: the
   default-branch head for a new branch, the remote branch head for a resumed one);
4. ``git push --force-with-lease`` of that tip to ``refs/heads/odin/issue-<n>`` only.

Ancestry (senior review 6b H1): a resumed branch was built on an older default-branch commit
whenever the default branch moved since, so "descends from the *current* default head" would
refuse every such resume. The rule is "descends from the start head" instead: stricter than
"descends from ``merge-base(base, start)``" and still every legitimate outcome. The agent may
amend, squash or rebase the commits **it made in this run** (they sit above the start head), but
may not rewrite what was already published (the earlier runs' commits, or the default branch):
that is the system prompt's rule 6, and a push that breaks it is refused (permanent), so earlier
work is never lost by a force push. Merging the default branch into the branch is fine (the start
head stays an ancestor).

Force: the branch is Odin's own (``odin/issue-<n>``, G4's deterministic name). Given the ancestry
rule every accepted push is a fast-forward of the start head; the lease still pins what Odin
expects to replace (the start head on resume, "must not exist" for a new branch), so if anyone
else moved the branch meanwhile the push is refused, never overwritten. Already at the tip (a
retried step) = nothing to push (idempotent).

Rejections (review 6b M2): a push GitHub *rejects* (``[remote rejected]``: push protection found a
secret, a file over the size limit, a ruleset, a pre-receive hook, a workflow file without the
App's ``workflows`` permission) is permanent: ``PushRejected``, the developer step comments and
BLOCKS. Retrying would run the agent again and meet the same rule. Only failures that never got
GitHub's verdict (network errors, timeouts, server errors) stay transient.
"""

import asyncio
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import structlog
from pydantic import SecretStr

from odin.redaction import printable, redact_secrets
from odin.sandbox.clone import (
    BRANCH_PREFIX,
    CloneSource,
    HostGit,
    _scrub,
    branch_for_issue,
    git_env,
)
from odin.sandbox.errors import CloneError, SandboxSecurityError
from odin.sandbox.process import ProcResult

log = structlog.get_logger()


class PushError(CloneError):
    """Publishing the branch failed. ``transient=False`` when retrying can't help (the branch was
    moved by someone else, the bundle doesn't build on the run's base)."""


class PushRejected(PushError):
    """The remote rejected the push by policy (``kind``: one of ``REJECTION_KINDS``). Permanent:
    retrying (and re-running the agent) gets the same answer. ``detail`` is the remote's own
    message, scrubbed of the token and of secret-looking strings, single-line, capped: for events
    and logs, never for a comment (it can quote repository paths). The developer step comments
    and BLOCKS (ADR-0017)."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"the remote rejected the push ({kind}): {detail}", transient=False)
        self.kind = kind
        self.detail = detail


# Policy rejections GitHub reports, most specific first (``kind``, pattern over stdout + stderr).
# Workflows: "refusing to allow a GitHub App to create or update workflow `.github/workflows/ci.yml`
# without `workflows` permission" (OAuth apps: "... `workflow` scope").
REJECTION_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("workflows", re.compile(rb"refusing to allow an? [^\n]{0,40}? to create or update workflow")),
    ("secret", re.compile(rb"push protection|push cannot contain secrets|GH009", re.IGNORECASE)),
    ("large_file", re.compile(rb"GH001|large files detected|exceeds GitHub's file size limit", re.IGNORECASE)),
    ("ruleset", re.compile(rb"GH013|GH006|repository rule violations|protected branch", re.IGNORECASE)),
    ("hook", re.compile(rb"pre-receive hook declined", re.IGNORECASE)),
    # Any other verdict of the remote on our ref (``--porcelain``: ``!<TAB>src:dst<TAB>[remote rejected] (why)``).
    ("other", re.compile(rb"\[remote rejected\]")),
)
REJECTION_KINDS = tuple(kind for kind, _ in REJECTION_PATTERNS)
# A ``[remote rejected]`` that is the server failing, not a verdict: stays transient.
_SERVER_TROUBLE = re.compile(
    rb"\[remote rejected\][^\n]*(internal server error|failed to|timed? ?out|unavailable|try again|unpacker error)",
    re.IGNORECASE,
)
_DETAIL_CHARS = 1000


def classify_rejection(output: bytes) -> str | None:
    """The policy rejection in a failed push's output, or None (no verdict from the remote: a
    network error, a timeout, a server error; or a lease/non-fast-forward ``[rejected]``)."""
    for kind, pattern in REJECTION_PATTERNS:
        if pattern.search(output):
            if kind == "other" and _SERVER_TROUBLE.search(output):
                return None
            return kind
    return None


def rejection_detail(output: bytes, token: SecretStr | None) -> str:
    """The remote's message for events: ``remote:`` lines and the rejected ref's reason, token and
    secret-looking strings redacted, control characters removed, one line, capped."""
    lines = []
    for raw in _scrub(output, token).splitlines():
        line = raw.replace("\t", " ").strip()
        if line.startswith("remote:"):
            line = line[len("remote:") :].strip()
        elif "rejected]" not in line:
            continue
        line = printable(redact_secrets(line)).strip(" -\u2014")
        if line:
            lines.append(line)
    return " | ".join(lines)[:_DETAIL_CHARS]


@dataclass(frozen=True)
class PushResult:
    branch: str
    tip: str
    # False: the remote branch was already at ``tip`` (nothing sent).
    pushed: bool
    # Commits on the branch beyond the default branch (``base_sha``): all the work on the branch.
    commits: int
    # Commits beyond the run's start head: this run's own work (== ``commits`` for a new branch).
    new_commits: int


class BranchPublisher(Protocol):
    async def publish(
        self,
        source: CloneSource,
        bundle: Path,
        *,
        issue_number: int,
        base_sha: str,
        start_sha: str,
        resumed: bool,
    ) -> PushResult:
        """Push the bundle's ``odin/issue-<n>`` to ``source``. ``base_sha``: the default branch's
        head when the run started; ``start_sha``: the branch head the run started from (the remote
        branch's head if ``resumed``, else ``base_sha``). The tip must descend from ``start_sha``.
        Raises ``PushRejected`` (permanent) for a policy rejection by the remote."""
        ...


class HostBranchPublisher:
    def __init__(self, git: HostGit, *, tmp_dir: Path | None = None) -> None:
        self.git = git
        self.tmp_dir = tmp_dir

    async def publish(
        self,
        source: CloneSource,
        bundle: Path,
        *,
        issue_number: int,
        base_sha: str,
        start_sha: str,
        resumed: bool,
    ) -> PushResult:
        branch = branch_for_issue(issue_number)
        if not branch.startswith(BRANCH_PREFIX):  # never anything but Odin's own branch
            raise PushError("refusing to push a branch Odin does not own", transient=False)
        if not (_is_sha(base_sha) and _is_sha(start_sha)):
            raise ValueError("invalid commit id")
        if not resumed and start_sha != base_sha:
            raise ValueError("a new branch starts at the default branch's head")
        tmp = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="odin-push-", dir=self.tmp_dir))
        try:
            return await self._publish(tmp, source, bundle, branch, base_sha, start_sha, resumed)
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)

    async def _publish(
        self, tmp: Path, source: CloneSource, bundle: Path, branch: str, base_sha: str, start_sha: str, resumed: bool
    ) -> PushResult:
        home = tmp / "home"
        home.mkdir()
        repo = tmp / "repo.git"
        auth = git_env(home, source=source)
        plain = git_env(home)
        token = source.token

        def fail(what: str, res: ProcResult, *, transient: bool = True) -> PushError:
            detail = "timed out" if res.timed_out else f"exit {res.returncode}: {_scrub(res.stderr, token)}"
            return PushError(f"{what} failed ({detail})", transient=transient)

        res = await self.git.run(["clone", "--bare", "--no-tags", "--", source.url, str(repo)], env=auth)
        if res.timed_out or res.returncode != 0:
            raise fail("git clone (publish)", res)
        _check_bare_config(repo, source)
        private = "refs/odin/export"
        res = await self.git.run(
            ["-c", "transfer.fsckObjects=true", "fetch", "--no-tags", "--no-write-fetch-head", "--",
             str(bundle), f"+refs/heads/{branch}:{private}"],
            env=plain, cwd=repo,
        )  # fmt: skip
        if res.timed_out or res.returncode != 0:
            raise fail("git fetch (bundle)", res, transient=False)
        tip = await self._rev(repo, private, plain)
        if tip is None:
            raise PushError("the bundle has no branch tip", transient=False)
        res = await self.git.run(["merge-base", "--is-ancestor", start_sha, tip], env=plain, cwd=repo)
        if res.returncode != 0:
            raise PushError(
                "the branch does not build on the commit the run started from (earlier work rewritten?)",
                transient=False,
            )
        commits = await self._count(repo, base_sha, tip, plain)
        new_commits = await self._count(repo, start_sha, tip, plain)
        expected = start_sha if resumed else None

        remote = await self._rev(repo, f"refs/heads/{branch}", plain)  # as cloned just now
        if remote == tip:
            log.info("publish.up_to_date", branch=branch, tip=tip)
            return PushResult(branch=branch, tip=tip, pushed=False, commits=commits, new_commits=new_commits)
        lease = f"--force-with-lease=refs/heads/{branch}:{expected or ''}"
        res = await self.git.run(
            ["-c", "push.followTags=false", "push", "--no-verify", "--porcelain", lease, "origin",
             f"{tip}:refs/heads/{branch}"],
            env=auth, cwd=repo,
        )  # fmt: skip
        if res.timed_out or res.returncode != 0:
            output = res.stdout + b"\n" + res.stderr
            kind = None if res.timed_out else classify_rejection(output)
            if kind is not None:
                detail = rejection_detail(output, token)
                log.warning("publish.rejected", branch=branch, kind=kind, detail=detail)
                raise PushRejected(kind, detail)
            stale = b"stale info" in res.stderr or b"stale info" in res.stdout or b"[rejected]" in res.stdout
            if stale:
                raise PushError(
                    f"{branch} was changed by someone else since the run started; not overwriting it", transient=False
                )
            raise fail("git push", res)
        log.info("publish.pushed", branch=branch, tip=tip, commits=commits, new_commits=new_commits)
        return PushResult(branch=branch, tip=tip, pushed=True, commits=commits, new_commits=new_commits)

    async def _count(self, repo: Path, since: str, tip: str, env: dict[str, str]) -> int:
        res = await self.git.run(["rev-list", "--count", f"{since}..{tip}"], env=env, cwd=repo)
        out = res.stdout.strip()
        return int(out) if res.returncode == 0 and out.isdigit() else 0

    async def _rev(self, repo: Path, ref: str, env: dict[str, str]) -> str | None:
        r = await self.git.run(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], env=env, cwd=repo)
        out = r.stdout.decode().strip()
        return out if r.returncode == 0 and _is_sha(out) else None


def _is_sha(value: str) -> bool:
    return len(value) in (40, 64) and all(c in "0123456789abcdef" for c in value)


def _check_bare_config(repo: Path, source: CloneSource) -> None:
    config = (repo / "config").read_text("utf-8", "replace")
    secret = source.token.get_secret_value() if source.token is not None else ""
    if (secret and secret in config) or "extraheader" in config.lower() or "x-access-token" in config:
        raise SandboxSecurityError("credential found in the publish clone's config")
