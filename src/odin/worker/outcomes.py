"""How a step run ended, and how a failure is classified (ADR-0012 outcome table)."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

import httpx

from odin.github.app_auth import GitHubAppAuthError, InvalidRepoName
from odin.github.errors import classify_response
from odin.worker.steps import WorkerConfigError

ERROR_MAX_CHARS = 500
# GitHub token formats (ghs_ installation, ghp_/gho_/ghu_/ghr_, fine-grained github_pat_), bare
# JWTs (the App JWT), and "Bearer <x>" / "token <x>" credentials. Defence in depth (G6): our GitHub
# layer never puts secrets in messages, but an unexpected exception from a step might. Token
# prefixes are matched without ``\b`` so e.g. "x_ghs_..." (underscore is a word char) is caught.
_SECRET_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(?i:bearer\s+)\S+"
    r"|(?i:token\s+)\S+"
)


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    # A webhook changed the task (version or state) before the step could commit; result dropped.
    SUPERSEDED = "superseded"
    # This worker no longer held the lease (it expired and maybe another worker took the task).
    LEASE_LOST = "lease_lost"
    RETRY = "retry"
    FAILED = "failed"
    BLOCKED = "blocked"
    # App-wide failure: the caller should stop claiming for ``RunResult.pause_seconds``.
    APP_PAUSED = "app_paused"
    # No step is registered for the claimed state; the lease was released untouched.
    SKIPPED = "skipped"
    # Recording the failure itself failed (DB connection lost, a constraint error, ...). Logged with
    # the traceback; attempts NOT incremented; the lease is deliberately KEPT until it expires.
    BOOKKEEPING_FAILED = "bookkeeping_failed"


@dataclass(frozen=True)
class RunResult:
    task_id: int
    outcome: Outcome
    error: str | None = None
    not_before: datetime | None = None
    # Set only for APP_PAUSED: how long the process loop should stop claiming.
    pause_seconds: float | None = None


FailureKind = Literal["transient", "permanent", "app"]
Phase = Literal["github", "step"]


@dataclass(frozen=True)
class Failure:
    kind: FailureKind
    error: str
    retry_after: float | None = None
    # Not a classified GitHub/transport/config error: log it with the traceback.
    unexpected: bool = False


def describe_error(exc: BaseException) -> str:
    """Exception type plus message, at most 500 characters (``Task.last_error`` / event payloads).

    Anything shaped like a GitHub token or bearer credential is replaced before truncation.
    """
    message = _SECRET_RE.sub("[redacted]", str(exc))
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return text[:ERROR_MAX_CHARS]


def classify_failure(exc: BaseException, *, phase: Phase, now: float) -> Failure:
    """Map an exception from resolving GitHub (``phase="github"``) or running a step to an action.

    ``now`` is epoch seconds, for ``x-ratelimit-reset``.

    - App-wide: ``GitHubAppAuthError`` with status 401 (the App JWT was rejected), or with no
      status and not transient (configuration / key errors); ``WorkerConfigError``.
    - Transient: transient ``GitHubAppAuthError``; a transient ``httpx.HTTPStatusError`` (by
      ``classify_response``); a 401 from a REST call (the client already refreshed the token once,
      so this is an installation-token problem, not proof the task is bad); ``httpx.TransportError``;
      anything unexpected.
    - Permanent (BLOCKED): any other ``GitHubAppAuthError`` or ``httpx.HTTPStatusError``
      (404 = App not installed, 403 forbidden, 422, ...); ``InvalidRepoName`` (from
      ``find_repo_installation``). Any other ValueError (a JSON decode error, a pydantic
      ValidationError) is unexpected, hence transient, in either phase.

    ``phase`` is recorded with the failure; it does not change the classification.
    """
    error = describe_error(exc)
    if isinstance(exc, WorkerConfigError):
        return Failure("app", error)
    if isinstance(exc, GitHubAppAuthError):
        if exc.status_code == 401 or (exc.status_code is None and not exc.transient):
            return Failure("app", error)
        if exc.transient:
            return Failure("transient", error, exc.retry_after)
        return Failure("permanent", error)
    if isinstance(exc, httpx.HTTPStatusError):
        info = classify_response(exc.response, now=now)
        if info.transient:
            return Failure("transient", error, info.retry_after)
        if info.status_code == 401:
            return Failure("transient", error)
        return Failure("permanent", error)
    if isinstance(exc, httpx.TransportError):
        return Failure("transient", error)
    if isinstance(exc, InvalidRepoName):
        return Failure("permanent", error)
    return Failure("transient", error, unexpected=True)
