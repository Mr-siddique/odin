#!/bin/sh
# Checks that a repository is ready for Odin: the files Odin requires, validated with Odin's rules,
# then the sandbox image built and the install command and every check run in it the way Odin runs
# them (an arbitrary non-root user, HOME=/home/odin, the repository at /workspace, CI=true).
#
# Usage, from anywhere inside the target repository:  sh verify-target-repo.sh
# Needs git and Docker. Exit 0 with a final READY line = ready; exit 1 = fix every FAIL line; exit 2 =
# cannot verify here (no git repository, no Docker).
#
# Keep in sync with Odin's rules: CLAUDE.md, "What a target repository must have" (ADR-0015, ADR-0021).
set -u

GUIDES="CLAUDE.md AGENTS.md AGENT.md .claude/CLAUDE.md"   # ODIN_AGENT_DOCS_FILES
GUIDE_MIN_BYTES=200                                       # ODIN_AGENT_DOCS_MIN_BYTES
FILE_MAX_BYTES=262144                                     # ODIN_REPO_ENV_FILE_MAX_BYTES
CONTEXT_MAX_BYTES=52428800                                # ODIN_REPO_ENV_CONTEXT_MAX_BYTES
CONTEXT_MAX_FILES=1000                                    # sandbox/environment.MAX_CONTEXT_FILES
SANDBOX_UID=1000                                          # ODIN_SANDBOX_UID
TOML_IMAGE=python:3.12-slim                               # only parses checks.toml (stdlib tomllib)
TAG=odin-setup-check:latest

root=$(git rev-parse --show-toplevel 2>/dev/null) || { echo "FAIL: not inside a git repository"; exit 2; }
cd "$root" || exit 2
state="$(git rev-parse --absolute-git-dir)/odin-setup"   # inside .git: never committed
mkdir -p "$state"
fail=0
bad() { echo "FAIL: $*"; fail=1; }
ok() { echo "OK: $*"; }
size() { wc -c < "$1" | tr -d ' '; }
# Every path (relative to the current directory) in a NUL-separated list on stdin that exists,
# NUL-separated. Tracked files deleted from the work tree are dropped.
existing() { xargs -0 sh -c 'for f; do if [ -e "$f" ] || [ -L "$f" ]; then printf "%s\0" "$f"; fi; done' _; }
# macOS's bsdtar would add AppleDouble "._*" files and extended attributes: turned off.
tar_opts=
if tar --version 2> /dev/null | grep -q bsdtar; then tar_opts="--no-mac-metadata --no-xattrs"; fi

command -v docker > /dev/null 2>&1 || { echo "FAIL: docker is not installed or not on PATH"; exit 2; }
docker info > /dev/null 2>&1 || { echo "FAIL: the Docker daemon is not reachable (is Docker running?)"; exit 2; }

# -- 1. agent guide ------------------------------------------------------------------------------
guide=
for f in $GUIDES; do
    # A symlink does not count: Odin lists the default branch through GitHub, where it is not a file.
    if [ -f "$f" ] && [ ! -L "$f" ] && [ "$(size "$f")" -ge "$GUIDE_MIN_BYTES" ]; then guide=$f; break; fi
done
if [ -n "$guide" ]; then ok "agent guide: $guide"; else bad "no agent guide: one of $GUIDES, at least $GUIDE_MIN_BYTES bytes"; fi

# -- 2. .odin/Dockerfile -------------------------------------------------------------------------
df=.odin/Dockerfile
df_ok=0
if [ ! -f "$df" ]; then bad "$df is missing"
elif [ "$(size "$df")" -gt "$FILE_MAX_BYTES" ]; then bad "$df is larger than $FILE_MAX_BYTES bytes"
elif ! grep -q '[^[:space:]]' "$df"; then bad "$df is empty"
else ok "$df is present"; df_ok=1; fi

