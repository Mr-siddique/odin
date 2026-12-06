"""The developer <-> QA <-> reviewer loop's rules and messages (chunks 7/8, product decisions 24-26,
ADR-0018, ADR-0019).

Pure: no I/O. Holds

- the check configuration: validation of a name -> command mapping and the resolution order
  (repository ``checks``, then the repository's checks file from its default branch, decision 31);
- the message-passing protocol between the agents (Pydantic models): a ``Finding``, the QA
  ``QAReport``, the reviewer's ``ReviewReport`` (same schema, ids start with ``review-``) and the
  developer's ``DeveloperResponses``. Both files are written by an agent inside
  the sandbox, so they are untrusted: strict schemas, size caps, ids unique, every string stripped of
  control/format characters (newlines kept where they carry output) and of anything that looks like
  a secret;
- ``judge``: Odin's verdict from the QA report, Odin's own check runs and the per-finding history
  (a finding the developer disputed may be re-raised only with new evidence);
- the comment templates (operator configuration, filled only with Odin-produced values).
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from odin.domain.developer import check_template
from odin.redaction import redact_secrets

# -- check configuration ---------------------------------------------------------------------------

MAX_CHECKS = 20
MAX_COMMAND_CHARS = 4000
CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# The name under which a failed install command is reported (reserved: no configured check may use it,
# so the two never share a finding id).
INSTALL_CHECK = "install"


def validate_checks(checks: Mapping[str, Any]) -> dict[str, str]:
    """A name -> shell command mapping (operator configuration): at most ``MAX_CHECKS`` entries,
    names ``CHECK_NAME_RE``, commands non-empty strings without NUL of at most ``MAX_COMMAND_CHARS``
    (stripped). Raises ``ValueError``."""
    if not isinstance(checks, Mapping):
        raise ValueError("checks must be an object of name -> command")
    if len(checks) > MAX_CHECKS:
        raise ValueError(f"at most {MAX_CHECKS} checks")
    out: dict[str, str] = {}
    for name, command in checks.items():
        if not isinstance(name, str) or not CHECK_NAME_RE.fullmatch(name):
            raise ValueError("check names are 1-64 letters, digits, '.', '_' or '-' (starting with a letter or digit)")
        if name == INSTALL_CHECK:
            raise ValueError(f"the check name {INSTALL_CHECK!r} is reserved for Odin's install step")
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise ValueError(f"check {name}: the command must be a non-empty string without NUL")
        if len(command) > MAX_COMMAND_CHARS:
            raise ValueError(f"check {name}: the command is longer than {MAX_COMMAND_CHARS} characters")
        out[name] = command.strip()
    return out


def resolve_checks(repository_checks: Mapping[str, Any] | None, file_checks: Mapping[str, str]) -> dict[str, str]:
    """Decision 31 (replaces decision 25's fallback chain): the operator's per-repository ``checks``
    if non-empty, else the ``[checks]`` of the repository's checks file read from its default branch
    (``domain.repo_env``). Raises ``ValueError`` for an invalid stored repository value (the caller
    refuses to approve: no checks, never the file instead)."""
    repo = validate_checks(repository_checks or {})
    return repo or dict(file_checks)


# -- untrusted strings -----------------------------------------------------------------------------

_KEEP = frozenset("\n\t")
_DROP_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cs"})


def clean_text(text: str) -> str:
    """Agent- or sandbox-written text kept for storage and for another agent's prompt: control,
    format, private-use and separator characters removed except newline and tab; secrets redacted."""
    kept = "".join(ch for ch in text if ch in _KEEP or unicodedata.category(ch) not in _DROP_CATEGORIES)
    return redact_secrets(kept).strip()


def clean_line(text: str) -> str:
    """``clean_text`` on one line (newlines and tabs become spaces)."""
    return " ".join(clean_text(text).split())


def tail(text: str, limit: int) -> str:
    """The last ``limit`` characters of ``clean_text(text)`` (check output: the end says why)."""
    text = clean_text(text)
    return text if len(text) <= limit else "…" + text[-(limit - 1) :]


# Odin's own validation messages (R3): the only ``value_error`` texts a validation summary may repeat
# (to the repair call and in events). Never agent text.
MSG_EMPTY = "must not be empty"
MSG_IDS_UNIQUE = "finding ids must be unique"
MSG_ODIN_IDS = "finding ids starting with 'odin-' are Odin's own"
MSG_REVIEW_IDS = "finding ids starting with 'review-' are the reviewer's"
MSG_ID_PREFIX = "finding ids must start with 'review-'"
MSG_APPROVE_WITH_BLOCKING = "decision approve with a blocking finding"
MSG_CHANGES_WITHOUT_BLOCKING = "decision changes_requested needs at least one blocking finding"
MSG_ANSWER_ONCE = "each finding is answered once"
ODIN_MESSAGES = frozenset({MSG_EMPTY, MSG_IDS_UNIQUE, MSG_ODIN_IDS, MSG_REVIEW_IDS, MSG_ID_PREFIX,
                           MSG_APPROVE_WITH_BLOCKING, MSG_CHANGES_WITHOUT_BLOCKING, MSG_ANSWER_ONCE})  # fmt: skip


def _required(value: str) -> str:
    if not value:
        raise ValueError(MSG_EMPTY)
    return value


Text = Annotated[str, AfterValidator(clean_text)]
Line = Annotated[str, AfterValidator(clean_line)]
RequiredText = Annotated[str, AfterValidator(clean_text), AfterValidator(_required)]
RequiredLine = Annotated[str, AfterValidator(clean_line), AfterValidator(_required)]

FINDING_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
# Ids Odin gives its own findings (failing checks); no agent may use them.
ODIN_ID_PREFIX = "odin-"
# Every reviewer finding id starts with this, and no QA finding id does (ADR-0019): the two agents'
# ids never collide, so the developer's answers and the dispute rule stay per finding and per source.
REVIEW_ID_PREFIX = "review-"
SHA_PATTERN = r"^[0-9a-f]{40}([0-9a-f]{24})?$"

MAX_FINDINGS = 50
MAX_ITEM_TEXT = 4000

FindingId = Annotated[str, Field(pattern=FINDING_ID_PATTERN)]
Severity = Literal["blocking", "non_blocking"]


_INT_TEXT_RE = re.compile(r"^-?[0-9]{1,9}$")
_BOOL_TEXT = {"true": True, "false": False}


def _base_type(annotation: Any) -> Any:
    """``str``/``int``/``bool`` for a plain or optional annotation of that type, else None."""
    if annotation in (str, int, bool):
        return annotation
    args = [a for a in get_args(annotation) if a is not type(None)]
    return args[0] if len(args) == 1 and args[0] in (str, int, bool) else None


def tolerate(model: type[BaseModel], data: Any) -> Any:
    """Harmless deviations in an agent's message, normalised before strict validation (decision 33,
    ADR-0023). Pure; anything else is left for the schema to refuse.

    - ``null`` for an optional field with a non-null default (optional text ``""``, lists) means
      "not given": the default applies. ``null`` for a nullable field (``file``, ``line``) stays
      None. Required fields are never filled in: ``null`` or empty stays an error.
    - Unknown keys are passed through unchanged, so the schema refuses them (``extra="forbid"``).
    - An optional free-text field given a number gets its decimal text; an integer field given a
      string of digits (``"line": "12"``, as the prompt's placeholder reads) gets the number; a
      boolean field given ``"true"``/``"false"`` gets the boolean. Enums (verdict, severity, status)
      are never coerced: an unreadable verdict is never turned into anything."""
    if not isinstance(data, dict):
        return data
    out: dict[str, Any] = {}
    for key, value in data.items():
        field = model.model_fields.get(key) if isinstance(key, str) else None
        if field is None:
            out[key] = value  # unknown: left for ``extra="forbid"`` to refuse
            continue
        optional = not field.is_required()
        if value is None:
            if optional and (field.default_factory is not None or field.default is not None):
                continue
            out[key] = value
            continue
        kind = _base_type(field.annotation)
        if kind is str and optional and type(value) in (int, float):
            value = str(value)
        elif kind is int and isinstance(value, str) and _INT_TEXT_RE.fullmatch(value.strip()):
            value = int(value.strip())
        elif kind is bool and isinstance(value, str) and value.strip().lower() in _BOOL_TEXT:
            value = _BOOL_TEXT[value.strip().lower()]
        out[key] = value
    return out


class _Strict(BaseModel):
    """An agent-written message (decision 33, ADR-0023): strict types, but harmless deviations are
    normalised before validation (``tolerate``) instead of failing the whole report. Unknown keys
    are still refused (a misspelled verdict key must never leave a permissive one in charge); the
    report repair round fixes them."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _tolerate(cls, data: Any) -> Any:
        return tolerate(cls, data)


class Finding(_Strict):
    """One QA finding (decision 24): what is wrong, the evidence, the requirement and the reasoning."""

    id: FindingId = Field(description="Short stable id; reuse it to re-raise an earlier finding")
    severity: Severity
    category: RequiredLine = Field(max_length=64, description="e.g. test_failure, missing_scenario, requirement")
    summary: RequiredLine = Field(max_length=200, description="One line: what is wrong")
    file: Line | None = Field(default=None, max_length=1024)
    line: int | None = Field(default=None, ge=1, le=10_000_000)
    evidence: RequiredText = Field(max_length=MAX_ITEM_TEXT, description="Failing output or file:line proof")
    requirement_ref: Text = Field(default="", max_length=1000, description="The requirement or criterion concerned")
    reasoning: RequiredText = Field(max_length=MAX_ITEM_TEXT)
    suggestion: Text = Field(default="", max_length=MAX_ITEM_TEXT)
    new_evidence: Text = Field(
        default="",
        max_length=MAX_ITEM_TEXT,
        description="Required when re-raising a finding the developer disputed: what is new since then",
    )


class CheckResult(_Strict):
    """A check as the QA agent reports running it (its claim; Odin runs the checks itself too)."""

    name: RequiredLine = Field(max_length=100)
    command: Text = Field(default="", max_length=MAX_COMMAND_CHARS)
    exit_code: int | None = Field(default=None, ge=-1024, le=1024)
    passed: bool
    output_tail: Text = Field(default="", max_length=8000)


class QAReport(_Strict):
    """The QA agent's report (decision 24), written to ``.git/odin/qa-report.json``."""

    # The prefix every finding id of this report must have (None: any id but the reserved ones).
    ID_PREFIX: ClassVar[str | None] = None

    commit_sha: str = Field(pattern=SHA_PATTERN, description="The commit tested (Odin gives it in the prompt)")
    checks: list[CheckResult] = Field(default_factory=list, max_length=2 * MAX_CHECKS)
    decision: Literal["approve", "changes_requested"]
    findings: list[Finding] = Field(default_factory=list, max_length=MAX_FINDINGS)
    gaps: list[Annotated[Text, Field(max_length=1000)]] = Field(default_factory=list, max_length=20)
    environment_problems: list[Annotated[Text, Field(max_length=1000)]] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _consistent(self) -> "QAReport":
        ids = [f.id for f in self.findings]
        if len(ids) != len(set(ids)):
            raise ValueError(MSG_IDS_UNIQUE)
        if any(i.startswith(ODIN_ID_PREFIX) for i in ids):
            raise ValueError(MSG_ODIN_IDS)
        if self.ID_PREFIX is None and any(i.startswith(REVIEW_ID_PREFIX) for i in ids):
            raise ValueError(MSG_REVIEW_IDS)
        if self.ID_PREFIX is not None and any(not i.startswith(self.ID_PREFIX) for i in ids):
            raise ValueError(MSG_ID_PREFIX)
        blocking = any(f.severity == "blocking" for f in self.findings)
        if self.decision == "approve" and blocking:
            raise ValueError(MSG_APPROVE_WITH_BLOCKING)
        if self.decision == "changes_requested" and not blocking:
            raise ValueError(MSG_CHANGES_WITHOUT_BLOCKING)
        return self


class ReviewReport(QAReport):
    """The senior reviewer's report (chunk 8, ADR-0019), written to ``.git/odin/review-report.json``:
    the QA schema (findings with severity, file:line evidence, requirement, reasoning, suggestion,
    blocking or not: spec §7), every finding id starting with ``review-``."""

    ID_PREFIX: ClassVar[str | None] = REVIEW_ID_PREFIX

    @model_validator(mode="before")
    @classmethod
    def _prefixed(cls, data: Any) -> Any:
        """A finding id without the prefix gets it (ADR-0019; a forgotten prefix is not worth a
        BLOCKED run), before the checks: uniqueness is checked on the prefixed ids, and ``odin-`` ids
        stay refused. Anything malformed is left for the schema to refuse."""
        if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
            return data
        findings = []
        for f in data["findings"]:
            key = f.get("id") if isinstance(f, dict) else None
            if isinstance(key, str) and not key.startswith((REVIEW_ID_PREFIX, ODIN_ID_PREFIX)):
                f = {**f, "id": REVIEW_ID_PREFIX + key}
            findings.append(f)
        return {**data, "findings": findings}


class FindingResponse(_Strict):
    """The developer's answer to one open finding (decision 24)."""

    finding_id: FindingId
    status: Literal["fixed", "disputed"]
    explanation: RequiredText = Field(max_length=MAX_ITEM_TEXT)


class DeveloperResponses(_Strict):
    """The developer's answers, written to ``.git/odin/responses.json`` in a fix run."""

    responses: list[FindingResponse] = Field(max_length=2 * MAX_FINDINGS)

    @model_validator(mode="after")
    def _unique(self) -> "DeveloperResponses":
        ids = [r.finding_id for r in self.responses]
        if len(ids) != len(set(ids)):
            raise ValueError(MSG_ANSWER_ONCE)
        return self


class InvalidAgentFile(ValueError):
    """An agent's file failed Odin's checks. ``reason`` is Odin's short, safe description."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _schema_fields(*models: type[BaseModel]) -> frozenset[str]:
    return frozenset(name for m in models for name in m.model_fields)


# Field names Odin's schemas define: the only strings of an error path that may appear in a reason.
_KNOWN_FIELDS = _schema_fields(Finding, CheckResult, QAReport, ReviewReport, FindingResponse, DeveloperResponses)
_ERROR_TYPE_RE = re.compile(r"^[a-z_]{1,40}$")


def _validation_summary(exc: ValidationError) -> str:
    """Odin's own words only (QA-7 F4): each error's path made of schema field names and list
    indexes (any other path element, e.g. an unknown key the agent wrote, becomes ``<other>``) and
    pydantic's error type. No input value and no agent-chosen key."""
    parts = []
    for e in exc.errors()[:5]:
        loc = ".".join(
            str(x) if isinstance(x, int) or x in _KNOWN_FIELDS else "<other>" for x in e["loc"]
        )  # fmt: skip
        kind = e["type"] if _ERROR_TYPE_RE.fullmatch(e["type"]) else "invalid"
        if kind == "value_error":
            # R3: only Odin's own messages (``ODIN_MESSAGES``) are repeated, never agent text.
            error = (e.get("ctx") or {}).get("error")
            message = str(error) if error is not None else ""
            if message in ODIN_MESSAGES:
                kind = f"{kind} ({message})"
        parts.append(f"{loc or '<root>'}: {kind}")
    return "; ".join(parts)[:700]


_FENCE_RE = re.compile(rb"^\s*```[A-Za-z0-9_-]*[ \t]*\r?\n(.*?)\r?\n\s*```\s*$", re.DOTALL)


def _unwrap(raw: bytes) -> bytes:
    """Decision 33: a UTF-8 byte-order mark and one Markdown code fence around the whole file (a
    common slip: the agent writes the JSON as it would show it in a reply) are removed."""
    raw = raw.removeprefix(b"\xef\xbb\xbf")
    fenced = _FENCE_RE.fullmatch(raw)
    return fenced.group(1) if fenced else raw


@dataclass(frozen=True)
class Floor:
    """What an agent's original report already asked for (R1): a repair may never be more permissive."""

    requested: bool
    blocking: int


def report_floor(raw: bytes) -> Floor | None:
    """The original report read without any schema (``json.loads`` after ``_unwrap``); None unless it
    is a JSON object. ``requested``: its decision is ``changes_requested`` or any finding is blocking;
    ``blocking``: how many findings are blocking."""
    try:
        data = json.loads(_unwrap(raw))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    findings = data.get("findings")
    items = findings if isinstance(findings, list) else []
    blocking = sum(1 for f in items if isinstance(f, dict) and f.get("severity") == "blocking")
    return Floor(requested=data.get("decision") == "changes_requested" or blocking > 0, blocking=blocking)


def floor_violation(report: QAReport, floor: Floor | None, *, resumed: bool) -> str | None:
    """Odin's reason why a repaired ``report`` is refused (R1), else None. Against the ORIGINAL
    report's floor: a report that asked for changes stays ``changes_requested`` with at least as many
    blocking findings; with no readable original, a fresh (not resumed) repair may only request
    changes."""
    blocking = sum(1 for f in report.findings if f.severity == "blocking")
    if floor is not None and floor.requested:
        if report.decision != "changes_requested" or blocking < floor.blocking:
            return (
                "a repaired report may not be more permissive than the original: decision changes_requested "
                f"with at least {max(floor.blocking, 1)} blocking findings"
            )
    if floor is None and not resumed and report.decision == "approve":
        return MSG_FRESH_ONLY_CHANGES
    return None


MSG_FRESH_ONLY_CHANGES = "a report written from scratch by a repair call may only request changes"


def parse_report(raw: bytes, *, max_bytes: int, tested_sha: str, model: type[QAReport] = QAReport) -> QAReport:
    """An agent's report (``model``: ``QAReport`` or ``ReviewReport``), validated;
    ``InvalidAgentFile`` otherwise (too large, not UTF-8 JSON, schema, or a report about another
    commit)."""
    if len(raw) > max_bytes:
        raise InvalidAgentFile(f"report larger than {max_bytes} bytes")
    try:
        report = model.model_validate_json(_unwrap(raw))
    except ValidationError as exc:
        raise InvalidAgentFile(f"report does not match the schema ({_validation_summary(exc)})") from None
    if report.commit_sha != tested_sha:
        raise InvalidAgentFile("report is about another commit than the one Odin tested")
    return report


def parse_responses(raw: bytes, *, max_bytes: int, open_ids: Iterable[str]) -> DeveloperResponses:
    """The developer's answers, validated: exactly one answer per open finding, no others."""
    if len(raw) > max_bytes:
        raise InvalidAgentFile(f"responses larger than {max_bytes} bytes")
    try:
        parsed = DeveloperResponses.model_validate_json(_unwrap(raw))
    except ValidationError as exc:
        raise InvalidAgentFile(f"responses do not match the schema ({_validation_summary(exc)})") from None
    expected = set(open_ids)
    got = {r.finding_id for r in parsed.responses}
    if got != expected:
        missing, unknown = len(expected - got), len(got - expected)
        raise InvalidAgentFile(
            f"responses must answer exactly the open findings ({missing} missing, {unknown} unknown)"
        )
    return parsed


# -- Odin's own checks and the verdict -------------------------------------------------------------


@dataclass(frozen=True)
class CheckRun:
    """One check as Odin ran it in the sandbox (zero tokens, decision 25)."""

    name: str
    command: str
    exit_code: int | None
    timed_out: bool
    output_tail: str

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "command": self.command, "exit_code": self.exit_code,
                "timed_out": self.timed_out, "passed": self.passed, "output_tail": self.output_tail}  # fmt: skip

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CheckRun":
        code = data["exit_code"]
        if not (code is None or (isinstance(code, int) and not isinstance(code, bool))):
            raise ValueError("exit_code")
        name, command, out, timed_out = data["name"], data["command"], data["output_tail"], data["timed_out"]
        if not all(isinstance(v, str) for v in (name, command, out)) or not isinstance(timed_out, bool):
            raise ValueError("check run")
        return cls(name, command, code, timed_out, out)


