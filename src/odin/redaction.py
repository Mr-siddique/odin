"""Secret redaction for text that may reach logs, ``Task.last_error`` or event payloads (G6).

Pure and dependency-free so any layer (agents, worker) can import it.
"""

import re
import unicodedata

# GitHub token formats (ghs_ installation, ghp_/gho_/ghu_/ghr_, fine-grained github_pat_), bare
# JWTs (the App JWT), "Bearer <x>" / "token <x>" credentials and Anthropic keys (``sk-ant-...``).
# Defence in depth: our GitHub and agent layers never put secrets in messages, but an unexpected
# exception or an upstream error message might. Token prefixes are matched without ``\b`` so e.g.
# "x_ghs_..." (underscore is a word char) is caught.
SECRET_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(?i:bearer\s+)\S+"
    r"|(?i:token\s+)\S+"
    r"|sk-ant-[A-Za-z0-9_-]{8,}"
)


def redact_secrets(text: str) -> str:
    return SECRET_RE.sub("[redacted]", text)


_UNPRINTABLE = frozenset({"Cc", "Cf", "Zl", "Zp"})


def printable(text: str) -> str:
    """``text`` without control or format characters (Unicode categories Cc, Cf, Zl, Zp: newlines,
    ANSI escapes, bidi overrides, zero-width characters), for strings an agent or a sandbox
    controls before they reach logs or events (one line, nothing that rewrites a terminal)."""
    return "".join(ch for ch in text if unicodedata.category(ch) not in _UNPRINTABLE)
