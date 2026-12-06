"""Persistence model. The DB is the shared context + audit history (spec §11)."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from odin.domain.gates import ApprovalKind
from odin.domain.states import INACTIVE_STATES, TaskState


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


def _state_enum() -> SAEnum:
    return SAEnum(TaskState, native_enum=False, length=32, validate_strings=True)


class Repository(Base):
    """A GitHub repository Odin is allowed to act on. Rows come from ``POST /api/repositories`` or from
    the first trigger (label or insider ``/odin``) of a repository the App is installed on (decision 32,
    ADR-0022).
    A repository with no row (auto-registration off or not applicable) or ``enabled=False`` is ignored."""

    __tablename__ = "repositories"
    __table_args__ = (
        # One row per GitHub repository, whatever its current name (ADR-0022 "Renames"). NULLs (rows
        # registered through the API and not yet seen in a webhook) don't collide.
        Index("uq_repositories_github_repo_id", "github_repo_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(255), unique=True)  # "owner/name"
    # GitHub's numeric repository id (``repository.id`` in webhooks): stable across renames and
    # transfers, unlike ``full_name``. Set by auto-registration, backfilled from any signed delivery.
    github_repo_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    trigger_label: Mapped[str] = mapped_column(String(100), default="agent")
    default_branch: Mapped[str] = mapped_column(String(255), default="main")
    # Set from ``ODIN_DEFAULT_MAX_FIX_ITERATIONS`` by the code that creates repositories (``POST
    # /api/repositories`` and webhook auto-registration), so this ORM default never decides a real
    # repository's limit; it only fills rows built directly (tests). Python-side only: no server
    # default, no migration. The same holds for ``trigger_label`` (ODIN_DEFAULT_TRIGGER_LABEL).
    max_fix_iterations: Mapped[int] = mapped_column(Integer, default=3)
    # Operator override of the repository's checks, e.g. {"lint": "ruff check .", "test": "pytest"}.
    # Empty = the default branch's ``.odin/checks.toml`` ``[checks]`` (decision 31).
    checks: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # GitHub App installation covering this repo, learned from webhook payloads (ADR-0010).
    installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Per-task budget in US dollars (ADR-0016). None = ODIN_TASK_BUDGET_USD.
    budget_usd: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


_INACTIVE_SQL = "state NOT IN ({})".format(", ".join(f"'{s.value}'" for s in sorted(INACTIVE_STATES)))


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        # At most one *active* task per issue — the backstop against duplicate webhook deliveries.
        Index(
            "uq_tasks_active_issue",
            "repository_id",
            "issue_number",
            unique=True,
            postgresql_where=text(_INACTIVE_SQL),
            sqlite_where=text(_INACTIVE_SQL),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    repository_id: Mapped[int] = mapped_column(ForeignKey("repositories.id"))
    issue_number: Mapped[int] = mapped_column(Integer)
    issue_title: Mapped[str] = mapped_column(String(1024), default="")
    issue_url: Mapped[str] = mapped_column(String(1024), default="")
    state: Mapped[TaskState] = mapped_column(_state_enum(), default=TaskState.RECEIVED)

    validated_requirements: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    implementation_plan: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    branch_name: Mapped[str | None] = mapped_column(String(255), default=None)
    head_sha: Mapped[str | None] = mapped_column(String(64), default=None)
    fix_iterations: Mapped[int] = mapped_column(Integer, default=0)
    # Bumped every time context is (re)validated. Approvals are bound to it (ADR-0006).
    requirements_version: Mapped[int] = mapped_column(Integer, default=0)
    # Bumped on every trusted issue edit / reply, so an in-flight evaluation of stale context
    # fails its commit on the version check and is re-run.
    context_revision: Mapped[int] = mapped_column(Integer, default=0)

    # Clarification reminders (ADR-0008). Only meaningful while WAITING_FOR_CONTEXT.
    last_prompted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    reminders_sent: Mapped[int] = mapped_column(Integer, default=0)
    next_reminder_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None, index=True)
    pr_number: Mapped[int | None] = mapped_column(Integer, default=None)
    pr_url: Mapped[str | None] = mapped_column(String(1024), default=None)

    # Worker lease and retry bookkeeping (ADR-0012). The lease columns are written ONLY with Core
    # UPDATEs (odin.worker.leases), never through the ORM, so renewing a lease never bumps
    # ``version`` and never makes a concurrent webhook commit fail.
    lease_owner: Mapped[str | None] = mapped_column(String(255), default=None)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Consecutive failed attempts of the current step; earliest next claim (backoff); last failure.
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    last_error: Mapped[str | None] = mapped_column(String(500), default=None)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Optimistic locking: concurrent writers to the same task raise StaleDataError instead of
    # silently clobbering each other's state transitions.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    __mapper_args__ = {"version_id_col": version}

    repository: Mapped[Repository] = relationship(lazy="joined")
    transitions: Mapped[list["TaskTransition"]] = relationship(
        back_populates="task", order_by="TaskTransition.id", lazy="selectin"
    )


# Worker claim query (ADR-0012): active tasks only, in the claim order ``not_before NULLS FIRST, id``.
# Postgres btree defaults to NULLS LAST, so it needs the explicit ordering to use the index for the
# ORDER BY ... LIMIT 1. SQLite rejects NULLS FIRST in an index but already sorts NULLs first, so it
# gets the plain column. Same name and predicate on both; each dialect creates only its own.
# ``info["dialect"]`` lets migrations/env.py show autogenerate only the current dialect's index
# (Alembic ignores ``ddl_if``).
Index(
    "ix_tasks_claim",
    Task.not_before.asc().nulls_first(),
    Task.id,
    postgresql_where=text(_INACTIVE_SQL),
    info={"dialect": "postgresql"},
).ddl_if(dialect="postgresql")
Index(
    "ix_tasks_claim",
    Task.not_before,
    Task.id,
    sqlite_where=text(_INACTIVE_SQL),
    info={"dialect": "sqlite"},
).ddl_if(dialect="sqlite")


class TaskTransition(Base):
    """Every state change, with timestamp and reason (spec §10)."""

    __tablename__ = "task_transitions"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    from_state: Mapped[TaskState | None] = mapped_column(_state_enum(), nullable=True)
    to_state: Mapped[TaskState] = mapped_column(_state_enum())
    reason: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(100), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    task: Mapped[Task] = relationship(back_populates="transitions")


class TaskEvent(Base):
    """Append-only audit log of everything agents and Odin did (spec §11, §13)."""

    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    kind: Mapped[str] = mapped_column(String(100))  # e.g. "context.verdict", "qa.run", "agent.usage"
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookDelivery(Base):
    """Seen GitHub delivery IDs. Insert-first dedup makes webhook handling idempotent (spec §12)."""

    __tablename__ = "webhook_deliveries"

    delivery_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event: Mapped[str] = mapped_column(String(64))
    action: Mapped[str | None] = mapped_column(String(64), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Clarification(Base):
    """Every comment Odin posted while gathering context.

    kind: "question" (new or changed questions), "still_waiting" (a reply did not answer the
    open questions), "reminder" (no reply yet, scheduled nudge), "unsupported" (Odin won't work on
    the issue), "not_agent_ready" (the repo has no agent guide, ADR-0015) and "budget_exhausted"
    (the task's budget is used up, ADR-0016); the last three are history only, never read by the
    clarification or reminder logic.
    """

    __tablename__ = "clarifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="question")
    github_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    body: Mapped[str] = mapped_column(Text)
    # Hash of the normalized question list ("question" rows only). Detects repeated questions.
    questions_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Approval(Base):
    """A QA or review verdict bound to an exact commit SHA (spec §8)."""

    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    kind: Mapped[ApprovalKind] = mapped_column(SAEnum(ApprovalKind, native_enum=False, length=16))
    commit_sha: Mapped[str] = mapped_column(String(64))
    approved: Mapped[bool] = mapped_column(Boolean)
    iteration: Mapped[int] = mapped_column(Integer, default=0)
    requirements_version: Mapped[int] = mapped_column(Integer)
    # QA: checks executed, outputs, gaps. Review: summary.
    report: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Finding(Base):
    """A structured QA/review finding (spec §7 "Review output"; protocol of decision 24, ADR-0018).

    One row per finding per round (``approval_id``). ``key`` is the agent's finding id, stable across
    rounds; ``status`` (blocking rows): open -> resolved (on ``resolved_in_sha``) or reraised (a later
    round's row carries it on); non-blocking rows are ``info`` (``services.findings``)."""

    __tablename__ = "findings"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    approval_id: Mapped[int] = mapped_column(ForeignKey("approvals.id"), index=True)
    key: Mapped[str] = mapped_column(String(64), default="", server_default="")
    severity: Mapped[str] = mapped_column(String(32))
    category: Mapped[str] = mapped_column(String(64), default="", server_default="")
    file: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The one-line summary.
    description: Mapped[str] = mapped_column(Text)
    evidence: Mapped[str] = mapped_column(Text, default="", server_default="")
    requirement_ref: Mapped[str] = mapped_column(Text, default="", server_default="")
    # The agent's reasoning.
    rationale: Mapped[str] = mapped_column(Text, default="")
    suggestion: Mapped[str] = mapped_column(Text, default="")
    # Given when re-raising a finding the developer disputed.
    new_evidence: Mapped[str] = mapped_column(Text, default="", server_default="")
    blocking: Mapped[bool] = mapped_column(Boolean)
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    # The developer's answer: "fixed" / "disputed" and why.
    response_status: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    response: Mapped[str] = mapped_column(Text, default="", server_default="")
    resolved_in_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