CHECK_ID_PREFIX = f"{ODIN_ID_PREFIX}check-"
_MAX_ID = 64  # FINDING_ID_PATTERN and ``Finding.key``


def check_finding_id(name: str) -> str:
    """A unique, stable finding id per check name (QA-7 F5): the name itself when it fits, else a
    prefix of it plus a hash of the whole name. Names are ``CHECK_NAME_RE`` (``INSTALL_CHECK`` is
    reserved), so distinct names give distinct ids."""
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", name) or "check"
    # Direct ids are at most 63 characters, hashed ones exactly 64: the two forms never meet.
    if slug == name and len(CHECK_ID_PREFIX) + len(name) < _MAX_ID:
        return CHECK_ID_PREFIX + name
    digest = hashlib.sha256(name.encode()).hexdigest()[:10]
    return f"{CHECK_ID_PREFIX}{slug[: _MAX_ID - len(CHECK_ID_PREFIX) - 11]}-{digest}"


def check_finding(run: CheckRun) -> Finding:
    """A failing check as a blocking finding back to the developer (decision 25: a PR never rests on
    an agent's claim alone). Odin's own id prefix; evidence capped like a QA finding's."""
    why = "timed out" if run.timed_out else f"exited with code {run.exit_code}"
    head = f"$ {run.command[:500]}\n"
    output = run.output_tail or "(no output)"
    room = MAX_ITEM_TEXT - len(head)
    if len(output) > room:
        output = "…" + output[-(room - 1) :]
    return Finding.model_construct(
        id=check_finding_id(run.name),
        severity="blocking",
        category="check_failure",
        summary=f"Odin's check {run.name!r} {why}",
        file=None,
        line=None,
        evidence=head + output,
        requirement_ref="",
        reasoning="Odin ran this configured check on the commit QA tested and it failed. Every check must pass "
        "before QA approval.",
        suggestion="",
        new_evidence="",
    )


