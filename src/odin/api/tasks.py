"""Read API backing the dashboard (spec §14) plus repository configuration."""

import re
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.api.deps import require_api_token
from odin.config import IMAGE_PATTERN, Settings, get_settings
from odin.db.models import Approval, Clarification, Finding, Repository, Task, TaskEvent
from odin.db.session import get_session
from odin.domain.qa import validate_checks
from odin.domain.states import ACTIVE_STATES, TaskState

router = APIRouter(dependencies=[Depends(require_api_token)], tags=["dashboard"])
Session = Annotated[AsyncSession, Depends(get_session)]


# GitHub's label name limit.
MAX_LABEL_CHARS = 50


class _RepositorySettings(BaseModel):
    """Per-repository settings shared by create and update, with the same validation."""

    # Sandbox overrides (ADR-0014); None = auto-detect. Commands run with ``sh -c`` inside the
    # repository's container only, never on the host.
    sandbox_image: str | None = Field(default=None, max_length=255)
    install_command: str | None = Field(default=None, max_length=4000)
    test_command: str | None = Field(default=None, max_length=4000)
    # Per-task budget in US dollars (ADR-0016); None = ODIN_TASK_BUDGET_USD.
    budget_usd: float | None = Field(default=None, ge=0, le=10_000, allow_inf_nan=False)
    # QA check commands, name -> command (decision 25, ADR-0018). Operator config only: never read
    # from the repository. Empty (or null) = ODIN_QA_CHECKS, else the detected stack's test command.
    checks: dict[str, Any] | None = None

    @field_validator("checks")
    @classmethod
    def _checks(cls, v: dict[str, Any] | None) -> dict[str, str]:
        return validate_checks(v or {})

    @field_validator("sandbox_image")
    @classmethod
    def _image_ref(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(IMAGE_PATTERN, v):
            raise ValueError("not a valid image reference (e.g. python:3.12-trixie or name@sha256:...)")
        return v

    @field_validator("install_command", "test_command")
    @classmethod
    def _command(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if "\0" in v:
            raise ValueError("command must not contain NUL")
        return v or None


def _check_label(v: str) -> str:
    v = v.strip()
    if not v or len(v) > MAX_LABEL_CHARS or any(ord(c) < 0x20 or ord(c) == 0x7F for c in v):
        raise ValueError(f"trigger label must be 1-{MAX_LABEL_CHARS} printable characters")
    return v


class RepositoryIn(_RepositorySettings):
    full_name: str
    trigger_label: str = "agent"
    default_branch: str = "main"
    # Fix rounds before the loop stops (decision 12); None = ODIN_DEFAULT_MAX_FIX_ITERATIONS.
    max_fix_iterations: int | None = Field(default=None, ge=0, le=20)

    @field_validator("trigger_label")
    @classmethod
    def _label(cls, v: str) -> str:
        return _check_label(v)


class RepositoryPatch(_RepositorySettings):
    """``PATCH /api/repositories/{id}``: only the fields sent change; ``null`` clears an override
    (back to auto-detection / ``ODIN_TASK_BUDGET_USD``). A new trigger label applies to label
    events from then on; tasks already started keep running (ADR-0009)."""

    model_config = ConfigDict(extra="forbid")
    trigger_label: str | None = None
    max_fix_iterations: int | None = Field(default=None, ge=0, le=20)

    @field_validator("max_fix_iterations")
    @classmethod
    def _max_fix(cls, v: int | None) -> int:
        if v is None:
            raise ValueError("max_fix_iterations can't be null")
        return v

    @field_validator("trigger_label")
    @classmethod
    def _label(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("trigger label can't be null")
        return _check_label(v)


class RepositoryOut(BaseModel):
    """What is stored, as stored: no input validators (a row written before a rule existed, e.g. a
    legacy ``trigger_label`` or image reference, must still be listable, not a 500)."""

    model_config = ConfigDict(from_attributes=True)
    id: int
    full_name: str
    trigger_label: str
    default_branch: str
    max_fix_iterations: int
    checks: dict[str, Any] = {}
    enabled: bool
    installation_id: int | None = None
    sandbox_image: str | None = None
    install_command: str | None = None
    test_command: str | None = None
    budget_usd: float | None = None


class TaskSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    repository_id: int
    issue_number: int
    issue_title: str
    issue_url: str
    state: TaskState
    fix_iterations: int
    head_sha: str | None
    pr_url: str | None
    created_at: datetime
    updated_at: datetime


class TransitionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    from_state: TaskState | None
    to_state: TaskState
    reason: str
    actor: str
    created_at: datetime


class TaskDetail(TaskSummary):
    validated_requirements: dict[str, Any] | None
    transitions: list[TransitionOut]
    events: list[dict[str, Any]]
    clarifications: list[dict[str, Any]]
    approvals: list[dict[str, Any]]
    findings: list[dict[str, Any]]


@router.post("/repositories", response_model=RepositoryOut, status_code=201)
async def create_repository(
    body: RepositoryIn, session: Session, settings: Annotated[Settings, Depends(get_settings)]
) -> Repository:
    data = body.model_dump()
    data["checks"] = data["checks"] or {}
    if data["max_fix_iterations"] is None:
        data["max_fix_iterations"] = settings.default_max_fix_iterations
    repo = Repository(**data)
    session.add(repo)
    await session.commit()
    return repo


@router.patch("/repositories/{repo_id}", response_model=RepositoryOut)
async def update_repository(repo_id: int, body: RepositoryPatch, session: Session) -> Repository:
    repo = await session.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="repository not found")
    for name, value in body.model_dump(exclude_unset=True).items():
        setattr(repo, name, value)
    await session.commit()
    return repo


@router.get("/repositories", response_model=list[RepositoryOut])
async def list_repositories(session: Session) -> list[Repository]:
    return list((await session.execute(select(Repository).order_by(Repository.id))).scalars())


@router.get("/repositories/{repo_id}/overview")
async def repository_overview(repo_id: int, session: Session) -> dict[str, Any]:
    rows = await session.execute(
        select(Task.state, func.count()).where(Task.repository_id == repo_id).group_by(Task.state)
    )
    by_state = {state.value: n for state, n in rows.all()}
    return {
        "repository_id": repo_id,
        "total": sum(by_state.values()),
        "waiting_for_context": by_state.get(TaskState.WAITING_FOR_CONTEXT, 0),
        "executing": sum(n for s, n in by_state.items() if TaskState(s) in ACTIVE_STATES)
        - by_state.get(TaskState.WAITING_FOR_CONTEXT, 0),
        "prs_created": by_state.get(TaskState.PR_CREATED, 0),
        "failed": by_state.get(TaskState.FAILED, 0),
        "blocked": by_state.get(TaskState.BLOCKED, 0),
        "by_state": by_state,
    }


@router.get("/tasks", response_model=list[TaskSummary])
async def list_tasks(
    session: Session, state: TaskState | None = None, repository_id: int | None = None, limit: int = 100
) -> list[Task]:
    stmt = select(Task).order_by(Task.id.desc()).limit(min(limit, 500))
    if state:
        stmt = stmt.where(Task.state == state)
    if repository_id:
        stmt = stmt.where(Task.repository_id == repository_id)
    return list((await session.execute(stmt)).scalars())


def _rows(objs: Any, *fields: str) -> list[dict[str, Any]]:
    return [{f: getattr(o, f) for f in fields} for o in objs]


@router.get("/tasks/{task_id}", response_model=TaskDetail)
async def get_task(task_id: int, session: Session) -> dict[str, Any]:
    task = await session.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404)

    async def all_for(model: Any) -> Any:
        return (await session.execute(select(model).where(model.task_id == task_id).order_by(model.id))).scalars()

    return {
        **TaskSummary.model_validate(task).model_dump(),
        "validated_requirements": task.validated_requirements,
        "transitions": task.transitions,
        "events": _rows(await all_for(TaskEvent), "kind", "payload", "created_at"),
        "clarifications": _rows(await all_for(Clarification), "github_comment_id", "body", "created_at"),
        "approvals": _rows(
            await all_for(Approval), "id", "kind", "commit_sha", "approved", "iteration", "report", "created_at"
        ),
        "findings": _rows(
            await all_for(Finding),
            "approval_id",
            "severity",
            "file",
            "line",
            "description",
            "rationale",
            "suggestion",
            "blocking",
            "resolved_in_sha",
        ),
    }
