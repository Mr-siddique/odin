"""Repository documentation invariants."""

import re
from pathlib import Path

from odin.config import Settings

ROOT = Path(__file__).resolve().parent.parent


def test_agents_md_is_a_symlink_to_claude_md() -> None:
    # Different coding agents read different file names; AGENTS.md must stay a link, never a copy.
    agents = ROOT / "AGENTS.md"
    assert agents.is_symlink()
    assert str(agents.readlink()) == "CLAUDE.md"


def test_env_example_documents_every_setting() -> None:
    # Commented lines count: most settings are listed with their default as `# ODIN_<FIELD>=...`.
    text = (ROOT / ".env.example").read_text()
    missing = [
        name for name in Settings.model_fields if not re.search(rf"^(# ?)?ODIN_{name.upper()}=", text, re.MULTILINE)
    ]
    assert missing == []