@dataclass(frozen=True)
class PriorFinding:
    """An earlier finding as the next agent sees it (``services.findings``): an open one (raised by
    the latest QA or review round), or (for QA and the reviewer) one whose dispute by the developer
    stood."""

    key: str
    severity: str
    category: str
    summary: str
    file: str | None
    line: int | None
    evidence: str
    requirement_ref: str
    reasoning: str
    suggestion: str
    # The developer's answer, if any (``fixed`` / ``disputed``).
    response_status: str | None = None
    response: str = ""
    # ``open``, or ``dispute_stood`` (QA-7 F3: QA reads the reasoning before challenging again).
    state: str = "open"
    # Who raised it: ``qa`` or ``review`` (ADR-0019).
    source: str = "qa"

    def for_prompt(self, *, with_response: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.key, "source": self.source, "severity": self.severity, "category": self.category,
            "summary": self.summary,
            "file": self.file, "line": self.line, "evidence": self.evidence,
            "requirement_ref": self.requirement_ref, "reasoning": self.reasoning, "suggestion": self.suggestion,
        }  # fmt: skip
        if with_response:
            out["state"] = self.state
            out["developer_response"] = {"status": self.response_status or "no_answer", "explanation": self.response}
        return out


@dataclass(frozen=True)
class KeyHistory:
    """What happened to one finding id across rounds: whether the developer's latest answer to it
    disputed it (a later non-blocking mention or an unanswered round does not undo a dispute), and
    every piece of evidence QA gave for it so far."""

    disputed: bool
    evidence: tuple[str, ...] = ()


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


