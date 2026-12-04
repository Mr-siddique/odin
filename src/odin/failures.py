"""How a failure is classified (ADR-0012 outcome table): shared by the worker and by steps that
retry something themselves (the developer's push, ADR-0017), so it sits below both."""

from dataclasses import dataclass
from typing import Literal

import httpx

from odin.agents.errors import AgentError
from odin.github.app_auth import GitHubAppAuthError, InvalidRepoName
from odin.github.errors import classify_response
from odin.redaction import redact_secrets
from odin.sandbox.errors import SandboxError, SandboxSecurityError

ERROR_MAX_CHARS = 500


class WorkerConfigError(RuntimeError):
    """The worker is missing something a step needs (a GitHub resolver, an agent).

    Treated as App-wide: the worker logs it at critical level and pauses claiming, instead of
    failing every task one by one.
    """


# ``fatal``: a safety check failed; FAILED at once, never retried (ADR-0017).
FailureKind = Literal["transient", "permanent", "app", "fatal"]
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
    message = redact_secrets(str(exc))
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

    - ``SandboxSecurityError`` (ADR-0017): fatal, FAILED at once. Other ``SandboxError``: its
      ``transient`` flag (permanent = BLOCKED).

    - ``AgentError`` (ADR-0013): its own ``kind`` and ``retry_after``. Agents translate their
      SDK's errors (Anthropic: 401/402/403/404/spend cap → app; 429/5xx/529/network → transient;
      413/"prompt is too long" → permanent; other 4xx → transient, logged as error) and unusable
      model output (truncated/context window exceeded/refused → permanent;
      schema-invalid/inconsistent → transient).

    ``phase`` is recorded with the failure; it does not change the classification.
    """
    error = describe_error(exc)
    if isinstance(exc, WorkerConfigError):
        return Failure("app", error)
    if isinstance(exc, AgentError):
        return Failure(exc.kind, error, exc.retry_after)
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
    if isinstance(exc, SandboxSecurityError):
        return Failure("fatal", error)
    if isinstance(exc, SandboxError):
        # Infrastructure (Docker, image, clone/push remote): its own ``transient`` flag. A
        # non-transient one (bad image, branch moved by someone else) needs a human: BLOCKED.
        return Failure("transient" if exc.transient else "permanent", error)
    return Failure("transient", error, unexpected=True)
