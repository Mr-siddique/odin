"""The repository's own sandbox image (product decision 31, ADR-0021).

``RepoEnvironments.prepare`` runs inside ``DockerSandbox.create``, on the **pristine host clone**
(before any container touched it), and never reads the working branch ``odin/issue-<n>``:

1. The ``.odin/`` tree (``ODIN_REPO_ENV_DIR``) is taken from the default branch's commit
   (``clone.base_sha`` = ``origin/<default>``) with ``git ls-tree``; every entry must be a regular
   file (no symlink, no submodule), the whole tree at most ``ODIN_REPO_ENV_CONTEXT_MAX_BYTES``.
   Missing or invalid files: ``RepoEnvironmentError("invalid")`` with the same problems the
   readiness gate reports (``domain.repo_env.environment_problems``).
2. ``checks.toml`` is parsed (the install command and the checks of every step come from here).
3. The image tag is ``<ODIN_SANDBOX_ENV_IMAGE>:<sha256(clone URL, tree id)>``: the git tree id
   covers every file name, mode and byte under ``.odin/``, so a change to any of them is a new tag
   and an unchanged tree reuses the cached image. An existing tag without Odin's label is refused
   (never reused, never overwritten).
4. On a miss: the tree's blobs are written into a fresh temp directory, which is the **whole**
   build context (nothing else of the repository), and ``docker build`` runs with no build args, no
   secrets, no ``--privileged``/entitlements, labelled ``<prefix>.env=true``, under
   ``ODIN_SANDBOX_BUILD_TIMEOUT_SECONDS``. A non-zero exit or the timeout is
   ``RepoEnvironmentError("build_failed")`` carrying the scrubbed end of the build output. Builds of
   one tag are serialised in this worker (a lock per tag, the tag checked again under it); two
   workers building the same tag at once both produce the same image (harmless, ADR-0021).

The container is created from the image **ID** read after the build, so a concurrent re-tag never
changes what a run uses. The build itself runs on the host's Docker daemon with normal build
networking, not through the sandbox's egress proxy (ADR-0021 residual: the Dockerfile is
human-reviewed on the default branch).
"""

import asyncio
import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import structlog

from odin.config import Settings
from odin.domain.qa import tail
from odin.domain.repo_env import EnvPaths, RepoChecks, environment_problems
from odin.sandbox.clone import CloneResult, HostGit, git_env
from odin.sandbox.errors import RepoEnvironmentError, SandboxInfraError
from odin.sandbox.process import ProcResult

if TYPE_CHECKING:
    from odin.sandbox.docker import DockerCli

log = structlog.get_logger()

# Safety caps (not operational config): files in the build context, and characters of a path.
MAX_CONTEXT_FILES = 1000
# One ``ls-tree -l`` record: mode, type, sha, size (about 100 bytes) and a path git keeps to 4096.
_MAX_RECORD_BYTES = 4096 + 128
_REGULAR_MODES = {"100644": 0o644, "100755": 0o755}
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


@dataclass(frozen=True)
class EnvironmentConfig:
    """From ``Settings`` (``ODIN_REPO_ENV_*``, ``ODIN_SANDBOX_ENV_IMAGE``, ``ODIN_SANDBOX_BUILD_*``)."""

    paths: EnvPaths
    file_max_bytes: int
    context_max_bytes: int
    image_name: str
    build_timeout_seconds: float
    log_tail_chars: int
    output_limit_bytes: int
    pull: bool = True

    @classmethod
    def from_settings(cls, settings: Settings) -> "EnvironmentConfig":
        return cls(
            paths=settings.repo_env_paths(),
            file_max_bytes=settings.repo_env_file_max_bytes,
            context_max_bytes=settings.repo_env_context_max_bytes,
            image_name=settings.sandbox_env_image,
            build_timeout_seconds=settings.sandbox_build_timeout_seconds,
            log_tail_chars=settings.sandbox_build_log_tail_chars,
            output_limit_bytes=settings.sandbox_output_limit_bytes,
            pull=settings.sandbox_build_pull,
        )


