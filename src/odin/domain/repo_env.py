"""The repository-declared sandbox (product decision 31, ADR-0021). Pure: no I/O.

A target repository describes its own sandbox on its **default branch**:

- ``.odin/Dockerfile``: the environment. Odin builds it with only the ``.odin/`` directory as the
  build context and runs every command of a task in a container of that image;
- ``.odin/checks.toml``: ``install = "<command>"`` (optional) and a ``[checks]`` table of
  name -> command (at least one): what Odin and its agents run to check a change (no app runs).

The directory and file names are settings (``ODIN_REPO_ENV_DIR`` / ``_DOCKERFILE`` /
``_CHECKS_FILE``). This module parses ``checks.toml`` strictly, turns what was found into the
problems a refusal comment lists, and holds the comment templates (operator configuration, filled
only with Odin-produced values: paths and the label as code spans, Odin's own phrases).
"""

import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from odin.domain.developer import check_template
from odin.domain.qa import MAX_COMMAND_CHARS, validate_checks

# The only top-level keys of ``checks.toml``.
CHECKS_FILE_KEYS = frozenset({"install", "checks"})
INSTALL_KEY = "install"
CHECKS_TABLE = "checks"
_TOML_POSITION = re.compile(r"\(at (line \d+, column \d+|end of document)\)")


class InvalidChecksFile(ValueError):
    """``checks.toml`` was refused. The message is Odin's own phrase (never file content beyond
    check names that passed ``CHECK_NAME_RE``), safe to show in a public comment."""


@dataclass(frozen=True)
class RepoChecks:
    """A parsed ``checks.toml``: the install command (None = none) and the checks, in file order."""

    install: str | None
    checks: dict[str, str]


