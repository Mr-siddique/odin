"""Run host processes (``docker``, ``git``) with argv lists, capped output and a timeout.

No shell is ever involved on the host: every call is ``asyncio.create_subprocess_exec(*argv)``.
The runner is a ``Protocol`` so tests can record the exact argv / env and script the results.
"""

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol

# Environment variables the ``docker`` CLI may need to reach the daemon. Everything else from the
# host environment (ODIN_*, ANTHROPIC_*, GITHUB_*, cloud credentials …) is dropped, so nothing the
# worker holds can reach the CLI, let alone a container (we never use ``--env VAR`` passthrough
# or ``--env-file`` either).
DOCKER_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
        "DOCKER_API_VERSION",
    }
)


def docker_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The allowlisted subset of ``source`` (default: ``os.environ``)."""
    env = os.environ if source is None else source
    return {k: v for k, v in env.items() if k in DOCKER_ENV_ALLOWLIST}


@dataclass(frozen=True)
class ProcResult:
    # None when the process was killed after the timeout.
    returncode: int | None
    stdout: bytes
    stderr: bytes
    # Bytes dropped from the *front* of each stream (the tail is kept).
    stdout_dropped: int
    stderr_dropped: int
    duration_seconds: float
    timed_out: bool


class ProcessRunner(Protocol):
    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        stdin: bytes | Path | None = None,
        timeout: float | None = None,
        output_limit: int = 65536,
        cwd: Path | None = None,
    ) -> ProcResult:
        """Run ``argv``. Raises ``FileNotFoundError`` / ``PermissionError`` if it cannot start."""
        ...


class _Tail:
    """Keeps the last ``limit`` bytes of a stream and counts what was dropped."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.buf = bytearray()
        self.dropped = 0

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        excess = len(self.buf) - self.limit
        if excess > 0:
            del self.buf[:excess]
            self.dropped += excess


async def _drain(stream: asyncio.StreamReader | None, tail: _Tail) -> None:
    if stream is None:
        return
    while chunk := await stream.read(65536):
        tail.feed(chunk)


class SubprocessRunner:
    """The real runner. The child gets its own session, so a timeout kills its whole group."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        stdin: bytes | Path | None = None,
        timeout: float | None = None,
        output_limit: int = 65536,
        cwd: Path | None = None,
    ) -> ProcResult:
        stdin_file: IO[bytes] | None = None
        if isinstance(stdin, Path):
            stdin_file = stdin.open("rb")
        try:
            return await self._run(argv, env, stdin, stdin_file, timeout, output_limit, cwd)
        finally:
            if stdin_file is not None:
                stdin_file.close()

    async def _run(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        stdin: bytes | Path | None,
        stdin_file: IO[bytes] | None,
        timeout: float | None,
        output_limit: int,
        cwd: Path | None,
    ) -> ProcResult:
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=stdin_file
            if stdin_file is not None
            else (asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env),
            cwd=cwd,
            start_new_session=True,
        )
        out, err = _Tail(output_limit), _Tail(output_limit)

        async def communicate() -> None:
            readers = asyncio.gather(_drain(proc.stdout, out), _drain(proc.stderr, err))
            if isinstance(stdin, bytes) and proc.stdin is not None:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    proc.stdin.write(stdin)
                    await proc.stdin.drain()
                proc.stdin.close()
            await readers
            await proc.wait()

        timed_out = False
        try:
            await asyncio.wait_for(communicate(), timeout)
        except TimeoutError:
            timed_out = True
            _kill_group(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 10)
        except BaseException:
            # Cancelled: never leave the child running.
            _kill_group(proc)
            raise
        return ProcResult(
            returncode=None if timed_out else proc.returncode,
            stdout=bytes(out.buf),
            stderr=bytes(err.buf),
            stdout_dropped=out.dropped,
            stderr_dropped=err.dropped,
            duration_seconds=time.monotonic() - started,
            timed_out=timed_out,
        )


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