@dataclass(frozen=True)
class RepoEnvironment:
    """What a workspace runs on: the image built from the default branch's ``.odin/`` and its
    ``checks.toml``. ``env``: constant variables for every command (never host values)."""

    image: str  # the image ID the container was created from
    tag: str
    tree: str  # the git tree id of the default branch's ``.odin/``
    install_command: str | None
    checks: Mapping[str, str]
    built: bool = False  # True if this run built the image (a cache miss)
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Entry:
    mode: int
    sha: str
    size: int
    path: str  # relative to the ``.odin/`` tree


@dataclass(frozen=True)
class _Blob:
    size: int
    content: bytes | None


# Bumped when what Odin builds from the same files changes (build flags, context layout): a new tag.
_TAG_FORMAT = "1"


def environment_tag(image_name: str, source_url: str, tree: str, *, dockerfile: str, pull: bool) -> str:
    """``<image_name>:<sha256>`` (a valid docker tag: 64 hex) over the tag format, the clone URL,
    the tree id, the Dockerfile's name and the pull flag: anything that changes the build (QA-10 F14)."""
    key = "\0".join((_TAG_FORMAT, source_url, tree, dockerfile, "pull" if pull else "no-pull"))
    return f"{image_name}:{hashlib.sha256(key.encode()).hexdigest()}"