def parse_checks_file(data: bytes, *, max_bytes: int) -> RepoChecks:
    """Parse ``checks.toml`` (stdlib ``tomllib``) strictly: at most ``max_bytes``, UTF-8, valid TOML,
    only ``install`` (a string, may be empty or absent) and a non-empty ``[checks]`` table whose
    entries pass ``domain.qa.validate_checks`` (names, string commands, ``install`` reserved, at most
    ``MAX_CHECKS``). Raises ``InvalidChecksFile``."""
    if len(data) > max_bytes:
        raise InvalidChecksFile(f"it is larger than {max_bytes} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidChecksFile("it is not UTF-8 text") from None
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        # Only the position: tomllib's messages can quote keys from the file.
        where = _TOML_POSITION.search(str(exc))
        raise InvalidChecksFile("it is not valid TOML" + (f" ({where[1]})" if where else "")) from None
    if set(doc) - CHECKS_FILE_KEYS:
        raise InvalidChecksFile(f"only {INSTALL_KEY!r} and a [{CHECKS_TABLE}] table are allowed at the top level")
    install = doc.get(INSTALL_KEY, "")
    if not isinstance(install, str):
        raise InvalidChecksFile(f"{INSTALL_KEY!r} must be a string (a shell command)")
    if "\0" in install or len(install) > MAX_COMMAND_CHARS:
        raise InvalidChecksFile(f"{INSTALL_KEY!r} must be at most {MAX_COMMAND_CHARS} characters, without NUL")
    checks = doc.get(CHECKS_TABLE)
    if not isinstance(checks, dict) or not checks:
        raise InvalidChecksFile(f'it needs a [{CHECKS_TABLE}] table with at least one check (name = "command")')
    try:
        valid = validate_checks(checks)
    except ValueError as exc:
        raise InvalidChecksFile(str(exc)) from None
    return RepoChecks(install=install.strip() or None, checks=valid)


# -- what was found --------------------------------------------------------------------------------


class FoundFile(Protocol):
    """A regular file found on the default branch: its size and its content (None if it was too
    large to read)."""

    @property
    def size(self) -> int: ...

    @property
    def content(self) -> bytes | None: ...


@dataclass(frozen=True)
class EnvPaths:
    """The repository-relative paths of the build context and the two files (from settings, which
    refuse backticks in them: each is shown as a plain code span)."""

    env_dir: str
    dockerfile: str
    checks_file: str

    @classmethod
    def of(cls, env_dir: str, dockerfile: str, checks_file: str) -> "EnvPaths":
        return cls(env_dir, f"{env_dir}/{dockerfile}", f"{env_dir}/{checks_file}")

    @property
    def dockerfile_name(self) -> str:
        """The Dockerfile's path inside ``env_dir`` (a single name: the setting is a file name)."""
        return self.dockerfile.removeprefix(self.env_dir + "/")

    @property
    def checks_name(self) -> str:
        return self.checks_file.removeprefix(self.env_dir + "/")


def span(path: str) -> str:
    """A settings path (never a backtick) as an inline code span."""
    return f"`{path}`"


def environment_problems(
    dockerfile: FoundFile | None, checks_file: FoundFile | None, *, paths: EnvPaths, max_bytes: int
) -> tuple[list[str], RepoChecks | None]:
    """What is wrong with the two files (Odin's phrases, paths as code spans: ready for a comment)
    and the parsed checks when the checks file is fine. ``None`` = missing or not a regular file.
    Empty problems = ready."""
    problems: list[str] = []
    docker, checks = span(paths.dockerfile), span(paths.checks_file)
    if dockerfile is None:
        problems.append(f"{docker} is missing")
    elif dockerfile.size > max_bytes or dockerfile.content is None:
        problems.append(f"{docker} is larger than {max_bytes} bytes")
    elif not dockerfile.content.strip():
        problems.append(f"{docker} is empty")
    parsed: RepoChecks | None = None
    if checks_file is None:
        problems.append(f"{checks} is missing")
    elif checks_file.size > max_bytes or checks_file.content is None:
        problems.append(f"{checks} is larger than {max_bytes} bytes")
    else:
        try:
            parsed = parse_checks_file(checks_file.content, max_bytes=max_bytes)
        except InvalidChecksFile as exc:
            problems.append(f"{checks} is invalid: {exc}")
    return problems, parsed


# -- comments ----------------------------------------------------------------------------------------

REPO_ENV_PLACEHOLDERS = frozenset({"problems", "dockerfile", "checks_file", "env_dir", "label"})
BUILD_FAILED_PLACEHOLDERS = frozenset({"reason", "dockerfile", "label"})

DEFAULT_REPO_ENV_COMMENT = (
    "Odin can't work on this repository yet: its sandbox is not described on the default branch.\n\n"
    "{problems}\n\n"
    "Add to the default branch {dockerfile}, the environment Odin builds (only {env_dir} is the build "
    "context; the image needs `sh`, coreutils and `git` and must work as an arbitrary non-root user), and "
    "{checks_file}, the commands Odin runs. List only checks that run without starting the app (tests, lint, "
    "type checks, builds), never servers, emulators or browsers. For example:\n\n"
    "```dockerfile\nFROM python:3.12-slim\nRUN apt-get update && apt-get install -y --no-install-recommends git "
    "&& rm -rf /var/lib/apt/lists/*\nRUN pip install --no-cache-dir uv\n```\n\n"
    '```toml\ninstall = "uv sync"\n\n[checks]\ntests = "uv run pytest -q"\nlint = "uv run ruff check ."\n```\n\n'
    "A coding agent can write these files with Odin's `prompts/setup-target-repo.sh`. Then a maintainer "
    "can remove and re-add the {label} label to try again."
)
DEFAULT_BUILD_FAILED_COMMENT = (
    "Odin couldn't build this repository's sandbox from {dockerfile} on the default branch: {reason}. Nothing "
    "was run and no tokens were spent. A maintainer can fix the Dockerfile on the default branch (the build "
    "log's end is in Odin's task log), then remove and re-add the {label} label to try again."
)


def render_problems(problems: Sequence[str]) -> str:
    """``problems`` (already safe: Odin's phrases with paths as code spans) as a Markdown list."""
    return "\n".join(f"- {p}" for p in problems) or "- (none listed)"


def render_repo_env(
    template: str, *, problems: str, dockerfile: str, checks_file: str, env_dir: str, label: str
) -> str:
    """Every value must already be safe (code spans, Odin's phrases)."""
    return check_template(template, REPO_ENV_PLACEHOLDERS, "repository environment comment").format(
        problems=problems, dockerfile=dockerfile, checks_file=checks_file, env_dir=env_dir, label=label
    )


def render_build_failed(template: str, *, reason: str, dockerfile: str, label: str) -> str:
    """``reason``: Odin's fixed phrase; ``dockerfile`` and ``label``: code spans."""
    return check_template(template, BUILD_FAILED_PLACEHOLDERS, "sandbox build failed comment").format(
        reason=reason, dockerfile=dockerfile, label=label
    )
