"""Read API backing the dashboard (spec §14) plus repository configuration."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from odin.api.deps import require_api_token
from odin.config import Settings, get_settings
from odin.db.models import Approval, Clarification, Finding, Repository, Task, TaskEvent
from odin.db.session import get_session
from odin.domain.qa import validate_checks
from odin.domain.repos import check_trigger_label, is_plain_full_name, is_valid_branch_name
from odin.domain.states import ACTIVE_STATES, TaskState

router = APIRouter(dependencies=[Depends(require_api_token)], tags=["dashboard"])
Session = Annotated[AsyncSession, Depends(get_session)]


class _RepositorySettings(BaseModel):
    """Per-repository settings shared by create and update, with the same validation."""

    # Per-task budget in US dollars (ADR-0016); None = ODIN_TASK_BUDGET_USD.
    budget_usd: float | None = Field(default=None, ge=0, le=10_000, allow_inf_nan=False)
    # QA check commands, name -> command (decisions 25, 31). Operator override: empty (or null) = the
    # repository's own ``.odin/checks.toml`` ``[checks]``, read from its default branch.
    checks: dict[str, Any] | None = None

    @field_validator("checks")
    @classmethod
    def _checks(cls, v: dict[str, Any] | None) -> dict[str, str]:
        return validate_checks(v or {})


class RepositoryIn(_RepositorySettings):
    # Unknown fields are refused, not ignored (QA-10 F10): a removed override such as
    # ``sandbox_image`` must not look accepted.
    model_config = ConfigDict(extra="forbid")
    full_name: str
    # None = ODIN_DEFAULT_TRIGGER_LABEL (decision 32).
    trigger_label: str | None = None
    default_branch: str = "main"
    # False = Odin ignores the repository; pre-registering it disabled also keeps decision 32's
    # auto-registration away from it.
    enabled: bool = True
    # Fix rounds before the loop stops (decision 12); None = ODIN_DEFAULT_MAX_FIX_ITERATIONS.
    max_fix_iterations: int | None = Field(default=None, ge=0, le=20)

    @field_validator("trigger_label")
    @classmethod
    def _label(cls, v: str | None) -> str | None:
        return None if v is None else check_trigger_label(v)

    @field_validator("full_name")
    @classmethod
    def _full_name(cls, v: str) -> str:
        if not is_plain_full_name(v):
            raise ValueError("full_name must be a plain 'owner/repo'")
        return v

    @field_validator("default_branch")
    @classmethod
    def _default_branch(cls, v: str) -> str:
        if not is_valid_branch_name(v):
            raise ValueError("default_branch is not a valid branch name")
        return v


class RepositoryPatch(_RepositorySettings):
    """``PATCH /api/repositories/{id}``: only the fields sent change; ``null`` clears an override
    (back to the repository's ``.odin/checks.toml`` / ``ODIN_TASK_BUDGET_USD``). A new trigger label applies to label
    events from then on; tasks already started keep running (ADR-0009)."""

    model_config = ConfigDict(extra="forbid")
    trigger_label: str | None = None
    max_fix_iterations: int | None = Field(default=None, ge=0, le=20)
    # False switches the repository off (webhooks ignored; tasks already started finish, ADR-0009).
    # Auto-registration never re-enables it (decision 32).
    enabled: bool | None = None

    @field_validator("max_fix_iterations")
    @classmethod
    def _max_fix(cls, v: int | None) -> int:
        if v is None:
            raise ValueError("max_fix_iterations can't be null")
        return v

    @field_validator("enabled")
    @classmethod
    def _enabled(cls, v: bool | None) -> bool:
        if v is None:
            raise ValueError("enabled can't be null")
        return v

    @field_validator("trigger_label")
    @classmethod
    def _label(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("trigger label can't be null")
        return check_trigger_label(v)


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
    if data["trigger_label"] is None:
        data["trigger_label"] = settings.default_trigger_label
    # GitHub names are case-insensitive: "Acme/Shop" is the row "acme/shop" (ADR-0022).
    existing = await _repository_named(session, body.full_name)
    if existing is not None:
        raise _already_registered(existing)
    repo = Repository(**data)
    session.add(repo)
    try:
        await session.commit()
    except IntegrityError:  # registered concurrently (a webhook or another POST)
        await session.rollback()
        existing = await _repository_named(session, body.full_name)
        raise _already_registered(existing) from None
    return repo


async def _repository_named(session: AsyncSession, full_name: str) -> Repository | None:
    stmt = select(Repository).where(func.lower(Repository.full_name) == full_name.lower()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


def _already_registered(existing: Repository | None) -> HTTPException:
    if existing is None:
        return HTTPException(status_code=409, detail="repository already registered")
    return HTTPException(
        status_code=409,
        detail=f"repository already registered (id {existing.id}); use PATCH /api/repositories/{existing.id}",
    )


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