class RepoEnvironments:
    """Builds or reuses each repository's image (see the module docstring)."""

    def __init__(
        self, cli: "DockerCli", git: HostGit, config: EnvironmentConfig, *, label_prefix: str, home: str
    ) -> None:
        self.cli = cli
        self.git = git
        self.cfg = config
        self.prefix = label_prefix
        self.home = home
        self._locks: dict[str, asyncio.Lock] = {}

    def label(self, name: str) -> str:
        return f"{self.prefix}.{name}"

    async def prepare(self, clone: CloneResult, *, source_url: str, work: Path) -> RepoEnvironment:
        """The environment for ``clone`` (its ``base_sha`` is the default branch). ``work``: an empty
        host directory Odin owns (the build context goes there). Raises ``RepoEnvironmentError`` for the
        repository's own problems, ``SandboxInfraError`` for Docker/git problems."""
        env = git_env(work)
        tree = await self._tree(clone, env)
        entries = await self._entries(clone, env, tree) if tree is not None else {}
        paths = self.cfg.paths
        dockerfile = await self._blob(clone, env, entries.get(paths.dockerfile_name))
        checks_file = await self._blob(clone, env, entries.get(paths.checks_name))
        problems, checks = environment_problems(
            dockerfile, checks_file, paths=paths,
            max_bytes=self.cfg.file_max_bytes,
        )  # fmt: skip
        if problems or checks is None or tree is None:
            raise RepoEnvironmentError("invalid", "; ".join(problems) or "invalid environment",
                                       problems=tuple(problems))  # fmt: skip
        tag = environment_tag(self.cfg.image_name, source_url, tree, dockerfile=paths.dockerfile_name,
                              pull=self.cfg.pull)  # fmt: skip
        lock = self._locks.setdefault(tag, asyncio.Lock())
        async with lock:
            image = await self._cached(tag)
            built = image is None
            if image is None:
                image = await self._build(clone, env, tag, tree, entries, work / "context")
        log.info("sandbox.environment", tag=tag, tree=tree, built=built)
        return self._environment(image, tag, tree, checks, built)

    def _environment(self, image: str, tag: str, tree: str, checks: RepoChecks, built: bool) -> RepoEnvironment:
        return RepoEnvironment(image=image, tag=tag, tree=tree, install_command=checks.install,
                               checks=dict(checks.checks), built=built,
                               env={"HOME": self.home, "CI": "true"})  # fmt: skip

    # -- the default branch's tree ------------------------------------------------------------------

    async def _git(self, clone: CloneResult, env: Mapping[str, str], args: list[str], *,
                   output_limit: int | None = None) -> ProcResult:  # fmt: skip
        res = await self.git.run(["--literal-pathspecs", *args], env=env, cwd=clone.path, output_limit=output_limit)
        if res.timed_out or res.returncode != 0:
            err = res.stderr.decode("utf-8", "replace").strip()[-300:]
            raise SandboxInfraError(f"git {args[0]} on the host clone failed (exit {res.returncode}): {err}")
        return res

    async def _tree(self, clone: CloneResult, env: Mapping[str, str]) -> str | None:
        """The tree id of ``.odin/`` on the default branch, None if it is missing or not a directory."""
        res = await self._git(clone, env, ["ls-tree", "-z", clone.base_sha, "--", self.cfg.paths.env_dir])
        for record in res.stdout.split(b"\0"):
            meta, _, path = record.partition(b"\t")
            parts = meta.decode("ascii", "replace").split()
            if path.decode("utf-8", "replace") == self.cfg.paths.env_dir and len(parts) == 3:
                _mode, kind, sha = parts
                return sha if kind == "tree" and _SHA_RE.fullmatch(sha) else None
        return None

    async def _entries(self, clone: CloneResult, env: Mapping[str, str], tree: str) -> dict[str, _Entry]:
        """Every file under the tree. Only regular files are allowed (the build context), within the
        size and count caps: anything else is the repository's problem (``invalid``)."""
        res = await self._git(clone, env, ["ls-tree", "-r", "-z", "-l", tree],
                              output_limit=MAX_CONTEXT_FILES * _MAX_RECORD_BYTES)  # fmt: skip
        if res.stdout_dropped:
            raise self._invalid(f"has more than {MAX_CONTEXT_FILES} files or file names too long")
        entries: dict[str, _Entry] = {}
        total = 0
        for record in filter(None, res.stdout.split(b"\0")):
            meta, _, raw_path = record.partition(b"\t")
            parts = meta.decode("ascii", "replace").split()
            try:
                path = raw_path.decode("utf-8")
            except UnicodeDecodeError:
                raise self._invalid("contains a file name that is not UTF-8") from None
            if len(parts) != 4 or parts[0] not in _REGULAR_MODES or parts[1] != "blob" or not parts[3].isdigit():
                raise self._invalid("may contain only regular files (no symlinks or submodules)")
            if not _safe_relative(path):
                raise self._invalid("contains a file with an unusable path")
            size = int(parts[3])
            total += size
            entries[path] = _Entry(_REGULAR_MODES[parts[0]], parts[2], size, path)
        if len(entries) > MAX_CONTEXT_FILES:
            raise self._invalid(f"has more than {MAX_CONTEXT_FILES} files")
        if total > self.cfg.context_max_bytes:
            raise self._invalid(f"is larger than {self.cfg.context_max_bytes} bytes in all")
        return entries

    def _invalid(self, what: str) -> RepoEnvironmentError:
        problem = f"`{self.cfg.paths.env_dir}` {what}"
        return RepoEnvironmentError("invalid", problem, problems=(problem,))

    async def _blob(self, clone: CloneResult, env: Mapping[str, str], entry: _Entry | None, *,
                    limit: int | None = None) -> _Blob | None:  # fmt: skip
        """A file's bytes (``content`` None when larger than ``limit``, default the file cap)."""
        if entry is None:
            return None
        cap = self.cfg.file_max_bytes if limit is None else limit
        if entry.size > cap:
            return _Blob(entry.size, None)
        res = await self._git(clone, env, ["cat-file", "blob", entry.sha], output_limit=cap + 1)
        if res.stdout_dropped or len(res.stdout) != entry.size:
            raise SandboxInfraError(f"git cat-file returned {len(res.stdout)} bytes for a {entry.size}-byte file")
        return _Blob(entry.size, res.stdout)

    # -- the image ----------------------------------------------------------------------------------

    async def _cached(self, tag: str) -> str | None:
        """The ID of an Odin-built image with ``tag``; None if there is none. A same-tagged image
        without Odin's label is refused (never reused, never re-tagged)."""
        fmt = '{{.Id}}\t{{index .Config.Labels "' + self.label("env") + '"}}'
        res = await self.cli.run(["image", "inspect", "--format", fmt, tag])
        if res.returncode != 0:
            if b"No such" in res.stderr or b"not found" in res.stderr:
                return None
            raise SandboxInfraError(f"docker image inspect failed (exit {res.returncode}): {_err(res)}")
        image, _, owned = res.stdout.decode("utf-8", "replace").strip().partition("\t")
        if owned != "true":
            raise SandboxInfraError(f"image {tag} exists but is not labelled {self.label('env')}; refusing to use it",
                                    transient=False)  # fmt: skip
        if not _IMAGE_ID_RE.fullmatch(image):
            raise SandboxInfraError(f"unexpected image ID for {tag}: {image[:80]!r}")
        return image

    async def _build(self, clone: CloneResult, env: Mapping[str, str], tag: str, tree: str,
                     entries: Mapping[str, _Entry], context: Path) -> str:  # fmt: skip
        await asyncio.to_thread(context.mkdir, 0o700)
        for entry in entries.values():
            blob = await self._blob(clone, env, entry, limit=self.cfg.context_max_bytes)
            assert blob is not None and blob.content is not None  # sizes were checked
            try:
                await asyncio.to_thread(_write_new, context, entry.path, blob.content, entry.mode)
            except OSError as exc:
                # A path the host can't hold (a file and a directory of one name differing in case on
                # a case-insensitive disk, a name too long): the repository's problem (QA-10 F15).
                log.warning("sandbox.environment_context_unwritable", tag=tag, error=type(exc).__name__)
                raise self._invalid("contains a file Odin can't write to its build context") from None
        argv = [
            "build",
            "--file", str(context / self.cfg.paths.dockerfile_name),
            "--tag", tag,
            "--label", f"{self.label('env')}=true",
            "--label", f"{self.label('env-tree')}={tree}",
            *(["--pull"] if self.cfg.pull else []),
            "--", str(context),
        ]  # fmt: skip
        log.info("sandbox.environment_build", tag=tag, tree=tree, files=len(entries))
        res = await self.cli.run(argv, timeout=self.cfg.build_timeout_seconds,
                                 output_limit=self.cfg.output_limit_bytes)  # fmt: skip
        if res.timed_out or res.returncode != 0:
            output = (res.stdout + b"\n" + res.stderr).decode("utf-8", "replace")
            log_tail = tail(output, self.cfg.log_tail_chars)
            if res.timed_out:
                minutes = max(1, round(self.cfg.build_timeout_seconds / 60))
                reason = f"the Docker build did not finish within {minutes} minute{'s' if minutes != 1 else ''}"
            else:
                reason = f"the Docker build failed (exit code {res.returncode})"
            log.warning("sandbox.environment_build_failed", tag=tag, tree=tree, reason=reason)
            raise RepoEnvironmentError("build_failed", reason, reason=reason, log_tail=log_tail, image=tag)
        image = await self._cached(tag)
        if image is None:
            raise SandboxInfraError(f"image {tag} is missing right after its build")
        return image


def _err(res: ProcResult) -> str:
    return res.stderr.decode("utf-8", "replace").strip()[-500:]


def _safe_relative(path: str) -> bool:
    if not path or path.startswith("/") or "\0" in path or "\\" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _write_new(root: Path, rel: str, data: bytes, mode: int) -> None:
    """Write ``root/rel`` as a new regular file (parents created; never following a link)."""
    target = root.joinpath(*PurePosixPath(rel).parts)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb", closefd=False) as f:
            f.write(data)
    finally:
        os.close(fd)
    os.chmod(target, mode)
