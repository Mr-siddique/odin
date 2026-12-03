"""Host-side clone of the target repository (ADR-0014).

The clone runs on the host, *before* any container exists, into a fresh temporary directory:

- The installation token never appears in argv or in the remote URL. It is passed to git through
  ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_0`` / ``GIT_CONFIG_VALUE_0`` as an
  ``http.<base>/.extraheader`` (HTTP Basic, ``x-access-token``), which git never writes to
  ``.git/config``. Only the clone/fetch command gets it; later git calls run without it.
- Host git config is isolated (``GIT_CONFIG_NOSYSTEM``, ``GIT_CONFIG_GLOBAL=/dev/null``, empty
  ``HOME``), so no host credential helper, URL rewrite or LFS filter is used, and the environment
  is built from scratch (nothing from the worker's environment besides ``PATH``).
- Hooks are disabled (``core.hooksPath=/dev/null``), submodules are not fetched, redirects are not
  followed, and no terminal prompt can block.
- Afterwards ``.git/config`` is checked for the token and any ``extraheader``; a hit aborts.

The host only runs git on this pristine clone. Once the tree has been copied into a container it
is deleted; the host must never run git on anything a container has touched (ADR-0014).
"""

import base64
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import SecretStr

from odin.sandbox.errors import CloneError, SandboxInfraError, SandboxSecurityError
from odin.sandbox.process import ProcessRunner, ProcResult

# Branch names Odin creates (G4: deterministic, so a rerun resumes instead of duplicating).
BRANCH_PREFIX = "odin/issue-"
# A conservative subset of valid git branch names for the operator-configured default branch.
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
# Applied to every host git command (before the subcommand).
_SAFE_GIT_CONFIG: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.protectNTFS=true",
    "-c",
    "core.protectHFS=true",
    "-c",
    "credential.helper=",
    "-c",
    "http.followRedirects=false",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "submodule.recurse=false",
)


def branch_for_issue(issue_number: int) -> str:
    if issue_number < 1:
        raise ValueError("issue_number must be positive")
    return f"{BRANCH_PREFIX}{issue_number}"


@dataclass(frozen=True)
class CloneSource:
    """Where to clone from. ``url`` must not contain credentials; ``token`` is sent as an HTTP
    header to URLs under ``url``'s origin only. Tests point ``url`` at a local ``file://`` repo."""

    url: str
    token: SecretStr | None = None

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme not in {"https", "http", "file"}:
            raise ValueError("clone URL must be https, http or file")
        if parts.username or parts.password or "@" in parts.netloc:
            raise ValueError("clone URL must not contain credentials")
        if self.token is not None and parts.scheme == "http":
            raise ValueError("refusing to send a token over plain http")

    def __repr__(self) -> str:
        return f"CloneSource(url={self.url!r}, token={'***' if self.token else None})"


def github_clone_source(git_base_url: str, full_name: str, token: SecretStr | None) -> CloneSource:
    """``https://github.com/<owner>/<repo>.git`` for a validated ``owner/repo``."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", full_name) or ".." in full_name:
        raise ValueError("invalid repository full_name")
    return CloneSource(url=f"{git_base_url.rstrip('/')}/{full_name}.git", token=token)


@dataclass(frozen=True)
class CloneResult:
    path: Path
    branch: str
    # True if the branch already existed on the remote and was checked out (ADR-0006 resume).
    resumed: bool
    base_sha: str  # head of the default branch at clone time
    head_sha: str  # HEAD of the checked-out branch
    root_entries: tuple[str, ...]


def _auth_header(token: str) -> str:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return f"AUTHORIZATION: basic {basic}"


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/"


def git_env(home: Path, *, source: CloneSource | None = None, path: str | None = None) -> dict[str, str]:
    """A from-scratch environment for host git. With ``source`` it carries the auth header."""
    env = {
        "PATH": path if path is not None else os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    if source is not None and source.token is not None and source.token.get_secret_value():
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.{_origin(source.url)}.extraheader"
        env["GIT_CONFIG_VALUE_0"] = _auth_header(source.token.get_secret_value())
    return env


def _scrub(text: bytes, token: SecretStr | None) -> str:
    out = text.decode("utf-8", "replace")
    if token is not None and token.get_secret_value():
        secret = token.get_secret_value()
        out = out.replace(secret, "[redacted]").replace(_auth_header(secret), "[redacted]")
    return out[-1500:]


# Host git must have the clone-time fixes of 2.45.1 (e.g. CVE-2024-32002, CVE-2024-32004).
MIN_HOST_GIT = (2, 45, 1)
_GIT_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")


class HostGit:
    def __init__(self, runner: ProcessRunner, *, git: str = "git", timeout: float = 600) -> None:
        self.runner = runner
        self.git = git
        self.timeout = timeout

    async def run(self, args: Sequence[str], *, env: Mapping[str, str], cwd: Path | None = None) -> ProcResult:
        argv = [self.git, *_SAFE_GIT_CONFIG, *args]
        try:
            return await self.runner.run(argv, env=env, timeout=self.timeout, cwd=cwd)
        except (FileNotFoundError, PermissionError) as exc:
            raise SandboxInfraError(f"cannot run git on the host: {type(exc).__name__}") from exc

    async def version(self) -> tuple[int, int, int] | None:
        """The host git's version, or None if it cannot be determined."""
        try:
            res = await self.runner.run([self.git, "--version"], env={"PATH": os.environ.get("PATH", "")}, timeout=30)
        except (FileNotFoundError, PermissionError):
            return None
        match = _GIT_VERSION_RE.search(res.stdout.decode("utf-8", "replace"))
        return (int(match[1]), int(match[2]), int(match[3] or 0)) if match and res.returncode == 0 else None


