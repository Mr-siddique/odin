#!/bin/sh
# Prepares a repository for Odin with Claude Code. Run it from inside the target repository:
#
#     sh /path/to/odin/prompts/setup-target-repo.sh [extra claude options]
#
# It installs the verifier at .git/odin-setup/verify.sh (inside .git, so it is never committed) and
# starts Claude Code with setup-target-repo.md. The agent loops until the verifier passes. Run it again
# to resume: progress is kept in .git/odin-setup/progress.md.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(git rev-parse --show-toplevel 2> /dev/null) || { echo "Run this inside the target repository (a git checkout)." >&2; exit 2; }
cd "$root"
state="$(git rev-parse --absolute-git-dir)/odin-setup"
mkdir -p "$state"
cp "$here/verify-target-repo.sh" "$state/verify.sh"
if ! command -v claude > /dev/null 2>&1; then
    echo "Claude Code (claude) is not installed. Give $here/setup-target-repo.md to your coding agent;" >&2
    echo "the verifier is installed at $state/verify.sh." >&2
    exit 2
fi
exec claude "$@" "$(cat "$here/setup-target-repo.md")"