@dataclass(frozen=True)
class Rejected:
    id: str
    reason: str


@dataclass(frozen=True)
class Verdict:
    approved: bool
    # Checks failed, QA raised no blocking finding and blames the environment (spec §6): no code
    # change can fix it, so it is not sent back to the developer.
    environment: bool
    blocking: tuple[Finding, ...]
    non_blocking: tuple[Finding, ...]
    rejected: tuple[Rejected, ...] = ()
    failed_checks: tuple[str, ...] = ()


DISPUTED_WITHOUT_NEW_EVIDENCE = "re-raised a finding the developer disputed without new evidence"


def judge(report: QAReport, odin_checks: Sequence[CheckRun], history: Mapping[str, KeyHistory]) -> Verdict:
    """Odin's verdict for one QA round.

    - A blocking finding re-raising an id the developer disputed needs ``new_evidence`` that is not
      empty and not evidence QA already gave for that id; otherwise it is dropped (``rejected``)
      and the dispute stands.
    - Every check Odin ran must pass: a failing one is a blocking finding (``check_finding``).
    - Approved = no blocking finding left and every check passed (QA's own ``decision`` is
      consistent by schema).
    - Environment: checks failed, QA raised no (accepted) blocking finding and reported
      environment problems."""
    rejected: list[Rejected] = []
    blocking: list[Finding] = []
    non_blocking: list[Finding] = []
    for f in report.findings:
        if f.severity != "blocking":
            non_blocking.append(f)
            continue
        past = history.get(f.id)
        if past is not None and past.disputed:
            new = _norm(f.new_evidence)
            if not new or new in {_norm(e) for e in past.evidence}:
                rejected.append(Rejected(f.id, DISPUTED_WITHOUT_NEW_EVIDENCE))
                continue
        blocking.append(f)
    failed = [c for c in odin_checks if not c.passed]
    environment = bool(failed) and not blocking and bool(report.environment_problems)
    if failed and not environment:
        blocking.extend(check_finding(c) for c in failed)
    return Verdict(
        approved=not blocking and not failed,
        environment=environment,
        blocking=tuple(blocking),
        non_blocking=tuple(non_blocking),
        rejected=tuple(rejected),
        failed_checks=tuple(c.name for c in failed),
    )


