"""Getting the pinned Claude Code CLI into a sandbox (chunk 6b, ADR-0017).

The worker downloads the **standalone Linux binary** of ``ODIN_CLAUDE_CODE_VERSION`` once per
platform from Anthropic's release bucket (the layout the official ``install.sh`` uses:
``<dist>/<version>/manifest.json`` with a SHA-256 per platform, ``<dist>/<version>/<platform>/claude``),
checks it against the manifest's checksum and size, and keeps it in a host cache as a ready-made tar
(one file, ``opt/odin/bin/claude``, owned by root, mode 0755). For every run the tar is copied into
the container with plain ``docker cp`` (which keeps the tar's root ownership; ``--archive`` would
chown everything to the sandbox user, QA-6b F2) before anything else runs there.

Why not install inside the sandbox: stack images differ (no node for npm, no curl in slim images,
musl vs glibc), a per-run download costs ~400 MB of egress and minutes, and the install would run
with the repository's code next to it. Why not an Odin-built image layer: one derived image per
stack image and per-repository custom image, rebuilt on every version bump. Copying a verified
binary works with any image that has ``/bin/sh`` and git (the sandbox's existing requirements).

The binary is root-owned in a root-owned directory, so the sandbox user (non-root) cannot replace
it. The tar has no ``opt`` entry, so the image's own ``/opt`` is left as it is. The cache is
re-verified (SHA-256 of the tar member) on every use: ~0.2 s for the ~385 MB tar, so no
per-process "already verified" state that a cache file modified in place could slip past.
"""

import asyncio
import hashlib
import json
import os
import re
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import structlog

from odin.config import Settings
from odin.redaction import printable
from odin.sandbox.errors import SandboxInfraError, SandboxSecurityError
from odin.sandbox.protocols import Workspace

log = structlog.get_logger()

# Fixed by design: where the binary lives in every sandbox.
INSTALL_DIR = "/opt/odin/bin"
INSTALL_PATH = f"{INSTALL_DIR}/claude"
_MEMBER = INSTALL_PATH.lstrip("/")
# ``uname -m`` and the C library of the sandbox image (same musl test as install.sh).
DETECT_SCRIPT = (
    "uname -m; if [ -f /lib/libc.musl-x86_64.so.1 ] || [ -f /lib/libc.musl-aarch64.so.1 ] "
    "|| ls /lib/ld-musl-* >/dev/null 2>&1; then echo musl; else echo glibc; fi"
)
_ARCH = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_BINARY_BYTES = 2 * 1024**3
_CHUNK = 1024 * 1024


def platform_for(detect_output: str) -> str:
    """``linux-<arch>[-musl]`` from ``DETECT_SCRIPT``'s output (untrusted text from the image)."""
    lines = detect_output.split()
    arch = _ARCH.get(lines[0]) if lines else None
    if arch is None or len(lines) < 2 or lines[1] not in ("musl", "glibc"):
        raise SandboxInfraError(
            f"Claude Code has no build for this sandbox image ({detect_output.strip()[:60]!r})", transient=False
        )
    return f"linux-{arch}" + ("-musl" if lines[1] == "musl" else "")


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "odin" / "claude-code"


@dataclass(frozen=True)
class ClaudeCodeConfig:
    version: str
    dist_url: str
    cache_dir: Path
    download_timeout_seconds: float
    # ``claude --version`` in the sandbox after the copy.
    probe_timeout_seconds: float = 60

    @classmethod
    def from_settings(cls, settings: Settings) -> "ClaudeCodeConfig":
        return cls(
            version=settings.claude_code_version,
            dist_url=settings.claude_code_dist_url.rstrip("/"),
            cache_dir=Path(settings.claude_code_cache_dir) if settings.claude_code_cache_dir else default_cache_dir(),
            download_timeout_seconds=settings.claude_code_download_timeout_seconds,
            probe_timeout_seconds=settings.sandbox_probe_timeout_seconds,
        )


