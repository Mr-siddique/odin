"""Isolated workspaces for running target-repository code (ADR-0014, spec §13)."""

from odin.sandbox.clone import CloneSource, github_clone_source
from odin.sandbox.detect import SandboxOverrides, Stack, StackProfile, detect_stack, resolve_profile
from odin.sandbox.docker import DockerSandbox, SandboxConfig
from odin.sandbox.errors import CloneError, SandboxError, SandboxInfraError, SandboxSecurityError
from odin.sandbox.protocols import ExecResult, Sandbox, Workspace, WorkspaceSpec

__all__ = [
    "CloneError",
    "CloneSource",
    "DockerSandbox",
    "ExecResult",
    "Sandbox",
    "SandboxConfig",
    "SandboxError",
    "SandboxInfraError",
    "SandboxOverrides",
    "SandboxSecurityError",
    "Stack",
    "StackProfile",
    "Workspace",
    "WorkspaceSpec",
    "detect_stack",
    "github_clone_source",
    "resolve_profile",
]