# -- comments ----------------------------------------------------------------------------------------

ROUND_LIMIT_PLACEHOLDERS = frozenset({"rounds", "findings", "progress", "label"})
NO_CHECKS_PLACEHOLDERS = frozenset({"label"})
ENVIRONMENT_PLACEHOLDERS = frozenset({"checks", "label"})

DEFAULT_ROUND_LIMIT_COMMENT = (
    "Odin's QA and review agents still found blocking problems after {rounds}, this repository's limit, so Odin "
    "stopped. Open findings:\n\n{findings}\n\n{progress} No pull request was opened. A maintainer can look at "
    "the branch, raise the repository's fix-round limit if needed, then remove and re-add the {label} label "
    "to continue."
)
DEFAULT_NO_CHECKS_COMMENT = (
    "Odin can't check this change: the check commands configured for this repository by Odin's operator are "
    "invalid, and Odin's QA never approves without running checks. An operator can fix or clear the "
    "repository's checks (then the repository's own checks file applies); then a maintainer can remove and "
    "re-add the {label} label to continue."
)
DEFAULT_ENVIRONMENT_COMMENT = (
    "Odin's checks failed in its sandbox ({checks}), and its QA agent found the cause in the environment "
    "rather than in the code, so the change was not sent back to the developer. A maintainer can fix the "
    "repository's sandbox files on the default branch (its Dockerfile, install and check commands), then "
    "remove and re-add the {label} label to continue."
)


def rounds_text(rounds: int) -> str:
    return f"{rounds} fix round{'s' if rounds != 1 else ''}"


def render_round_limit(template: str, *, rounds: int, findings: str, progress: str, label: str) -> str:
    """``findings``, ``progress`` and ``label`` must already be safe (Odin-rendered)."""
    return check_template(template, ROUND_LIMIT_PLACEHOLDERS, "round-limit comment").format(
        rounds=rounds_text(rounds), findings=findings, progress=progress, label=label
    )


def render_no_checks(template: str, *, label: str) -> str:
    return check_template(template, NO_CHECKS_PLACEHOLDERS, "no-checks comment").format(label=label)


def render_environment(template: str, *, checks: str, label: str) -> str:
    """``checks``: the failing check names, already code spans."""
    return check_template(template, ENVIRONMENT_PLACEHOLDERS, "environment comment").format(checks=checks, label=label)