def build_tar(binary: Path, dest: Path) -> None:
    """The cached artefact: ``opt/odin/bin/claude`` (0755) and the ``opt/odin`` and
    ``opt/odin/bin`` directories, all root-owned. No ``opt`` entry: extracting it would reset the
    image's ``/opt`` (owner, mode) to the tar's (QA-6b F2); Docker creates it root-owned if the
    image has none."""
    with tarfile.open(dest, "w", format=tarfile.PAX_FORMAT) as tar:
        parts = _MEMBER.split("/")
        for i in range(2, len(parts)):
            d = tarfile.TarInfo("/".join(parts[:i]))
            d.type, d.mode, d.uid, d.gid = tarfile.DIRTYPE, 0o755, 0, 0
            tar.addfile(d)
        info = tarfile.TarInfo(_MEMBER)
        info.size, info.mode, info.uid, info.gid = binary.stat().st_size, 0o755, 0, 0
        with binary.open("rb") as fh:
            tar.addfile(info, fh)


def tar_member_sha256(tar_path: Path) -> str | None:
    """SHA-256 of the binary inside a cached tar; None if the tar is not the expected shape."""
    try:
        with tarfile.open(tar_path, "r:") as tar:
            member = next((m for m in tar.getmembers() if m.name == _MEMBER), None)
            if member is None or not member.isreg():
                return None
            fh = tar.extractfile(member)
            if fh is None:
                return None
            digest = hashlib.sha256()
            while chunk := fh.read(_CHUNK):
                digest.update(chunk)
            return digest.hexdigest()
    except (tarfile.TarError, OSError):
        return None


