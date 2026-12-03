"""Sandbox errors (ADR-0014).

``SandboxInfraError`` is an *infrastructure* failure: Docker missing or unreachable, an image
that cannot be pulled, a container that vanished, a clone that could not reach the remote. It is
never a verdict on the code under test (G7, ``QAReport.infrastructure_failure``). A command that
ran and exited non-zero is not an error at all: it is an ``ExecResult``.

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
