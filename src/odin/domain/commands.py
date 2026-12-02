"""Slash commands in issue comments (ADR-0010). Pure: no I/O, no imports from api/services/db.

The parser approximates how GitHub renders the comment, so that ``/odin`` only triggers when a
reader would see it as a command at the start of a line, not when it is quoted, in code, or
hidden in an HTML comment.
"""

import re
from bisect import bisect_left, bisect_right

ODIN_COMMAND = "/odin"

_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_INDENTED_CODE = 4  # columns; a tab counts as 4


def _indent(line: str) -> int:
    expanded = line.expandtabs(_INDENTED_CODE)
    return len(expanded) - len(expanded.lstrip())


def _visible_lines(body: str) -> list[str]:
    """Lines of ``body``, with every line that touches an HTML comment blanked.

    An unclosed ``<!--`` runs to the end of the body. Text sharing a line with any part of a
    comment is dropped too (conservative: it never counts as a command line).

    Linear in the body size: comment matches and line starts are both sorted, so each match is
    mapped to its line range by bisection and the ranges are applied with a difference array.
    """
    lines = body.splitlines(keepends=True)
    starts: list[int] = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line)
    delta = [0] * (len(lines) + 1)
    for match in _HTML_COMMENT.finditer(body):
        begin = match.start()
        end = max(match.end(), begin + 1)  # exclusive; an empty match still touches its line
        first = bisect_right(starts, begin) - 1  # line containing the comment's first char
        last = bisect_left(starts, end) - 1  # last line starting before the comment ends
        if 0 <= first <= last:
            delta[first] += 1
            delta[last + 1] -= 1
    visible: list[str] = []
    depth = 0
    for i, line in enumerate(lines):
        depth += delta[i]
        visible.append("" if depth else line.rstrip("\r\n"))
    return visible


def has_odin_command(body: str | None) -> bool:
    """True iff some rendered line's first whitespace-separated token is exactly ``/odin``.

    Case-sensitive (``/Odin`` and ``/odinx`` do not match), and only at the start of a line.
    Ignored: fenced code (a closing fence uses the opener's character, is at least as long and
    has no info string; an unclosed fence runs to the end), indented code (4+ columns), quotes
    (``>`` lines and the non-blank lines lazily continuing them, until a blank line) and
    anything on a line touched by an HTML comment.
    """
    if not body:
        return False
    fence: tuple[str, int] | None = None  # (character, length) of the open fence
    in_quote = False
    for line in _visible_lines(body):
        stripped = line.strip()
        indent = _indent(line)
        if fence is not None:
            char, length = fence
            if indent < _INDENTED_CODE and stripped and set(stripped) == {char} and len(stripped) >= length:
                fence = None
            continue
        if not stripped:
            in_quote = False
            continue
        if indent >= _INDENTED_CODE:
            continue
        opener = _FENCE.match(stripped)
        if opener:
            fence = (opener.group(1)[0], len(opener.group(1)))
            in_quote = False
            continue
        if stripped.startswith(">"):
            in_quote = True
            continue
        if in_quote:
            continue  # lazy continuation of the quote above
        tokens = stripped.split(maxsplit=1)
        if tokens and tokens[0] == ODIN_COMMAND:
            return True
    return False
