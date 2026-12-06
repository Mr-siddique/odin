"""Agent role contracts.

Odin is deliberately provider- and harness-agnostic (spec §15 non-goals, §17.8). Each role is a
Protocol with structured inputs/outputs; concrete implementations (Claude Agent SDK, another
harness, a fake for tests) live in ``odin.agents.<impl>`` and are wired in at startup.

Roles stay separate (spec §17.4): the Reviewer gets read-only access and never writes code;
QA never trusts the Developer's own claim of success.
"""

from typing import Literal, Protocol

from pydantic import BaseModel, Field

from odin.github.client import IssueSnapshot

Severity = Literal["critical", "high", "medium", "low", "info"]


class ContextVerdict(BaseModel):
    sufficient: bool
    issue_type: Literal["bug", "feature", "refactor", "ui", "backend", "test", "maintenance", "unsupported"]
    missing: list[str] = Field(default_factory=list, description="What information is absent")
    conflicts: list[str] = Field(default_factory=list, description="Contradictory requirements found")
    questions: list[str] = Field(default_factory=list, description="Focused questions to post on GitHub")
    requirements: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    unsupported_reason: str = Field(
        default="",
        description=(
            "Only when issue_type is 'unsupported': one short plain sentence saying why Odin cannot "
            "work on the issue (e.g. 'it looks like a question rather than a code change'). Odin posts "
            "it publicly after sanitising. Empty otherwise."
        ),
    )
    previous_questions_still_open: bool = Field(
        default=False,
        description=(
            "True when Odin's latest clarification questions (odin_authored comments that ask questions; "
            "a 'can't work on this issue' notice asks nothing) are still "
            "unanswered and there is nothing new to ask; Odin then posts a short 'still waiting' note "
            "instead of re-asking. False when Odin has asked nothing yet or anything new must be asked."
        ),
    )


class FindingOut(BaseModel):
    severity: Severity
    file: str | None = None
    line: int | None = None
    description: str
    rationale: str = ""
    suggestion: str = ""
    blocking: bool


class ImplementationResult(BaseModel):
    branch: str
    commit_sha: str
    plan: list[str]
    changed_files: list[str]
    decisions: list[str] = Field(default_factory=list)
    blocker: str | None = Field(default=None, description="Set when implementation is unsafe to continue")


class QAReport(BaseModel):
    commit_sha: str
    checks_executed: list[str]
    passed: bool
    failures: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    infrastructure_failure: bool = Field(default=False, description="Env problem, not a code failure")
    findings: list[FindingOut] = Field(default_factory=list)


class ReviewReport(BaseModel):
    commit_sha: str
    approved: bool
    summary: str
    findings: list[FindingOut] = Field(default_factory=list)


class ContextValidator(Protocol):
    async def evaluate(self, issue: IssueSnapshot) -> ContextVerdict: ...


class Developer(Protocol):
    async def implement(
        self, issue: IssueSnapshot, verdict: ContextVerdict, workspace: str, resume_branch: str | None = None
    ) -> ImplementationResult:
        """Implement the validated requirements.

        ``resume_branch`` is set when the issue was edited mid-run (ADR-0006): continue from the
        existing branch, compare the new requirements with what is already implemented, and change
        only what the edit requires instead of starting over.
        """
        ...

    async def fix(self, findings: list[FindingOut], workspace: str) -> ImplementationResult:
        """Receives only the relevant findings, not the whole history (spec §8)."""
        ...


class QAAgent(Protocol):
    async def run(self, verdict: ContextVerdict, workspace: str, commit_sha: str) -> QAReport: ...


class Reviewer(Protocol):
    async def review(self, verdict: ContextVerdict, workspace: str, commit_sha: str) -> ReviewReport: ...
