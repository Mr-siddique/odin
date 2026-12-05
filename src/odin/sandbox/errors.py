"""Sandbox errors (ADR-0014).

``SandboxInfraError`` is an *infrastructure* failure: Docker missing or unreachable, a container
that vanished, a clone that could not reach the remote, a probe that timed out. It is
never a verdict on the code under test (G7, ``QAReport.infrastructure_failure``). A command that
ran and exited non-zero is not an error at all: it is an ``ExecResult``. ``RepoEnvironmentError``
is the repository's own problem (its ``.odin`` files, or an image that does not build, including
a base image that cannot be pulled, ADR-0021): permanent, a comment for a human.

Messages are redacted (``odin.redaction.redact_secrets``) and never contain the clone token.
"""

from odin.redaction import redact_secrets


class SandboxError(Exception):
    """Base class. ``transient`` = retrying later may succeed."""

    transient: bool = True

    def __init__(self, message: str, *, transient: bool | None = None) -> None:
        super().__init__(redact_secrets(message)[:2000])
        if transient is not None:
            self.transient = transient


class SandboxInfraError(SandboxError):
    """Docker / container / image / remote problem, not a code failure."""


class CloneError(SandboxInfraError):
    """The host-side clone failed. Transient unless the repository config is wrong
    (e.g. the default branch does not exist): then ``transient=False``."""


class SandboxSecurityError(SandboxError):
    """A safety check failed (e.g. a credential found in ``.git/config``). Never retried."""

    transient = False


class RepoEnvironmentError(SandboxError):
    """The repository's own sandbox (decision 31, ADR-0021) can't be prepared: its files on the
    default branch are missing or invalid (``kind="invalid"``, ``problems``: Odin's phrases with the
    paths as Markdown code spans), or its Dockerfile did not build (``kind="build_failed"``, ``reason``: Odin's
    phrase; ``log_tail``: the scrubbed end of the build output). Needs a human: never retried; the step
    comments and BLOCKs (zero tokens, not a fix round)."""

    transient = False

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        problems: tuple[str, ...] = (),
        reason: str = "",
        log_tail: str = "",
        image: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.problems = problems
        self.reason = reason
        self.log_tail = log_tail
        self.image = image