class ClaudeCodeInstaller:
    """Downloads (once), verifies and copies the pinned Claude Code binary into workspaces."""

    def __init__(self, config: ClaudeCodeConfig, *, http: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._http = http
        self._locks: dict[str, asyncio.Lock] = {}

    def _dir(self, platform: str) -> Path:
        return self.config.cache_dir / self.config.version / platform

    async def install(self, ws: Workspace) -> str:
        """Copy the binary into ``ws`` and check that it runs. Returns its in-container path."""
        res = await ws.exec(DETECT_SCRIPT, timeout=self.config.probe_timeout_seconds)
        if not res.ok:
            raise SandboxInfraError(f"cannot detect the sandbox platform (exit {res.exit_code})")
        platform = platform_for(res.stdout)
        tar = await self.archive(platform)
        await ws.add_archive(tar)
        probe = await ws.exec(f"{INSTALL_PATH} --version", timeout=self.config.probe_timeout_seconds)
        if not probe.ok or self.config.version not in probe.stdout:
            raise SandboxInfraError(
                f"Claude Code {self.config.version} does not run in the sandbox (exit {probe.exit_code}): "
                f"{printable((probe.stdout + probe.stderr).strip()[-300:])}",
                transient=False,
            )
        return INSTALL_PATH

    async def archive(self, platform: str) -> Path:
        """The verified cached tar for ``platform``, downloading it first if needed."""
        lock = self._locks.setdefault(platform, asyncio.Lock())
        async with lock:
            directory = self._dir(platform)
            tar, expected_file = directory / "claude.tar", directory / "claude.sha256"
            expected = await asyncio.to_thread(_read_expected, tar, expected_file)
            if expected is not None:
                if await self._verify(tar, expected):
                    return tar
                log.warning("claude_code.cache_invalid", platform=platform, version=self.config.version)
            await self._download(platform, directory)
            return tar

    def _timeout(self) -> httpx.Timeout:
        """Per request, so ``ODIN_CLAUDE_CODE_DOWNLOAD_TIMEOUT_SECONDS`` also applies to an injected
        client (QA-6b F4)."""
        return httpx.Timeout(self.config.download_timeout_seconds)

    async def _verify(self, tar: Path, expected: str) -> bool:
        return bool(_SHA256.fullmatch(expected)) and await asyncio.to_thread(tar_member_sha256, tar) == expected

    async def _get(self, client: httpx.AsyncClient, url: str) -> bytes:
        try:
            resp = await client.get(url, follow_redirects=False, timeout=self._timeout())
        except httpx.HTTPError as exc:
            raise SandboxInfraError(f"cannot download {url}: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise SandboxInfraError(
                f"cannot download {url}: HTTP {resp.status_code}", transient=resp.status_code >= 500
            )
        return resp.content

    def _manifest_entry(self, data: bytes, platform: str) -> tuple[str, int]:
        try:
            manifest: Any = json.loads(data[:MAX_MANIFEST_BYTES])
            entry = manifest["platforms"][platform]
            checksum, size = entry["checksum"], entry["size"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SandboxInfraError(
                f"Claude Code {self.config.version} manifest has no usable entry for {platform}", transient=False
            ) from exc
        if manifest.get("version") != self.config.version or not isinstance(checksum, str):
            raise SandboxInfraError("Claude Code manifest does not match the pinned version", transient=False)
        if not _SHA256.fullmatch(checksum) or not isinstance(size, int) or not 0 < size <= MAX_BINARY_BYTES:
            raise SandboxInfraError("Claude Code manifest entry is malformed", transient=False)
        return checksum, size

    async def _download(self, platform: str, directory: Path) -> None:
        base = f"{self.config.dist_url}/{self.config.version}"
        owned = self._http is None
        client = self._http or httpx.AsyncClient(timeout=self.config.download_timeout_seconds)
        try:
            checksum, size = self._manifest_entry(await self._get(client, f"{base}/manifest.json"), platform)
            tmp_bin = await asyncio.to_thread(_new_temp, directory)
            try:
                digest, received = hashlib.sha256(), 0
                with tmp_bin.open("wb") as out:
                    try:
                        async with client.stream(
                            "GET", f"{base}/{platform}/claude", follow_redirects=False, timeout=self._timeout()
                        ) as resp:
                            if resp.status_code != 200:
                                raise SandboxInfraError(f"cannot download Claude Code: HTTP {resp.status_code}")
                            async for chunk in resp.aiter_bytes(_CHUNK):
                                received += len(chunk)
                                if received > size:
                                    raise SandboxSecurityError("Claude Code download is larger than its manifest says")
                                digest.update(chunk)
                                out.write(chunk)
                    except httpx.HTTPError as exc:
                        raise SandboxInfraError(f"cannot download Claude Code: {type(exc).__name__}") from exc
                if received < size:
                    # A connection closed early (not every transport checks the length): retry later.
                    raise SandboxInfraError(
                        f"Claude Code download ended early ({received} of {size} bytes)", transient=True
                    )
                if digest.hexdigest() != checksum:
                    # TLS-verified source, the full size, yet the bytes differ from its own
                    # manifest: never run it.
                    raise SandboxSecurityError(
                        f"Claude Code {self.config.version} ({platform}) failed checksum verification"
                    )
                await asyncio.to_thread(_store, tmp_bin, directory, checksum)
            finally:
                await asyncio.to_thread(tmp_bin.unlink, missing_ok=True)
            log.info("claude_code.downloaded", version=self.config.version, platform=platform, bytes=size)
        finally:
            if owned:
                await client.aclose()


def _read_expected(tar: Path, expected_file: Path) -> str | None:
    if not tar.exists() or not expected_file.exists():
        return None
    return expected_file.read_text().strip()


def _new_temp(directory: Path, suffix: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".claude-", suffix=suffix, dir=directory)
    os.close(fd)
    return Path(name)


def _store(binary: Path, directory: Path, checksum: str) -> None:
    """Wrap the verified binary into the cached tar and record its checksum (atomic renames).

    Several worker processes may store the same platform at once: every temp file has a unique
    name (QA-6b F5), and they all store the same verified bytes, so whichever rename lands last
    wins with identical content. A reader that sees a new tar with an old checksum (or the
    reverse) re-downloads; it never runs an unverified binary."""
    tmp_tar = _new_temp(directory)
    tmp_sum = _new_temp(directory, suffix=".claude.sha256.tmp")
    try:
        build_tar(binary, tmp_tar)
        tmp_sum.write_text(checksum + "\n")
        os.replace(tmp_tar, directory / "claude.tar")
        os.replace(tmp_sum, directory / "claude.sha256")
    finally:
        tmp_tar.unlink(missing_ok=True)
        tmp_sum.unlink(missing_ok=True)