# Odin builds from the committed .odin/ of the default branch. The files that would be committed
# (tracked plus untracked-but-not-ignored, so uncommitted work is tested too) are the build context
# here: regular files only (no symlinks or submodules), at most CONTEXT_MAX_FILES files and
# CONTEXT_MAX_BYTES bytes in all.
ctx="$state/context.lst"
: > "$ctx"
if [ -d .odin ]; then
    (cd .odin && git -c core.quotePath=false ls-files -z -co --exclude-standard | existing) > "$ctx"
    if git ls-files -s -- .odin | grep -q '^160000'; then bad ".odin/ contains a git submodule"; df_ok=0; fi
    links=$(cd .odin && xargs -0 sh -c 'for f; do if [ -L "$f" ] || [ ! -f "$f" ]; then printf "%s " "$f"; fi; done' _ < "$ctx")
    if [ -n "$links" ]; then bad ".odin/ may hold only regular files, found: $links"; df_ok=0; fi
    n=$(tr -cd '\000' < "$ctx" | wc -c | tr -d ' ')
    if [ "$n" -gt "$CONTEXT_MAX_FILES" ]; then bad ".odin/ has more than $CONTEXT_MAX_FILES files"; df_ok=0; fi
    total=$(cd .odin && if [ -s "$ctx" ]; then xargs -0 cat < "$ctx"; fi | wc -c | tr -d ' ')
    if [ "$total" -gt "$CONTEXT_MAX_BYTES" ]; then bad ".odin/ is larger than $CONTEXT_MAX_BYTES bytes in all"; df_ok=0; fi
    for f in Dockerfile checks.toml; do
        if [ -f ".odin/$f" ] && ! tr '\000' '\n' < "$ctx" | grep -qx "$f"; then
            bad ".odin/$f is ignored by git: Odin would never see it"; df_ok=0
        fi
    done
fi

# -- 3. .odin/checks.toml: Odin's parser rules (domain/repo_env.py, domain/qa.validate_checks) ----
ct=.odin/checks.toml
rm -f "$state/run-checks.sh"
PY=$(cat << 'EOF'
import re, shlex, sys, tomllib

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_BYTES, MAX_CHECKS, MAX_CHARS = int(sys.argv[1]), 20, 4000

def fail(msg):
    print("FAIL: .odin/checks.toml is invalid: " + msg)
    sys.exit(1)

data = open("/odin/checks.toml", "rb").read()
if len(data) > MAX_BYTES:
    fail("it is larger than %d bytes" % MAX_BYTES)
try:
    doc = tomllib.loads(data.decode("utf-8"))
except UnicodeDecodeError:
    fail("it is not UTF-8 text")
except tomllib.TOMLDecodeError as exc:
    fail("it is not valid TOML (%s)" % exc)
extra = sorted(set(doc) - {"install", "checks"})
if extra:
    fail("only 'install' and a [checks] table are allowed at the top level (found: %s)" % ", ".join(extra))
install = doc.get("install", "")
if not isinstance(install, str):
    fail("'install' must be a string (a shell command)")
if "\0" in install or len(install) > MAX_CHARS:
    fail("'install' must be at most %d characters, without NUL" % MAX_CHARS)
checks = doc.get("checks")
if not isinstance(checks, dict) or not checks:
    fail('it needs a [checks] table with at least one check (name = "command")')
if len(checks) > MAX_CHECKS:
    fail("at most %d checks (found %d)" % (MAX_CHECKS, len(checks)))
for name, cmd in checks.items():
    if not NAME.fullmatch(name):
        fail("check name %r: 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit" % name)
    if name == "install":
        fail("the check name 'install' is reserved for the install step")
    if not isinstance(cmd, str) or not cmd.strip() or "\0" in cmd:
        fail("check %s: the command must be a non-empty string without NUL" % name)
    if len(cmd) > MAX_CHARS:
        fail("check %s: the command is longer than %d characters" % (name, MAX_CHARS))

# The script the sandbox runs: install (stop on failure), then every check (run them all).
lines = ["status=0"]
if install.strip():
    lines += ["echo '== install'",
              "sh -c %s || { echo 'FAIL: the install command failed'; exit 1; }" % shlex.quote(install.strip())]
for name, cmd in checks.items():
    lines += ["echo '== check %s'" % name,
              "if sh -c %s; then echo 'OK: check %s passed'; else echo 'FAIL: check %s failed'; status=1; fi"
              % (shlex.quote(cmd.strip()), name, name)]
lines.append("exit $status")
with open("/out/run-checks.sh", "w") as out:
    out.write("\n".join(lines) + "\n")
print("OK: .odin/checks.toml is valid (%d checks%s)" % (len(checks), ", plus install" if install.strip() else ", no install"))
EOF
)
if [ ! -f "$ct" ]; then
    bad "$ct is missing"