async def clone_repository(
    git: HostGit,
    source: CloneSource,
    dest: Path,
    *,
    issue_number: int,
    default_branch: str,
    home: Path,
) -> CloneResult:
    """Clone ``source`` into ``dest`` (which must not exist) and check out ``odin/issue-<n>``:
    the remote branch if it exists (resume, ADR-0006), else a new one from ``default_branch``."""
    if not _BRANCH_RE.fullmatch(default_branch) or ".." in default_branch:
        raise CloneError("invalid default branch name", transient=False)
    branch = branch_for_issue(issue_number)
    token = source.token

    def fail(what: str, res: ProcResult, *, transient: bool = True) -> CloneError:
        detail = "timed out" if res.timed_out else f"exit {res.returncode}: {_scrub(res.stderr, token)}"
        return CloneError(f"{what} failed ({detail})", transient=transient)

    res = await git.run(
        ["clone", "--no-checkout", "--origin", "origin", "--", source.url, str(dest)],
        env=git_env(home, source=source),
    )
    if res.timed_out or res.returncode != 0:
        raise fail("git clone", res)
    _check_no_credentials(dest, token)

    plain = git_env(home)

    async def rev(ref: str) -> str | None:
        r = await git.run(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], env=plain, cwd=dest)
        return r.stdout.decode().strip() if r.returncode == 0 else None

    base_sha = await rev(f"refs/remotes/origin/{default_branch}")
    if base_sha is None:
        raise CloneError(f"default branch {default_branch!r} not found on the remote", transient=False)
    resumed = await rev(f"refs/remotes/origin/{branch}") is not None
    if resumed:
        args = ["checkout", "-B", branch, "--track", f"refs/remotes/origin/{branch}"]
    else:
        args = ["checkout", "--no-track", "-b", branch, f"refs/remotes/origin/{default_branch}"]
    res = await git.run(["-c", "advice.detachedHead=false", *args], env=plain, cwd=dest)
    if res.timed_out or res.returncode != 0:
        raise fail("git checkout", res)
    head_sha = await rev("HEAD")
    if head_sha is None:
        raise CloneError("cannot resolve HEAD after checkout")
    _check_no_credentials(dest, token)
    return CloneResult(
        path=dest,
        branch=branch,
        resumed=resumed,
        base_sha=base_sha,
        head_sha=head_sha,
        root_entries=tuple(sorted(os.listdir(dest))),
    )


def _check_no_credentials(dest: Path, token: SecretStr | None) -> None:
    config = (dest / ".git" / "config").read_text("utf-8", "replace")
    secret = token.get_secret_value() if token is not None else ""
    leaked = bool(secret) and (secret in config or _auth_header(secret).split()[-1] in config)
    if leaked or "extraheader" in config.lower() or "x-access-token" in config:
        raise SandboxSecurityError("credential found in .git/config after clone")


def read_root_file(root: Path, name: str, limit: int) -> bytes | None:
    """Read ``root/name`` from the pristine clone if it is a regular file of at most ``limit``
    bytes. Symlinks are refused (``O_NOFOLLOW``): a repo could point one at a host file."""
    if "/" in name or name in {"", ".", ".."}:
        raise ValueError("name must be a single path component")
    try:
        fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(limit + 1)[: limit + 1] or None
    finally:
        os.close(fd)
