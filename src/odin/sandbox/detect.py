"""Stack auto-detection for the sandbox (ADR-0014). Pure: no I/O, no Docker, no DB, no settings.

The caller passes the names of the entries at the cloned repository's root (listed on the host,
before any container has touched the tree), optionally the root ``package.json`` bytes, and a
``DetectionConfig`` built from ``Settings`` (``DetectionConfig.from_settings``). Names are only
compared against a fixed set of marker files; they are never interpolated into commands or paths.

Priority for polyglot repositories is deterministic: Go, Python, Maven, Gradle, Node, then the
general fallback. A Go/Python/JVM service with a ``package.json`` for front-end tooling is far
more common than the reverse, so the JavaScript marker loses ties. Only *root* entries count: a
React Native repo's ``android/build.gradle`` does not make it a Gradle project. Every marker seen
is reported so the agent and the logs can tell a polyglot repo was simplified.

React Native is the Node stack with ``variant="react-native"`` (``react-native`` listed in the
root ``package.json`` dependencies or devDependencies); it has its own image/command settings,
which default to Node's. The sandbox runs the JS/TS install and tests only; Android/iOS native
builds are out of scope (no Android SDK; iOS needs macOS). ``package.json`` is parsed
defensively (size cap, invalid JSON → plain Node) and never executed.

Commands: a command configured for a stack is used verbatim. When none is configured (``None``),
a built-in default that adapts to the markers is used (``npm ci`` only with a lockfile, ``./mvnw``
/ ``./gradlew`` when the wrapper exists, the Python requirement files present). An empty string
means "no default command". Per-repository overrides win over everything (``resolve_profile``).
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from odin.config import Settings


class Stack(StrEnum):
    GO = "go"
    PYTHON = "python"
    MAVEN = "maven"
    GRADLE = "gradle"
    NODE = "node"
    GENERIC = "generic"


REACT_NATIVE = "react-native"

_MARKERS: Mapping[str, Stack] = {
    "go.mod": Stack.GO,
    "pyproject.toml": Stack.PYTHON,
    "setup.py": Stack.PYTHON,
    "requirements.txt": Stack.PYTHON,
    "pom.xml": Stack.MAVEN,
    "build.gradle": Stack.GRADLE,
    "build.gradle.kts": Stack.GRADLE,
    "settings.gradle": Stack.GRADLE,
    "settings.gradle.kts": Stack.GRADLE,
    "gradlew": Stack.GRADLE,
    "package.json": Stack.NODE,
}
_PRIORITY: tuple[Stack, ...] = (Stack.GO, Stack.PYTHON, Stack.MAVEN, Stack.GRADLE, Stack.NODE)
# Lockfiles / wrappers / extras that refine the built-in commands (not stack markers themselves).
_HINTS = frozenset({"package-lock.json", "npm-shrinkwrap.json", "requirements-dev.txt", "mvnw"})
# ``package.json`` larger than this is not parsed (treated as plain Node). A parsing safety cap,
# not operational config.
PACKAGE_JSON_MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class StackDefaults:
    image: str
    # None = built-in marker-aware default; "" = no default command; anything else is verbatim.
    install_command: str | None = None
    test_command: str | None = None


@dataclass(frozen=True)
class DetectionConfig:
    """The settings-derived table. Keys: every ``Stack`` value plus ``"react-native"``."""

    stacks: Mapping[str, StackDefaults]
    home_dir: str = "/home/odin"

    @classmethod
    def from_settings(cls, settings: "Settings") -> "DetectionConfig":
        def entry(key: str) -> StackDefaults:
            return StackDefaults(
                image=getattr(settings, f"sandbox_image_{key}"),
                install_command=getattr(settings, f"sandbox_install_{key}"),
                test_command=getattr(settings, f"sandbox_test_{key}"),
            )

        stacks = {s.value: entry(s.value) for s in Stack}
        stacks[REACT_NATIVE] = entry("react_native")
        return cls(stacks=stacks, home_dir=settings.sandbox_home_dir)


@dataclass(frozen=True)
class SandboxOverrides:
    """Per-repository operator config (``Repository.sandbox_image`` etc.). ``None`` = detect."""

    image: str | None = None
    install_command: str | None = None
    test_command: str | None = None


@dataclass(frozen=True)
class StackProfile:
    stack: Stack
    image: str
    # Shell command strings run with ``sh -c`` inside the container. None = no default.
    install_command: str | None
    test_command: str | None
    # A refinement of the stack, e.g. "react-native" for the Node stack.
    variant: str | None = None
    # Every marker/hint file seen at the repository root, sorted.
    markers: tuple[str, ...] = ()
    # Constant environment for every ``docker exec`` (never values from the host).
    env: Mapping[str, str] = field(default_factory=dict)
    # Which fields came from the repository's overrides.
    overridden: tuple[str, ...] = ()


def _builtin_commands(stack: Stack, seen: frozenset[str], home: str) -> tuple[str | None, str | None]:
    match stack:
        case Stack.GO:
            return "go mod download", "go test ./..."
        case Stack.PYTHON:
            # A virtualenv outside the repository, so ``git status`` stays clean; no PATH tricks
            # (which would depend on the image): the commands name the venv explicitly.
            venv = f"{home}/venv"
            args = [f"-r {name}" for name in ("requirements.txt", "requirements-dev.txt") if name in seen]
            if "pyproject.toml" in seen or "setup.py" in seen:
                args.append("-e .")
            args.append("pytest")
            return f"python -m venv {venv} && {venv}/bin/pip install {' '.join(args)}", f"{venv}/bin/python -m pytest"
        case Stack.MAVEN:
            mvn = "./mvnw" if "mvnw" in seen else "mvn"
            return f"{mvn} -B -DskipTests test-compile", f"{mvn} -B test"
        case Stack.GRADLE:
            gradle = "./gradlew" if "gradlew" in seen else "gradle"
            return None, f"{gradle} --no-daemon test"
        case Stack.NODE:
            # ``npm ci`` needs a lockfile; without one, fall back to ``npm install``.
            lock = seen & {"package-lock.json", "npm-shrinkwrap.json"}
            return ("npm ci" if lock else "npm install"), "npm test"
        case _:
            return None, None


def _stack_env(stack: Stack, home: str) -> dict[str, str]:
    env = {"HOME": home, "CI": "true"}
    match stack:
        case Stack.PYTHON:
            env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        case Stack.MAVEN:
            # The official image's MAVEN_CONFIG=/root/.m2 is read as CLI args by ``mvnw``.
            env["MAVEN_CONFIG"] = ""
        case Stack.GRADLE:
            env["GRADLE_USER_HOME"] = f"{home}/.gradle"
        case _:
            pass
    return env


def is_react_native(package_json: bytes | None) -> bool:
    """True if ``react-native`` is in dependencies/devDependencies. Never raises."""
    if not package_json or len(package_json) > PACKAGE_JSON_MAX_BYTES:
        return False
    try:
        data = json.loads(package_json)
    except (ValueError, RecursionError):
        return False
    if not isinstance(data, dict):
        return False
    for key in ("dependencies", "devDependencies"):
        deps = data.get(key)
        if isinstance(deps, dict) and REACT_NATIVE in deps:
            return True
    return False


def _pick(configured: str | None, builtin: str | None) -> str | None:
    if configured is None:
        return builtin
    return configured.strip() or None


def detect_stack(
    root_entries: Iterable[str], config: DetectionConfig, *, package_json: bytes | None = None
) -> StackProfile:
    """Pick the stack from the names at the repository root (files or directories)."""
    seen = frozenset(root_entries) & (frozenset(_MARKERS) | _HINTS)
    stacks = {_MARKERS[name] for name in seen if name in _MARKERS}
    stack = next((s for s in _PRIORITY if s in stacks), Stack.GENERIC)
    variant = REACT_NATIVE if stack is Stack.NODE and is_react_native(package_json) else None
    defaults = config.stacks[variant or stack.value]
    install, test = _builtin_commands(stack, seen, config.home_dir)
    return StackProfile(
        stack=stack,
        image=defaults.image,
        install_command=_pick(defaults.install_command, install),
        test_command=_pick(defaults.test_command, test),
        variant=variant,
        markers=tuple(sorted(seen)),
        env=_stack_env(stack, config.home_dir),
    )


def resolve_profile(detected: StackProfile, overrides: SandboxOverrides) -> StackProfile:
    """Apply per-repository overrides; an override always wins over detection and settings."""
    overridden: list[str] = []
    image = detected.image
    if overrides.image:
        image = overrides.image
        overridden.append("image")
    install = detected.install_command
    if overrides.install_command:
        install = overrides.install_command
        overridden.append("install_command")
    test = detected.test_command
    if overrides.test_command:
        test = overrides.test_command
        overridden.append("test_command")
    return StackProfile(
        stack=detected.stack,
        image=image,
        install_command=install,
        test_command=test,
        variant=detected.variant,
        markers=detected.markers,
        env=dict(detected.env),
        overridden=tuple(overridden),
    )
