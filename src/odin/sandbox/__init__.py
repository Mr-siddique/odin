"""Isolated workspaces for running target-repository code (ADR-0014, spec §13)."""

from odin.sandbox.clone import CloneSource, github_clone_source
from odin.sandbox.docker import DockerSandbox, SandboxConfig
from odin.sandbox.environment import RepoEnvironment
from odin.sandbox.errors import (
    CloneError,
    RepoEnvironmentError,
    SandboxError,
    SandboxInfraError,
    SandboxSecurityError,
)
from odin.sandbox.protocols import ExecResult, Sandbox, Workspace, WorkspaceSpec

__all__ = [
    "CloneError",
    "CloneSource",
    "DockerSandbox",
    "ExecResult",
    "RepoEnvironment",
    "RepoEnvironmentError",
    "Sandbox",
    "SandboxConfig",
    "SandboxError",
    "SandboxInfraError",
    "SandboxSecurityError",
    "Workspace",
    "WorkspaceSpec",
    "github_clone_source",
]
