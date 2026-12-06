"""The repository-declared sandbox in the steps (product decision 31, ADR-0021).

- ``check_repo_environment``: the readiness gate's part (zero tokens): both files read from the
  **default branch** through the GitHub contents API, ``checks.toml`` parsed. Returns the problems.
- ``render_environment_comment``: the comment for a missing/invalid file (the gate, or a sandbox that
  found the default branch changed since) or a failed image build.
- ``block_on_environment``: what the developer, QA and review steps do when the sandbox refuses the
  repository's environment (``RepoEnvironmentError``, raised before any agent starts): one comment,
  a ``sandbox.environment_failed`` event (with the build log's scrubbed end) and BLOCKED. Not a fix
  round; nothing was spent.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Task
from odin.domain.repo_env import (
    EnvPaths,
    environment_problems,
    render_build_failed,
    render_problems,
    render_repo_env,
    span,
)
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.orchestrator.comments import CLARIFICATION_MARKER, code_span, post_and_record
from odin.sandbox.errors import RepoEnvironmentError
from odin.services.tasks import record_event, transition


def env_paths(settings: Settings) -> EnvPaths:
    return settings.repo_env_paths()


async def check_repo_environment(github: GitHubGateway, task: Task, settings: Settings) -> list[str]:
    """Problems with the repository's sandbox files on its default branch (``Repository.default_branch``,
    the branch the sandbox reads them from); empty = ready. GitHub errors are raised."""
    repo = task.repository
    paths = env_paths(settings)
    cap = settings.repo_env_file_max_bytes
    dockerfile = await github.read_file(repo.full_name, paths.dockerfile, ref=repo.default_branch, max_bytes=cap)
    checks = await github.read_file(repo.full_name, paths.checks_file, ref=repo.default_branch, max_bytes=cap)
    problems, _ = environment_problems(dockerfile, checks, paths=paths, max_bytes=cap)
    return problems


def render_missing_environment(settings: Settings, task: Task, problems: list[str] | tuple[str, ...]) -> str:
    """The refusal for missing/invalid files (``ODIN_REPO_ENV_COMMENT``), without the marker."""
    paths = env_paths(settings)
    return render_repo_env(
        settings.repo_env_comment_template(), problems=render_problems(problems), dockerfile=span(paths.dockerfile),
        checks_file=span(paths.checks_file), env_dir=span(paths.env_dir),
        label=code_span(task.repository.trigger_label),
    )  # fmt: skip


def render_environment_comment(settings: Settings, task: Task, exc: RepoEnvironmentError) -> str:
    """The comment for a refused environment, without the marker: the missing/invalid-files text, or
    the build-failed text (``ODIN_SANDBOX_BUILD_FAILED_COMMENT``) with Odin's reason."""
    if exc.kind != "build_failed":
        return render_missing_environment(settings, task, exc.problems)
    return render_build_failed(
        settings.build_failed_comment_template(), reason=exc.reason, dockerfile=span(env_paths(settings).dockerfile),
        label=code_span(task.repository.trigger_label),
    )  # fmt: skip


def environment_event(exc: RepoEnvironmentError, step: str) -> dict[str, Any]:
    return {"step": step, "kind": exc.kind, "problems": list(exc.problems), "reason": exc.reason,
            "image": exc.image, "log_tail": exc.log_tail}  # fmt: skip


async def block_on_environment(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    exc: RepoEnvironmentError, *, step: str,
) -> None:  # fmt: skip
    """Comment + ``sandbox.environment_failed`` + BLOCKED (``post_and_record`` checks the version first)."""
    body = f"{CLARIFICATION_MARKER}\n" + render_environment_comment(settings, task, exc)
    posted = await post_and_record(session, task, github, settings, claimed_version, body, f"{step}_env_{exc.kind}")
    record_event(session, task, "sandbox.environment_failed",
                 environment_event(exc, step) | {"comment_id": posted.comment_id})  # fmt: skip
    what = "image build failed" if exc.kind == "build_failed" else "files missing or invalid"
    await transition(session, task, TaskState.BLOCKED, f"{step}: repository sandbox {what}")