elif ! docker run --rm --network none --user "$(id -u):$(id -g)" -v "$root/.odin:/odin:ro" -v "$state:/out" \
        "$TOML_IMAGE" python -c "$PY" "$FILE_MAX_BYTES"; then
    fail=1
fi

# -- 4. build the image (only .odin/ is the build context, as in Odin) ----------------------------
built=0
if [ "$df_ok" -eq 1 ]; then
    echo "== building $df with the files of .odin/ git would commit as the context (log: $state/build.log)"
    if (cd .odin && COPYFILE_DISABLE=1 tar $tar_opts --null -T "$ctx" -cf -) \
            | docker build --pull -t "$TAG" -f Dockerfile - > "$state/build.log" 2>&1; then
        ok "the image builds"; built=1
    else
        bad "docker build failed. Last lines of $state/build.log:"
        tail -n 40 "$state/build.log"
    fi
fi

# -- 5. image prerequisites, as the sandbox user --------------------------------------------------
if [ "$built" -eq 1 ]; then
    # Odin's container runs `sleep infinity` and every command through sh.
    if out=$(docker run --rm --user "$SANDBOX_UID:$SANDBOX_UID" --entrypoint sh "$TAG" -c 'sleep 0 && git --version' 2>&1); then
        ok "sh, sleep and git work as uid $SANDBOX_UID ($out)"
    else
        bad "the image must have sh, sleep and git usable by uid $SANDBOX_UID: $out"; built=0
    fi
fi

# -- 6. install + every check, in a copy of the repository, as the sandbox user ---------------------
if [ "$built" -eq 1 ] && [ -f "$state/run-checks.sh" ]; then
    ws="odin-setup-ws-$$"; home="odin-setup-home-$$"
    cleanup() { docker volume rm -f "$ws" "$home" > /dev/null 2>&1; }
    trap cleanup EXIT
    trap 'cleanup; exit 130' INT TERM
    docker volume create "$ws" > /dev/null && docker volume create "$home" > /dev/null
    # Tracked and untracked-but-not-ignored files (no host node_modules/.venv; any file name, NUL-
    # separated), plus .git, owned by the sandbox user.
    { git -c core.quotePath=false ls-files -z -co --exclude-standard | existing; printf '.git\0'; } \
        | COPYFILE_DISABLE=1 tar $tar_opts --null -T - -cf - \
        | docker run --rm -i --user 0 --entrypoint sh -v "$ws:/workspace" -v "$home:/home/odin" "$TAG" \
            -c "tar -xf - -C /workspace && chown -R $SANDBOX_UID:$SANDBOX_UID /workspace /home/odin" \
        || bad "could not copy the repository into the sandbox (the image needs tar and chown)"
    echo "== running install and checks as uid $SANDBOX_UID in /workspace (log: $state/checks.log)"
    docker run --rm --user "$SANDBOX_UID:$SANDBOX_UID" -e HOME=/home/odin -e CI=true -w /workspace \
        -v "$ws:/workspace" -v "$home:/home/odin" -v "$state:/odin-setup:ro" \
        --entrypoint sh "$TAG" /odin-setup/run-checks.sh > "$state/checks.log" 2>&1
    rc=$?
    grep -E '^(== |OK: |FAIL: )' "$state/checks.log"
    if [ "$rc" -ne 0 ]; then
        bad "install or checks failed. Each step's output starts at its '== ' line in $state/checks.log"
    fi
fi

# -- result ---------------------------------------------------------------------------------------
if [ -n "$(git status --porcelain -- .odin $GUIDES 2> /dev/null)" ]; then
    echo "NOTE: the Odin files have uncommitted changes. Odin reads them only from the default branch."
fi
if ! default=$(git rev-parse -q --verify refs/remotes/origin/HEAD 2> /dev/null); then
    echo "NOTE: origin's default branch is unknown here (no origin/HEAD); Odin reads the files from it."
elif [ "$(git rev-parse HEAD)" != "$default" ]; then
    echo "NOTE: this checkout is not origin's default branch tip; Odin reads the files from the default branch."
fi
if [ "$fail" -eq 0 ]; then
    echo "READY: this repository meets Odin's requirements and every check passes in the sandbox."
    exit 0
fi
echo "NOT READY: fix every FAIL line above, then run this again."
exit 1
